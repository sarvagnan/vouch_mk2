"""I/O-side verification for D-4's split digest trust boundary.

The pure decision core validates evidence structure but cannot hash or read files.
This CI/verify layer loads the claimed bytes and proves their content addressing.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass, replace
from threading import Lock
from typing import assert_never

from vouch_mk2.bundle import build_pack_inventory, parse_effects_file, read_pack_file
from vouch_mk2.checks import CheckReport, CheckResult, compose
from vouch_mk2.checks.tier import check_pack_bound, tier_check_applies
from vouch_mk2.core import (
    Accepted,
    AcceptanceFrozen,
    AcceptancePackBound,
    AcceptancePackRebound,
    AnchorMode,
    EvidenceEvent,
    EventRecord,
    EvidenceHead,
    EvidenceKind,
    EffectsRequired,
    PackRebound,
    PreLogHistoryRecorded,
    RecordEvidence,
    RecordFormalCertificate,
    Snapshot,
    Tier,
    Unit,
    UnitRef,
    UnitSpecified,
    UnitStatus,
    apply,
    decide,
    evidence_kind_outcome_coherent,
    fold_evidence_pack_summaries,
)
from vouch_mk2.core.evidence_policy import (
    READS_REPORT_REQUIRED,
    REPORT_REQUIRED,
    report_policy_violation,
    requires_reads_report,
    requires_report,
)
from vouch_mk2.core.events import MergeRecorded
from vouch_mk2.core.model import EvidencePolicy, ReadsReport, TestReport
from vouch_mk2.formal.certificate import CHECKER_VERSION, FormalCertificate
from vouch_mk2.formal.explore import Relation, emit_tables
from vouch_mk2.formal.invariants import INVARIANTS
from vouch_mk2.formal.run import FormalRun, passed, run_formal
from vouch_mk2.formal.universe import UNIVERSES
from vouch_mk2.formal.witnesses import WITNESSES
from vouch_mk2.init import WORKFLOW_PATH, workflow_is_current
from vouch_mk2.io import read_regular_nofollow, write_atomic
from vouch_mk2.ir import mk2
from vouch_mk2.ir.schema import Verdict, Violation
from vouch_mk2.projections import agent_context, system_map
from vouch_mk2.projections.evidence import (
    EvidenceView,
    ReadsComparison,
    UnitEvidenceView,
    compare_reads,
    evidence_witnesses,
    project_unit_evidence,
)
from vouch_mk2.store import (
    CURRENT_STATE_FORMAT,
    ArtifactKind,
    IntegrityError,
    Store,
    StoreError,
    decode_bundle_inventory,
    decode_evidence_event,
    decode_event_record,
    decode_formal_certificate,
    decode_pack_inventory,
    decode_snapshot,
    decode_system_map,
    digest_of,
    encode_document,
    encode_evidence_event,
    encode_formal_certificate,
    encode_formal_tables,
    encode_snapshot,
    encode_system_map,
)
from vouch_mk2.store.codec import decode_raw_document, decode_reads_report, decode_test_report
from vouch_mk2.store.upgrade import UpgradeRefused, upgrade_document
from vouch_mk2.store.event_log import (
    ReplayHistory,
    build_event_records,
    build_pre_log_checkpoint,
    ci_run_id,
    commit_events,
    default_actor,
    event_unit_references,
    index_replay_provenance,
    validate_replay_claims,
    validate_replay_placement,
)


@dataclass(frozen=True, slots=True)
class _ChainWalk:
    head: EvidenceHead
    events: tuple[tuple[str, EvidenceEvent], ...]
    error: str


def _unit_label(unit: Unit) -> str:
    return unit.ref().label()


def _unit_name_and_version(unit: Unit) -> tuple[str, str]:
    return unit.name, unit.version


def _check_id(result: CheckResult) -> str:
    return result.check_id


def pending_anchor_is_only_unchecked(report: CheckReport) -> bool:
    """Return whether the pending CI anchor is the report's sole exception.

    Verification owns both the structured result rows and their authoritative
    check identifiers.  Keeping this classifier here prevents transports from
    reinterpreting snapshot state after verification has already run.
    """
    if any(
        result.verdict is Verdict.FAIL
        for result in (*report.mechanical, *report.organizational)
    ):
        return False
    not_checked = tuple(
        result
        for result in report.mechanical
        if result.verdict is Verdict.NOT_CHECKED
    )
    return (
        len(not_checked) == 1
        and not_checked[0].check_id == mk2.CHECK_EVIDENCE_ANCHORS
    )


def _check_event_log(store: Store, snapshot: Snapshot) -> CheckResult:
    """Resolve and replay the authoritative event chain from the empty state."""
    if not snapshot.event_head:
        if snapshot == Snapshot():
            return CheckResult(mk2.CHECK_EVENT_LOG, Verdict.PASS, "empty genesis")
        return CheckResult(
            mk2.CHECK_EVENT_LOG,
            Verdict.FAIL,
            f"revision {snapshot.revision}: non-empty snapshot has no event head",
        )

    reverse_chain: list[tuple[str, EventRecord]] = []
    digest = snapshot.event_head
    expected_revision = snapshot.revision
    visited: set[str] = set()
    while digest != "GENESIS":
        if digest in visited:
            return CheckResult(
                mk2.CHECK_EVENT_LOG,
                Verdict.FAIL,
                f"revision {expected_revision}: event chain cycle at {digest!r}",
            )
        visited.add(digest)
        try:
            record = decode_event_record(
                store.get_object(ArtifactKind.EVENT, digest)
            )
        except StoreError as error:
            return CheckResult(
                mk2.CHECK_EVENT_LOG,
                Verdict.FAIL,
                f"revision {expected_revision}: missing or invalid event {digest!r}: {error}",
            )
        if record.revision != expected_revision:
            return CheckResult(
                mk2.CHECK_EVENT_LOG,
                Verdict.FAIL,
                f"revision {expected_revision}: event records revision {record.revision}",
            )
        reverse_chain.append((digest, record))
        digest = record.prev
        expected_revision = record.revision - 1

    chain = tuple(reversed(reverse_chain))
    try:
        source_heads = validate_replay_placement(chain)
    except StoreError as error:
        return CheckResult(mk2.CHECK_EVENT_LOG, Verdict.FAIL, str(error))

    replay = Snapshot()
    history = ReplayHistory({}, source_heads)
    for record_digest, record in chain:
        units = event_unit_references(replay, record.folded_event)
        history.records[record_digest] = (record, units)
        try:
            replay = apply(
                replay,
                (record.folded_event,),
                event_digests=(record_digest,),
                event_run_ids=(record.run_id,),
            )
        except (LookupError, ValueError) as error:
            return CheckResult(
                mk2.CHECK_EVENT_LOG,
                Verdict.FAIL,
                f"revision {record.revision}: replay refused event: {error}",
            )
        if replay.revision != record.revision:
            return CheckResult(
                mk2.CHECK_EVENT_LOG,
                Verdict.FAIL,
                f"revision {record.revision}: replay produced revision {replay.revision}",
            )

    try:
        provenance = index_replay_provenance(history, history.records)
        validate_replay_claims(history, history.records, (provenance,))
    except StoreError as error:
        return CheckResult(mk2.CHECK_EVENT_LOG, Verdict.FAIL, str(error))

    replay_without_head = encode_snapshot(replace(replay, event_head=""))
    committed_without_head = encode_snapshot(replace(snapshot, event_head=""))
    if replay_without_head != committed_without_head:
        return CheckResult(
            mk2.CHECK_EVENT_LOG,
            Verdict.FAIL,
            f"revision {snapshot.revision}: replay diverges from committed snapshot",
        )
    if replay.event_head != snapshot.event_head:
        return CheckResult(
            mk2.CHECK_EVENT_LOG,
            Verdict.FAIL,
            f"revision {snapshot.revision}: replay event head does not name the last record",
        )
    return CheckResult(
        mk2.CHECK_EVENT_LOG,
        Verdict.PASS,
        f"replayed {len(reverse_chain)} event records through revision {snapshot.revision}",
    )


class RefusedError(StoreError):
    """A pure lifecycle decision refused a verification-layer mutation."""

    def __init__(self, violations: tuple[Violation, ...]) -> None:
        self.violations = violations
        super().__init__(
            "refused: "
            + "; ".join(
                f"{violation.code}: {violation.detail}"
                for violation in violations
            )
        )


@dataclass(frozen=True, slots=True)
class UpgradeResult:
    """Observable outcome of one validated store-format operation."""

    steps: tuple[tuple[int, int], ...]
    assertions: tuple[tuple[str, bool], ...]
    projections_regenerated: bool
    evidence_head_summaries_rebuilt: int
    version_1_merge_markers: int


class ProjectionRegenerationError(StoreError):
    """Projection regeneration failed after upgrade state preparation."""

    def __init__(self, *, state_upgraded: bool, error: Exception) -> None:
        self.state_upgraded = state_upgraded
        self.projection_error = str(error)
        super().__init__(self.projection_error)


def _valid_digest(value: str) -> bool:
    return len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def _read_test_report(store: Store, digest: str) -> TestReport:
    return decode_test_report(store.get_object(ArtifactKind.TEST_REPORT, digest))


def _read_reads_report(store: Store, digest: str) -> ReadsReport:
    return decode_reads_report(store.get_object(ArtifactKind.READS_REPORT, digest))


def _walk_chain(store: Store, head: EvidenceHead, *, verify_reports: bool = True) -> _ChainWalk:
    events: list[tuple[str, EvidenceEvent]] = []
    checked_reports: set[str] = set()
    checked_reads: set[str] = set()
    digest = head.head
    expected_sequence = head.head_sequence
    for _ in range(head.head_sequence):
        if digest == "GENESIS":
            return _ChainWalk(
                head,
                tuple(events),
                f"reached GENESIS before sequence 1 (expected {expected_sequence})",
            )
        if not _valid_digest(digest):
            return _ChainWalk(head, tuple(events), f"malformed parent digest {digest!r}")
        try:
            event = decode_evidence_event(
                store.get_object(ArtifactKind.EVIDENCE, digest)
            )
        except StoreError as error:
            return _ChainWalk(head, tuple(events), f"object {digest!r}: {error}")
        events.append((digest, event))
        if event.unit != head.ref():
            return _ChainWalk(
                head,
                tuple(events),
                f"event binds unit {event.unit.label()!r}, expected {head.ref().label()!r}",
            )
        if event.sequence != expected_sequence:
            return _ChainWalk(
                head,
                tuple(events),
                f"event sequence {event.sequence}, expected {expected_sequence}",
            )
        if verify_reports and event.test_report and event.test_report not in checked_reports:
            try:
                _read_test_report(store, event.test_report)
            except (OSError, StoreError) as error:
                return _ChainWalk(
                    head, tuple(events), f"test report {event.test_report!r}: {error}",
                )
            checked_reports.add(event.test_report)
        if verify_reports and event.reads_report and event.reads_report not in checked_reads:
            try:
                _read_reads_report(store, event.reads_report)
            except (OSError, StoreError) as error:
                return _ChainWalk(
                    head, tuple(events), f"reads report {event.reads_report!r}: {error}",
                )
            checked_reads.add(event.reads_report)
        digest = event.parent
        expected_sequence -= 1
    if digest != "GENESIS":
        reason = (
            f"chain exceeds declared head_sequence {head.head_sequence}"
            if _valid_digest(digest)
            else f"malformed final parent {digest!r}"
        )
        return _ChainWalk(head, tuple(events), reason)
    return _ChainWalk(head, tuple(events), "")


def read_evidence_policy(store: Store, pack_digest: str) -> EvidencePolicy | None:
    if not pack_digest:
        return None
    return decode_pack_inventory(
        store.get_object(ArtifactKind.ACCEPTANCE_PACK, pack_digest)
    ).evidence_policy


def _report_for_event(store: Store, event: EvidenceEvent | None) -> TestReport | None:
    if event is None or not event.test_report:
        return None
    return _read_test_report(store, event.test_report)


def read_comparison_red_report(
    store: Store, head: EvidenceHead | None, test_set_digest: str,
) -> TestReport | None:
    """Read the latest same-set RED's report or fall back to the latest RED."""
    if head is None:
        return None
    walk = _walk_chain(store, head, verify_reports=False)
    if walk.error:
        raise StoreError(f"unit {head.ref().label()!r}: {walk.error}")
    latest_red = None
    for _, event in walk.events:
        if event.kind is EvidenceKind.RED:
            if event.pack_digest == test_set_digest:
                return _report_for_event(store, event)
            if latest_red is None:
                latest_red = event
    return _report_for_event(store, latest_red)


def read_active_pack_paths(store: Store, snapshot: Snapshot) -> frozenset[str]:
    """Every path the current pack of a unit that is not superseded binds."""
    return frozenset(
        entry.path
        for unit in snapshot.units
        if unit.status is not UnitStatus.SUPERSEDED and unit.acceptance_pack_digest
        for entry in decode_pack_inventory(
            store.get_object(ArtifactKind.ACCEPTANCE_PACK, unit.acceptance_pack_digest)
        ).entries
    )


def _read_reads_comparison(
    store: Store,
    unit: Unit,
    red: EvidenceEvent | None,
    green: EvidenceEvent,
    bound_paths: frozenset[str],
) -> ReadsComparison:
    inventory = decode_pack_inventory(
        store.get_object(ArtifactKind.ACCEPTANCE_PACK, unit.acceptance_pack_digest)
    )
    return compare_reads(
        _read_reads_report(store, green.reads_report),
        None if red is None or not red.reads_report
        else _read_reads_report(store, red.reads_report),
        bound_paths=bound_paths,
        test_paths=[entry.path for entry in inventory.entries if entry.role == "test"],
    )


def read_evidence_view(
    store: Store,
    snapshot: Snapshot,
    *,
    unit_ref: UnitRef | None = None,
) -> EvidenceView:
    """Read the evidence behind the selected units in one snapshot."""
    units: list[Unit]
    if unit_ref is None:
        units = [unit for unit in snapshot.units if unit.status is not UnitStatus.SUPERSEDED]
        units.sort(key=_unit_name_and_version)
    else:
        unit = snapshot.unit_ref(unit_ref)
        units = [] if unit is None else [unit]

    rows: list[UnitEvidenceView] = []
    bound_paths: frozenset[str] | None = None
    for unit in units:
        head = snapshot.evidence_head_ref(unit.ref())
        if head is None:
            rows.append(project_unit_evidence(snapshot, unit, ()))
            continue
        try:
            walk = _walk_chain(store, head)
            reports: dict[str, TestReport] = {}
            reads = None
            if not walk.error:
                red, green = evidence_witnesses(snapshot, unit, walk.events)
                if red is not None and green is not None and red.test_report and green.test_report:
                    # Keep only the marked pair's decoded reports in memory.
                    reports = {
                        digest: _read_test_report(store, digest)
                        for digest in {red.test_report, green.test_report}
                    }
                if green is not None and green.reads_report:
                    if bound_paths is None:
                        bound_paths = read_active_pack_paths(store, snapshot)
                    reads = _read_reads_comparison(store, unit, red, green, bound_paths)
        except (OSError, StoreError) as error:
            rows.append(project_unit_evidence(snapshot, unit, (), chain_error=f"chain read failed: {error}"))
        else:
            rows.append(project_unit_evidence(
                snapshot, unit, walk.events, chain_error=walk.error, reports=reports,
                reads=reads,
            ))
    return {"revision": snapshot.revision, "units": rows}


def _red_before_first_green(
    walk: _ChainWalk, *, rebound_history: tuple[PackRebound, ...] = ()
) -> str:
    events = tuple(event for _, event in reversed(walk.events))
    first_green = next(
        (index for index, event in enumerate(events) if _is_green(event.kind)),
        None,
    )
    if first_green is None or any(
        _is_red(event.kind) for event in events[:first_green]
    ):
        return ""
    green = events[first_green]
    rebound_green = any(
        rebound.new_test_set_digest == green.pack_digest
        and rebound.evidence_head_sequence < green.sequence
        and (
            index + 1 == len(rebound_history)
            or green.sequence
            <= rebound_history[index + 1].evidence_head_sequence
        )
        for index, rebound in enumerate(rebound_history)
    )
    if rebound_green:
        return ""
    return f"unit {walk.head.ref().label()!r} has no RED before its first GREEN"


def _fresh_rebound_green(walk: _ChainWalk, unit: Unit) -> bool:
    if not unit.rebound_history:
        return False
    boundary = unit.rebound_history[-1].evidence_head_sequence
    fresh_green = False
    green = False
    for _digest, event in reversed(walk.events):
        if (
            event.sequence <= boundary
            or event.pack_digest != unit.acceptance_test_set_digest
            or event.evidence_format == 1
        ):
            continue
        match event.kind:
            case EvidenceKind.RED:
                green = False
            case EvidenceKind.GREEN:
                fresh_green = True
                green = True
            case EvidenceKind.REFACTOR:
                pass
            case _:
                assert_never(event.kind)
    return fresh_green and green


def _pack_result(
    events: tuple[tuple[str, EvidenceEvent], ...], pack_digest: str
) -> tuple[bool, bool, bool]:
    """Return (found, red_seen, green) for one pack in chronological order."""
    summaries = fold_evidence_pack_summaries(
        (event for _digest, event in reversed(events))
    )
    summary = next(
        (item for item in summaries if item.pack_digest == pack_digest),
        None,
    )
    if summary is None:
        return False, False, False
    return True, summary.red_seen, summary.green


def _is_green(kind: EvidenceKind) -> bool:
    match kind:
        case EvidenceKind.GREEN:
            return True
        case EvidenceKind.RED | EvidenceKind.REFACTOR:
            return False
        case _:
            assert_never(kind)


def _is_red(kind: EvidenceKind) -> bool:
    match kind:
        case EvidenceKind.RED:
            return True
        case EvidenceKind.GREEN | EvidenceKind.REFACTOR:
            return False
        case _:
            assert_never(kind)


def _check_bound_evidence_policy(store: Store, unit: Unit, walk: _ChainWalk) -> str:
    try:
        policy = read_evidence_policy(store, unit.acceptance_pack_digest)
    except IntegrityError as error:
        if isinstance(error.__cause__, FileNotFoundError):
            # check.effects-declared fails an unavailable inventory for every unit
            # that is not superseded, and legacy chains of those units keep their
            # verdict here. It skips superseded units, so this row reports theirs.
            if unit.status is UnitStatus.SUPERSEDED:
                return f"pack inventory unavailable: {error}"
            return ""
        raise
    if policy is None:
        return ""
    bound_line = shlex.join(policy.command)
    latest_red = None
    latest_current_red = None
    for _, event in reversed(walk.events):
        is_current = event.pack_digest == unit.acceptance_test_set_digest
        if is_current:
            subject = f"evidence sequence {event.sequence}"
            if bound_line and event.command_line != bound_line:
                return f"{subject}: evidence.command-not-bound: stored command differs from the bound command"
            if requires_report(policy, event.kind) and not event.test_report:
                return f"{subject}: {REPORT_REQUIRED.code}: {REPORT_REQUIRED.detail}"
            if requires_reads_report(policy) and not event.reads_report:
                return f"{subject}: {READS_REPORT_REQUIRED.code}: {READS_REPORT_REQUIRED.detail}"
            if policy.reports_required and event.kind in {EvidenceKind.RED, EvidenceKind.GREEN}:
                report = _read_test_report(store, event.test_report)
                comparison = (
                    _report_for_event(store, latest_current_red or latest_red)
                    if event.kind is EvidenceKind.GREEN else None
                )
                violation = report_policy_violation(event.kind, report, comparison)
                if violation is not None:
                    return f"{subject}: {violation.code}: {violation.detail}"
        if event.kind is EvidenceKind.RED:
            latest_red = event
            if is_current:
                latest_current_red = event
    return ""


def _check_evidence_chains(
    store: Store, snapshot: Snapshot, walks: tuple[_ChainWalk, ...]
) -> CheckResult:
    if not walks:
        return CheckResult(
            check_id=mk2.CHECK_EVIDENCE_CHAINS,
            verdict=Verdict.NOT_APPLICABLE,
            detail=(
                "IR applicability rule not met: subjects-present: evidence-heads"
            ),
        )
    failures: list[str] = []
    notices: list[str] = []
    for walk in walks:
        incoherent = tuple(
            event.sequence
            for _, event in walk.events
            if not evidence_kind_outcome_coherent(event.kind, event.outcome)
        )
        if incoherent:
            failures.append(
                f"unit {walk.head.unit_name!r}: incoherent outcome at evidence "
                f"sequence(s) {incoherent!r}"
            )
        # A head and every event bind one exact historical or current record.
        unit = snapshot.unit_ref(walk.head.ref())
        if unit is None:
            failures.append(
                f"unit {walk.head.ref().label()!r}: evidence head binds a unit "
                "absent from the snapshot"
            )
            continue
        if walk.error:
            failures.append(f"unit {walk.head.unit_name!r}: {walk.error}")
            continue
        try:
            policy_error = _check_bound_evidence_policy(store, unit, walk)
        except StoreError as error:
            policy_error = str(error)
        if policy_error:
            failures.append(f"unit {unit.ref().label()!r}: {policy_error}")
        history_error = _red_before_first_green(
            walk,
            rebound_history=unit.rebound_history,
        )
        if history_error:
            failures.append(history_error)
        derived_summaries = fold_evidence_pack_summaries(
            (event for _digest, event in reversed(walk.events))
        )
        if walk.head.pack_summaries != derived_summaries:
            failures.append(
                f"unit {unit.ref().label()!r}: evidence-head per-pack summary "
                "does not match its immutable chain"
            )
        has_legacy = any(
            event.evidence_format == 1 for _, event in walk.events
        )
        all_legacy = all(
            event.evidence_format == 1 for _, event in walk.events
        )
        if snapshot.tier is not Tier.LIGHTWEIGHT and has_legacy:
            notices.append(
                f"unit {unit.ref().label()!r}: pre-D-17 evidence is not "
                "current-pack evidence"
            )
        found, red_seen, green = _pack_result(
            walk.events, unit.acceptance_test_set_digest
        )
        if (
            snapshot.tier is not Tier.LIGHTWEIGHT
            and unit.status in {UnitStatus.PUBLISHED, UnitStatus.RELEASE_BOUND}
            and unit.pack_binding != "rebound"
            and (
                not found
                or not green
                or not red_seen
            )
            and not all_legacy
        ):
            failures.append(
                f"unit {unit.ref().label()!r}: latest evidence for the "
                "current pack is not GREEN (test-set digest)"
            )
    walks_by_ref = {walk.head.ref(): walk for walk in walks}
    for unit in snapshot.units:
        if (
            unit.status is UnitStatus.SUPERSEDED
            or unit.pack_binding != "rebound"
        ):
            continue
        walk = walks_by_ref.get(unit.ref())
        if walk is None or walk.error or not _fresh_rebound_green(walk, unit):
            failures.append(
                f"unit {unit.ref().label()!r}: rebound after publication; "
                "a fresh GREEN later than the rebound evidence boundary is "
                "missing (no RED is required)"
            )
    return CheckResult(
        check_id=mk2.CHECK_EVIDENCE_CHAINS,
        verdict=Verdict.FAIL if failures else Verdict.PASS,
        detail="; ".join((*failures, *notices)),
    )


def _check_evidence_anchors(
    snapshot: Snapshot, walks: tuple[_ChainWalk, ...]
) -> CheckResult:
    match snapshot.anchor_mode:
        case AnchorMode.NONE:
            if tier_check_applies(snapshot, mk2.CHECK_EVIDENCE_ANCHORS):
                return CheckResult(
                    check_id=mk2.CHECK_EVIDENCE_ANCHORS,
                    verdict=Verdict.FAIL,
                    detail=(
                        f"{snapshot.tier.value} tier requires evidence anchoring; "
                        "anchor mode is none"
                    ),
                )
            return CheckResult(
                check_id=mk2.CHECK_EVIDENCE_ANCHORS,
                verdict=Verdict.NOT_APPLICABLE,
                detail="IR applicability rule not met: anchor-mode-is: ci",
            )
        case AnchorMode.CI:
            pass
        case _:
            assert_never(snapshot.anchor_mode)
    rows: list[tuple[Verdict, str]] = []
    for walk in walks:
        if walk.error:
            rows.append(
                (
                    Verdict.FAIL,
                    f"unit {walk.head.ref().label()!r}: chain unverified: {walk.error}",
                )
            )
            continue
        digests = {digest for digest, _ in walk.events}
        if walk.head.anchored == "GENESIS" and walk.events:
            rows.append(
                (
                    Verdict.NOT_CHECKED,
                    f"unit {walk.head.ref().label()!r} remains at GENESIS",
                )
            )
        elif walk.head.anchored != "GENESIS" and walk.head.anchored not in digests:
            rows.append(
                (
                    Verdict.FAIL,
                    f"unit {walk.head.ref().label()!r} has dangling anchor {walk.head.anchored!r}",
                )
            )
        elif not walk.head.anchor_run_id:
            rows.append(
                (
                    Verdict.NOT_CHECKED,
                    f"unit {walk.head.ref().label()!r} anchor has no workflow run claim",
                )
            )
        elif walk.head.anchored != walk.head.head:
            rows.append(
                (
                    Verdict.NOT_CHECKED,
                    f"unit {walk.head.ref().label()!r} anchor lags its head",
                )
            )
        else:
            rows.append((Verdict.PASS, ""))
    verdict = Verdict.PASS if not rows else compose(row[0] for row in rows)
    return CheckResult(
        check_id=mk2.CHECK_EVIDENCE_ANCHORS,
        verdict=verdict,
        detail="; ".join(detail for _, detail in rows if detail),
    )


def _check_bundle_inventories(store: Store, snapshot: Snapshot) -> CheckResult:
    subjects = tuple(
        release
        for release in snapshot.releases
        if release.bundle_inventory_digest
    )
    if not subjects:
        return CheckResult(
            check_id=mk2.CHECK_BUNDLE_INVENTORIES,
            verdict=Verdict.NOT_APPLICABLE,
            detail=(
                "IR applicability rule not met: subjects-present: "
                "bound-bundle-inventories"
            ),
        )
    failures: list[str] = []
    for release in subjects:
        try:
            decode_bundle_inventory(
                store.get_object(
                    ArtifactKind.BUNDLE_INVENTORY,
                    release.bundle_inventory_digest,
                )
            )
        except StoreError as error:
            failures.append(f"release {release.release_id!r}: {error}")
    return CheckResult(
        check_id=mk2.CHECK_BUNDLE_INVENTORIES,
        verdict=Verdict.FAIL if failures else Verdict.PASS,
        detail="; ".join(failures),
    )


def _check_pack_bound_objects(
    store: Store, snapshot: Snapshot, walks: tuple[_ChainWalk, ...]
) -> CheckResult:
    standing = check_pack_bound(snapshot)
    if standing.verdict is Verdict.NOT_APPLICABLE:
        return standing
    details: list[str] = [standing.detail] if standing.detail else []
    failed = standing.verdict is Verdict.FAIL
    walks_by_ref = {walk.head.ref(): walk for walk in walks}
    if snapshot.tier is Tier.HIGH:
        stale_rebounds = tuple(
            unit.ref().label()
            for unit in snapshot.units
            if unit.status is not UnitStatus.SUPERSEDED
            and unit.pack_binding == "rebound"
            and (
                (walk := walks_by_ref.get(unit.ref())) is None
                or walk.error
                or not _fresh_rebound_green(walk, unit)
            )
        )
        if stale_rebounds:
            failed = True
            details.append(
                "high: rebound units lack fresh GREEN: "
                + ", ".join(stale_rebounds)
            )
    for unit in snapshot.units:
        if (
            unit.status is UnitStatus.SUPERSEDED
            or not unit.acceptance_pack_digest
        ):
            continue
        try:
            decode_pack_inventory(
                store.get_object(
                    ArtifactKind.ACCEPTANCE_PACK,
                    unit.acceptance_pack_digest,
                )
            )
        except StoreError as error:
            failed = True
            details.append(
                f"unit {unit.ref().label()!r}: bound pack object is missing or undecodable: {error}"
            )
    return CheckResult(
        check_id=mk2.CHECK_PACK_BOUND,
        verdict=Verdict.FAIL if failed else Verdict.PASS,
        detail="; ".join(details),
    )


def _packs_bound_after_effects_required(store: Store, snapshot: Snapshot) -> set[str]:
    """Trace current packs to their introducing binding, within each unit version."""
    units = {
        unit.name: unit for unit in snapshot.units
        if unit.status is not UnitStatus.SUPERSEDED and unit.acceptance_pack_digest
    }
    pending = {name: unit.acceptance_pack_digest for name, unit in units.items()}
    bindings: dict[str, int] = {}
    required_revision: int | None = None
    digest = snapshot.event_head
    visited: set[str] = set()
    while digest and digest != "GENESIS":
        if digest in visited:
            raise StoreError("event chain cycle while checking effect declarations")
        visited.add(digest)
        record = decode_event_record(store.get_object(ArtifactKind.EVENT, digest))
        match record.folded_event:
            case EffectsRequired():
                required_revision = record.revision
            case AcceptancePackRebound(
                name=name, old_pack_digest=old_digest, new_pack_digest=new_digest,
            ) if name in pending:
                if pending[name] != new_digest:
                    raise StoreError(f"{units[name].ref().label()}: broken pack binding chain")
                pending[name] = old_digest
            case AcceptanceFrozen(name=name, pack_digest=pack_digest) | AcceptancePackBound(
                name=name, pack_digest=pack_digest,
            ) if name in pending and pack_digest:
                if pending[name] != pack_digest:
                    raise StoreError(f"{units[name].ref().label()}: broken pack binding chain")
                bindings[name] = record.revision
                del pending[name]
            case UnitSpecified(name=name) if name in pending:
                # Digests can be reused by another version of the same name.
                raise StoreError(f"{units[name].ref().label()}: pack binding origin not found")
            case PreLogHistoryRecorded(baseline=baseline):
                # The checkpoint attests to earlier bindings without inventing events.
                for name in tuple(pending):
                    unit = baseline.unit(name)
                    if (
                        unit is not None and unit.ref() == units[name].ref()
                        and unit.acceptance_pack_digest == pending[name]
                    ):
                        bindings[name] = record.revision
                        del pending[name]
        digest = record.prev
    if pending and snapshot.event_head:
        labels = ", ".join(units[name].ref().label() for name in sorted(pending))
        raise StoreError(f"{labels}: pack binding origin not found")
    if required_revision is None:
        return set()
    return {
        name for name, revision in bindings.items() if revision > required_revision
    }


def _check_effects_declared(
    store: Store, snapshot: Snapshot, project: str | None,
) -> CheckResult:
    declared = 0
    empty = 0
    undeclared: list[str] = []
    failures: list[str] = []
    try:
        bound_after_requirement = _packs_bound_after_effects_required(store, snapshot)
    except StoreError as error:
        bound_after_requirement = set()
        failures.append(f"effects binding history unavailable: {error}")
    for unit in sorted(snapshot.units, key=_unit_label):
        if unit.status is UnitStatus.SUPERSEDED:
            continue
        if not unit.acceptance_pack_digest:
            undeclared.append(unit.ref().label())
            continue
        try:
            inventory = decode_pack_inventory(store.get_object(
                ArtifactKind.ACCEPTANCE_PACK, unit.acceptance_pack_digest,
            ))
        except StoreError as error:
            failures.append(f"{unit.ref().label()}: pack inventory unavailable: {error}")
            continue
        if inventory.effects is None:
            undeclared.append(unit.ref().label())
            if unit.name in bound_after_requirement:
                failures.append(f"{unit.ref().label()}: bound after effects were required")
        else:
            declared += 1
            empty += not inventory.effects
            if project is not None and tier_check_applies(snapshot, mk2.CHECK_PACK_FILES_MATCH):
                entry = next(entry for entry in inventory.entries if entry.role == "effects")
                try:
                    data = read_pack_file(project, entry.path)
                except StoreError:
                    # Missing or changed files belong to check.pack-files-match.
                    continue
                if hashlib.sha256(data).hexdigest() != entry.sha256:
                    continue
                try:
                    matches = parse_effects_file(data) == inventory.effects
                except StoreError:
                    matches = False
                if not matches:
                    failures.append(
                        f"{unit.ref().label()}: effects file {entry.path!r} does not match embedded declaration"
                    )
    detail = f"{declared} declared ({empty} with no effects), {len(undeclared)} not declared"
    if undeclared:
        detail += ": " + ", ".join(undeclared)
    return CheckResult(
        check_id=mk2.CHECK_EFFECTS_DECLARED,
        verdict=Verdict.FAIL if failures else Verdict.PASS,
        detail=" ".join("; ".join((detail, *failures)).splitlines()),
    )


def _check_pack_files_match(
    store: Store, snapshot: Snapshot, project: str | None
) -> CheckResult:
    if not tier_check_applies(snapshot, mk2.CHECK_PACK_FILES_MATCH):
        return CheckResult(
            check_id=mk2.CHECK_PACK_FILES_MATCH,
            verdict=Verdict.NOT_APPLICABLE,
            detail=(
                f"IR tier matrix {snapshot.tier.value} cell: pack-file verification "
                "is not applicable; no project root verification required"
            ),
        )
    if project is None:
        return CheckResult(
            check_id=mk2.CHECK_PACK_FILES_MATCH,
            verdict=Verdict.NOT_CHECKED,
            detail="no project root; pass --project",
        )
    project_root = os.path.abspath(project)
    subjects = tuple(
        unit
        for unit in snapshot.units
        if unit.status is not UnitStatus.SUPERSEDED
        and unit.acceptance_pack_digest
    )
    if not subjects:
        return CheckResult(
            check_id=mk2.CHECK_PACK_FILES_MATCH,
            verdict=Verdict.NOT_APPLICABLE,
            detail=(
                "IR applicability rule not met: subjects-present: "
                "active-bound-pack-units"
            ),
        )
    failures: list[str] = []
    for unit in sorted(subjects, key=_unit_label):
        try:
            inventory = decode_pack_inventory(
                store.get_object(
                    ArtifactKind.ACCEPTANCE_PACK,
                    unit.acceptance_pack_digest,
                )
            )
        except StoreError as error:
            failures.append(
                f"unit {unit.ref().label()!r}: pack inventory unavailable: {error}"
            )
            continue
        try:
            # Hash effects and policy paths as raw files, just like specs.
            actual = build_pack_inventory(
                project_root,
                tuple(
                    entry.path
                    for entry in inventory.entries
                    if inventory.pack_format == 1 or entry.role in {"spec", "effects", "evidence"}
                ),
                tuple(
                    entry.path
                    for entry in inventory.entries
                    if inventory.pack_format >= 2 and entry.role == "test"
                ),
            )
        except StoreError as error:
            failures.append(f"unit {unit.ref().label()!r}: missing pack file: {error}")
            continue
        actual_by_path = {entry.path: entry for entry in actual.entries}
        for expected in inventory.entries:
            found = actual_by_path.get(expected.path)
            if found is None or found.size != expected.size or found.sha256 != expected.sha256:
                failures.append(
                    f"unit {unit.ref().label()!r}: changed pack file {expected.path!r}"
                )
    return CheckResult(
        check_id=mk2.CHECK_PACK_FILES_MATCH,
        verdict=Verdict.FAIL if failures else Verdict.PASS,
        detail="; ".join(
            (f"project root used: {project_root}", *failures)
        ),
    )


_FORMAL_RELATION_DIGEST_LIMIT = 8
_formal_relation_digests: OrderedDict[int, tuple[Relation, str]] = OrderedDict()
_formal_relation_digest_lock = Lock()


def formal_relation_digest(relation: Relation) -> str:
    """Stream the digest once while the relation is in the identity cache."""
    key = id(relation)
    with _formal_relation_digest_lock:
        cached = _formal_relation_digests.get(key)
    if cached is not None and cached[0] is relation:
        return cached[1]

    # Iterate the relation outside the lock (D-42 note, DEV-fm-02).
    digest = _stream_formal_relation_digest(relation)
    # Evicted entries are released only after the lock, so no finalizer runs under it.
    evicted: list[tuple[int, tuple[Relation, str]]] = []
    with _formal_relation_digest_lock:
        if key not in _formal_relation_digests:
            while len(_formal_relation_digests) >= _FORMAL_RELATION_DIGEST_LIMIT:
                evicted.append(_formal_relation_digests.popitem(last=False))
            # Keep the relation alive so its id cannot be reused while cached.
            _formal_relation_digests[key] = (relation, digest)
    evicted.clear()
    return digest


def _stream_formal_relation_digest(relation: Relation) -> str:
    """Hash the canonical relation document one state or transition at a time."""
    label = ArtifactKind.FORMAL_RELATION.value.encode("ascii")
    digest = hashlib.sha256(b"vouch-mk2/" + label + b"\x00")
    encode = json.JSONEncoder(
        ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode

    # Match the codec's sorted keys, array separators and trailing newline.
    digest.update(b'{"initial":')
    digest.update(encode(relation.initial).encode("utf-8"))
    for prefix, rows in (
        (b',"states":[', relation.states),
        (b',"transitions":[', relation.transitions),
    ):
        digest.update(prefix)
        for index, row in enumerate(rows):
            if index:
                digest.update(b",")
            digest.update(encode(row).encode("utf-8"))
        digest.update(b"]")
    digest.update(b"}\n")
    return digest.hexdigest()


def build_certificate(run: FormalRun) -> tuple[FormalCertificate, bytes]:
    tables_digest = digest_of(
        ArtifactKind.FORMAL_TABLES, encode_formal_tables(run.tables)
    )
    certificate = FormalCertificate(
        checker_version=CHECKER_VERSION,
        tables_digest=tables_digest,
        universes=tuple(
            sorted(
                (
                    universe.universe_name,
                    formal_relation_digest(universe.relation),
                    universe.state_count,
                    universe.transition_count,
                )
                for universe in run.universes
            )
        ),
        invariants=tuple(
            sorted(
                (
                    universe.universe_name,
                    verdict.invariant_id,
                    verdict.held,
                )
                for universe in run.universes
                for verdict in universe.invariants
            )
        ),
        witnesses=tuple(
            sorted(
                (
                    verdict.witness_id,
                    verdict.invariant_id,
                    verdict.discriminated,
                )
                for verdict in run.witnesses
            )
        ),
    )
    return certificate, encode_formal_certificate(certificate)


def _formal_failure(detail: str) -> CheckResult:
    return CheckResult(
        check_id=mk2.CHECK_FORMAL_CERTIFICATE,
        verdict=Verdict.FAIL,
        detail=detail,
    )


def _check_formal_certificate(store: Store, snapshot: Snapshot) -> CheckResult:
    digest = snapshot.formal_certificate_digest
    if not digest:
        return CheckResult(
            mk2.CHECK_FORMAL_CERTIFICATE,
            Verdict.NOT_APPLICABLE,
            "IR applicability rule not met: subjects-present: formal-certificate",
        )
    try:
        certificate = decode_formal_certificate(
            store.get_object(ArtifactKind.FORMAL_CERTIFICATE, digest)
        )
    except StoreError as error:
        return _formal_failure(f"missing/corrupt formal certificate: {error}")

    if certificate.checker_version != CHECKER_VERSION:
        return _formal_failure("checker_version mismatch")
    current_tables = encode_formal_tables(emit_tables())
    current_tables_digest = digest_of(ArtifactKind.FORMAL_TABLES, current_tables)
    if certificate.tables_digest != current_tables_digest:
        return _formal_failure("tables_digest mismatch with current emitted policy tables")
    try:
        recorded_tables = store.get_object(
            ArtifactKind.FORMAL_TABLES, certificate.tables_digest
        )
    except StoreError as error:
        return _formal_failure(f"recorded formal tables missing/corrupt: {error}")
    if recorded_tables != current_tables:
        return _formal_failure("recorded formal tables differ from current emitted tables")
    expected_universe_names = {universe.name for universe in UNIVERSES}
    recorded_universe_names = {row[0] for row in certificate.universes}
    if (
        recorded_universe_names != expected_universe_names
        or len(certificate.universes) != len(recorded_universe_names)
    ):
        return _formal_failure(
            "formal universe registry mismatch: "
            f"recorded={tuple(sorted(recorded_universe_names))!r}, "
            f"current={tuple(sorted(expected_universe_names))!r}"
        )
    for name, _relation_digest, state_count, transition_count in certificate.universes:
        if state_count < 1 or transition_count < 1:
            return _formal_failure(
                f"formal universe {name!r} records an empty relation"
            )
    failed_invariant = next(
        (
            (universe_name, invariant_id)
            for universe_name, invariant_id, held in certificate.invariants
            if not held
        ),
        None,
    )
    if failed_invariant is not None:
        return _formal_failure(f"invariant {failed_invariant!r} did not hold")
    all_invariant_ids = {invariant.invariant_id for invariant in INVARIANTS}
    expected_invariant_rows = {
        (universe.name, invariant_id)
        for universe in UNIVERSES
        for invariant_id in (
            universe.invariant_ids
            if universe.invariant_ids
            else tuple(sorted(all_invariant_ids))
        )
    }
    recorded_invariant_rows = {
        (universe_name, invariant_id)
        for universe_name, invariant_id, _held in certificate.invariants
    }
    if (
        recorded_invariant_rows != expected_invariant_rows
        or len(certificate.invariants) != len(recorded_invariant_rows)
    ):
        return _formal_failure("invariant registry mismatch")
    expected_witness_rows = {
        (witness.witness_id, witness.invariant_id) for witness in WITNESSES
    }
    recorded_witness_rows = {
        (witness_id, invariant_id)
        for witness_id, invariant_id, _discriminated in certificate.witnesses
    }
    if (
        recorded_witness_rows != expected_witness_rows
        or len(certificate.witnesses) != len(recorded_witness_rows)
    ):
        return _formal_failure("witness registry mismatch")
    failed_witness = next(
        (
            witness_id
            for witness_id, _invariant_id, discriminated in certificate.witnesses
            if not discriminated
        ),
        "",
    )
    if failed_witness:
        return _formal_failure(f"witness {failed_witness!r} did not discriminate")
    return CheckResult(
        mk2.CHECK_FORMAL_CERTIFICATE,
        Verdict.PASS,
        detail=(
            "cheap certificate verification passed for the narrowed obligation: "
            "the certificate object resolves at its recorded digest and decodes "
            "strictly; checker identity is current; recorded tables resolve and "
            "equal freshly emitted tables; invariant/witness rows cover the current "
            "registries and are all true; residual not performed by `check`: "
            "regenerating the reachable relations and executing M1-M12 and the "
            "witness mutations over them — that is `vouch-mk2 formal`'s job"
        ),
    )


def _check_map_freshness(store: Store, snapshot: Snapshot) -> CheckResult:
    committed = store.read_generated("map.json")
    if committed is None:
        return CheckResult(
            mk2.CHECK_MAP_FRESHNESS,
            Verdict.NOT_APPLICABLE,
            "map.json is absent; generate with `vouch-mk2 generate`",
        )
    expected = encode_system_map(
        system_map(snapshot),
        digest_of(ArtifactKind.STATE, encode_snapshot(snapshot)),
    )
    if committed == expected:
        return CheckResult(mk2.CHECK_MAP_FRESHNESS, Verdict.PASS, "")
    try:
        decode_system_map(committed)
    except StoreError as error:
        return CheckResult(
            mk2.CHECK_MAP_FRESHNESS,
            Verdict.FAIL,
            f"map.json is undecodable: {error}",
        )
    return CheckResult(
        mk2.CHECK_MAP_FRESHNESS,
        Verdict.FAIL,
        "map.json is stale: regenerate with `vouch-mk2 generate`",
    )


def _check_context_freshness(store: Store, snapshot: Snapshot) -> CheckResult:
    committed = store.read_generated("vouch-context.md")
    if committed is None:
        if store.read_generated("map.json") is None:
            return CheckResult(
                mk2.CHECK_CONTEXT_FRESHNESS,
                Verdict.NOT_APPLICABLE,
                "IR applicability rule not met: subjects-present: generated-context",
            )
        return CheckResult(
            mk2.CHECK_CONTEXT_FRESHNESS,
            Verdict.FAIL,
            "vouch-context.md is absent: regenerate with `vouch-mk2 generate`",
        )
    expected = agent_context(snapshot).encode("utf-8")
    if committed == expected:
        return CheckResult(mk2.CHECK_CONTEXT_FRESHNESS, Verdict.PASS, "")
    try:
        committed.decode("utf-8")
    except UnicodeDecodeError as error:
        return CheckResult(
            mk2.CHECK_CONTEXT_FRESHNESS,
            Verdict.FAIL,
            f"vouch-context.md is undecodable: {error}",
        )
    return CheckResult(
        mk2.CHECK_CONTEXT_FRESHNESS,
        Verdict.FAIL,
        "vouch-context.md is stale: regenerate with `vouch-mk2 generate`",
    )


def _check_workflow_current(store: Store, project: str | None) -> CheckResult:
    check_id = mk2.CHECK_WORKFLOW_CURRENT
    remedy = "run `refresh-workflow --project PATH` from the pinned lock"
    try:
        if not store.has_init_config():
            return CheckResult(check_id, Verdict.NOT_APPLICABLE, "no config.json in store root")
        if project is None:
            return CheckResult(check_id, Verdict.NOT_APPLICABLE, "no project root supplied")
        if workflow_is_current(project):
            return CheckResult(check_id, Verdict.PASS, "")
    except (OSError, StoreError) as error:
        return CheckResult(check_id, Verdict.FAIL, f"{WORKFLOW_PATH}: {error}; {remedy}")
    return CheckResult(check_id, Verdict.FAIL, f"{WORKFLOW_PATH} is missing or differs; {remedy}")


def run_artifact_checks(
    store: Store,
    snapshot: Snapshot,
    *,
    project: str | None = None,
    inferred_project: str | None = None,
) -> tuple[CheckResult, ...]:
    """Run all IR-declared artifact checks, reusing one parent walk per head."""
    # Pack checks can use the CLI's inferred root. Workflow freshness requires
    # the caller to supply one explicitly.
    pack_project = project if project is not None else inferred_project
    walks = tuple(_walk_chain(store, head) for head in snapshot.evidence_heads)
    return tuple(
        sorted(
            (
                _check_evidence_chains(store, snapshot, walks),
                _check_event_log(store, snapshot),
                _check_evidence_anchors(snapshot, walks),
                _check_bundle_inventories(store, snapshot),
                _check_formal_certificate(store, snapshot),
                _check_map_freshness(store, snapshot),
                _check_context_freshness(store, snapshot),
                _check_pack_bound_objects(store, snapshot, walks),
                _check_pack_files_match(store, snapshot, pack_project),
                _check_workflow_current(store, project),
                _check_effects_declared(store, snapshot, pack_project),
            ),
            key=_check_id,
        )
    )


def emit_system_map(store: Store) -> bytes:
    """Read one snapshot, emit its canonical map, and return the written bytes."""
    snapshot = store.read_snapshot()
    data = encode_system_map(
        system_map(snapshot),
        digest_of(ArtifactKind.STATE, encode_snapshot(snapshot)),
    )
    with store.write_locked():
        store.write_generated("map.json", data)
    return data


def emit_context(store: Store, target: str | None) -> str:
    """Emit store context and safely suggest changes to an optional caller path.

    D-6 sidecar pattern: an existing target whose bytes differ is NEVER touched;
    the emission goes to ``<target>.vouch-suggested``. Symlinked targets are
    refused rather than followed."""
    snapshot = store.read_snapshot()
    data = agent_context(snapshot).encode("utf-8")
    with store.write_locked():
        store.write_generated("vouch-context.md", data)
    if target is None:
        return store.generated_path("vouch-context.md")
    current = read_regular_nofollow(target, "context target")
    destination = target if current is None or current == data else target + ".vouch-suggested"
    write_atomic(destination, data, 0o644, "generated context")
    return destination


def _rebuild_evidence_head_summaries(
    store: Store, snapshot: Snapshot
) -> tuple[Snapshot, int]:
    """Replace only summary caches, after validating their immutable chains."""
    walks = tuple(_walk_chain(store, head) for head in snapshot.evidence_heads)
    problems: list[str] = []
    for walk in walks:
        if walk.error:
            problems.append(f"unit {walk.head.ref().label()!r}: {walk.error}")
            continue
        for digest, event in walk.events:
            if not evidence_kind_outcome_coherent(event.kind, event.outcome):
                problems.append(
                    f"unit {walk.head.ref().label()!r}: incoherent evidence object "
                    f"{digest!r} at sequence {event.sequence}"
                )
    if problems:
        raise StoreError(
            "cannot rebuild evidence-head summaries from immutable chains: "
            + "; ".join(problems)
        )

    rebuilt = 0
    heads: list[EvidenceHead] = []
    for walk in walks:
        summaries = fold_evidence_pack_summaries(
            (event for _digest, event in reversed(walk.events))
        )
        if summaries != walk.head.pack_summaries:
            rebuilt += 1
            heads.append(replace(walk.head, pack_summaries=summaries))
        else:
            heads.append(walk.head)
    return replace(snapshot, evidence_heads=tuple(heads)), rebuilt


def _refuse_event_log_downgrade_signals(
    store: Store, document: Mapping[str, object]
) -> None:
    """Refuse to turn evidence of a prior higher format into a fresh baseline."""
    raw_format = document.get("state_format", 0)
    found: list[str] = []
    high_water = store.read_state_format_high_water()
    if (
        high_water is not None
        and type(raw_format) is int
        and raw_format < high_water
    ):
        found.append(
            f"declared state_format {raw_format} is lower than the store's "
            f"high-water mark {high_water}"
        )
    if raw_format == 3 or (type(raw_format) is int and 0 <= raw_format < 3):
        if "event_head" in document:
            found.append("raw state.json contains an 'event_head' key")
        event_objects = store.canonical_object_digests(ArtifactKind.EVENT)
        if event_objects:
            found.append(
                f"canonical event object in ArtifactKind.EVENT {event_objects[0]!r}"
            )
    if found:
        raise UpgradeRefused(
            "format upgrade refused because " + " and ".join(found),
            operator_hint=(
                "restore the correct state and event head from the store's git "
                "history, then retry; do not create a new pre-log baseline"
            ),
        )


def _count_legacy_merges(store: Store, head: str) -> int:
    count = 0
    visited: set[str] = set()
    digest = head
    while digest and digest != "GENESIS":
        if digest in visited:
            raise StoreError(f"event chain cycle at {digest!r}")
        visited.add(digest)
        record = decode_event_record(store.get_object(ArtifactKind.EVENT, digest))
        if record.event_format == 1 and isinstance(record.folded_event, MergeRecorded):
            count += 1
        digest = record.prev
    return count


def upgrade_store(
    store: Store,
    *,
    dry_run: bool,
    published_once: Mapping[str, bool],
    actor: str | None = None,
    run_id: str | None = None,
) -> UpgradeResult:
    """Validate and apply one format upgrade, then regenerate projections.

    A real operation holds one outer writer lock across the raw state read,
    pure document upgrade, strict decode, authoritative replacement, and both
    projection writes. A dry run performs the same preparation read-only.
    """
    if dry_run:
        document = decode_raw_document(store.read_state_bytes())
        _refuse_event_log_downgrade_signals(store, document)
        upgraded, steps = upgrade_document(
            document,
            published_once=published_once,
            store_name=os.path.dirname(store.generated_path("map.json")),
        )
        snapshot = decode_snapshot(encode_document(upgraded))
        rebuilt = 0
        if steps != [(6, 7)]:
            snapshot, rebuilt = _rebuild_evidence_head_summaries(store, snapshot)
        encode_snapshot(snapshot)
        return UpgradeResult(
            steps=tuple(steps),
            assertions=tuple(sorted(published_once.items())) if steps else (),
            projections_regenerated=False,
            evidence_head_summaries_rebuilt=rebuilt,
            version_1_merge_markers=_count_legacy_merges(store, snapshot.event_head),
        )

    with store.write_locked():
        original = store.read_state_bytes()
        document = decode_raw_document(original)
        _refuse_event_log_downgrade_signals(store, document)
        upgraded, steps = upgrade_document(
            document,
            published_once=published_once,
            store_name=os.path.dirname(store.generated_path("map.json")),
        )
        snapshot = decode_snapshot(encode_document(upgraded))
        legacy_merges = _count_legacy_merges(store, snapshot.event_head)
        rebuilt = 0
        if steps != [(6, 7)]:
            snapshot, rebuilt = _rebuild_evidence_head_summaries(store, snapshot)
        event_objects: tuple[tuple[ArtifactKind, bytes], ...] = ()
        if (3, 4) in steps:
            baseline = replace(snapshot, event_head="")
            snapshot, event_objects, _records = build_pre_log_checkpoint(
                baseline,
                description=(
                    f"pre-log revisions 1..{baseline.revision}: git history only"
                ),
                actor=default_actor() if actor is None else actor,
                run_id=ci_run_id() if run_id is None else run_id,
            )
        encoded = encode_document(upgraded) if steps == [(6, 7)] else encode_snapshot(snapshot)
        state_upgraded = bool(steps) or encoded != original
        if state_upgraded:
            if event_objects:
                store.commit(
                    snapshot,
                    objects=event_objects,
                    expected_revision=snapshot.revision,
                    allow_format_upgrade=True,
                )
            else:
                store.replace_state_for_upgrade(encoded)
        # A successful no-op upgrade of an older current-format checkout also
        # establishes the mark; state-writing paths raise it before replacement.
        store.raise_state_format_high_water(CURRENT_STATE_FORMAT)
        try:
            emit_system_map(store)
            emit_context(store, None)
        except Exception as error:
            raise ProjectionRegenerationError(
                state_upgraded=state_upgraded,
                error=error,
            ) from error
    return UpgradeResult(
        steps=tuple(steps),
        assertions=tuple(sorted(published_once.items())) if steps else (),
        projections_regenerated=True,
        evidence_head_summaries_rebuilt=rebuilt,
        version_1_merge_markers=legacy_merges,
    )


def record_evidence(
    store: Store,
    event: EvidenceEvent,
    *,
    actor: str | None = None,
    run_id: str = "",
    captured_pack_digest: str | None = None,
    test_report_data: bytes | None = None,
    reads_report_data: bytes | None = None,
) -> str:
    with store.write_locked():
        snapshot = store.read_snapshot()
        data = encode_evidence_event(event)
        digest = digest_of(ArtifactKind.EVIDENCE, data)
        decision = decide(
            snapshot,
            RecordEvidence(
                event,
                digest,
                captured_pack_digest=captured_pack_digest,
            ),
        )
        if not isinstance(decision, Accepted):
            raise RefusedError(decision.violations)
        objects = [(ArtifactKind.EVIDENCE, data)]
        if test_report_data is not None:
            if digest_of(ArtifactKind.TEST_REPORT, test_report_data) != event.test_report:
                raise StoreError("evidence.test-report-invalid: report digest does not match evidence")
            decode_test_report(test_report_data)
            objects.append((ArtifactKind.TEST_REPORT, test_report_data))
        elif event.test_report:
            raise StoreError("evidence.test-report-invalid: report data is required")
        if reads_report_data is not None:
            if digest_of(ArtifactKind.READS_REPORT, reads_report_data) != event.reads_report:
                raise StoreError("evidence.reads-report-invalid: report digest does not match evidence")
            decode_reads_report(reads_report_data)
            objects.append((ArtifactKind.READS_REPORT, reads_report_data))
        elif event.reads_report:
            raise StoreError("evidence.reads-report-invalid: report data is required")
        commit_events(
            store,
            snapshot,
            decision.events,
            actor=default_actor() if actor is None else actor,
            run_id=run_id,
            objects=objects,
        )
    return digest


def record_formal_certificate(
    store: Store,
    run: FormalRun | None = None,
    *,
    actor: str | None = None,
    run_id: str = "",
) -> str:
    if run is None:
        run = run_formal()
    if not passed(run):
        failed_invariants = tuple(
            (universe.universe_name, verdict.invariant_id)
            for universe in run.universes
            for verdict in universe.invariants
            if not verdict.held
        )
        failed_witnesses = tuple(
            verdict.witness_id
            for verdict in run.witnesses
            if not verdict.discriminated
        )
        raise StoreError(
            "formal run failed: "
            f"invariants={failed_invariants!r}, witnesses={failed_witnesses!r}"
        )
    _certificate, data = build_certificate(run)
    digest = digest_of(ArtifactKind.FORMAL_CERTIFICATE, data)
    with store.write_locked():
        snapshot = store.read_snapshot()
        decision = decide(snapshot, RecordFormalCertificate(digest))
        if not isinstance(decision, Accepted):
            raise RefusedError(decision.violations)
        formal_objects = (
            (ArtifactKind.FORMAL_CERTIFICATE, data),
            (ArtifactKind.FORMAL_TABLES, encode_formal_tables(run.tables)),
        )
        commit_events(
            store,
            snapshot,
            decision.events,
            actor=default_actor() if actor is None else actor,
            run_id=run_id,
            objects=formal_objects,
        )
    return digest
