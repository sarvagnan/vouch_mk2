"""Canonical Snapshot serialization and its single strict JSON ingress.

Format 1 and later declare ``state_format``; absence denotes legacy format 0.
Strict reads accept only :data:`CURRENT_STATE_FORMAT`; older formats require
``vouch-mk2 upgrade`` and newer formats require a newer Vouch executable.

Event records are the immutable exception to that live-state rule. Every
format-versioned payload embedded in a content-addressed event is decoded at
the format its bytes declare and upgraded only in memory before replay. An
event record is never rewritten merely because the live state format changes.
"""

from __future__ import annotations

import io
import json
import re
import shlex
import types
from collections.abc import Callable, Mapping
from dataclasses import fields, is_dataclass
from enum import Enum
from typing import assert_never, cast, get_args, get_origin, get_type_hints

from vouch_mk2.core.evidence_policy import JUNIT_TOKEN, READS_TOKEN, count_token
from vouch_mk2.core.invariants import (
    valid_command_line,
    valid_unit_identifier,
    validate_snapshot,
)
from vouch_mk2.core.model import (
    ActionEffect,
    ActionOutcome,
    ObservationEffect,
    AnchorMode,
    BundleInventory,
    ClosureRecord,
    ClosureTriggerKind,
    CiException,
    CiPolicy,
    Deviation,
    DeviationStatus,
    DeviationType,
    EvidenceEvent,
    EvidenceHead,
    EvidenceKind,
    EvidenceOutcome,
    EvidencePackSummary,
    EvidencePolicy,
    InventoryEntry,
    LaunchCriteria,
    PackEntry,
    PackInventory,
    PackRebound,
    READS_REPORT_EVIDENCE_FORMAT,
    ReadsReport,
    Release,
    ReleaseArchetype,
    ReleaseState,
    Snapshot,
    TEST_REPORT_EVIDENCE_FORMAT,
    TestOutcome,
    TestReport,
    Tier,
    Unit,
    UnitRef,
    UnitStatus,
    UnlistedReads,
)
from vouch_mk2.core import events as event_module
from vouch_mk2.core.events import Event, EventRecord
from vouch_mk2.formal.certificate import FormalCertificate
from vouch_mk2.formal.explore import EmittedTables, Relation
from vouch_mk2.projections.next_actions import NextAction
from vouch_mk2.projections.status_facts import StatusFacts
from vouch_mk2.projections.system_map import (
    SystemMap,
    SystemMapDeviation,
    SystemMapRelease,
    SystemMapUnit,
)
from vouch_mk2.store.errors import DecodeError, StoreError
from vouch_mk2.store.paths import RelPath


CURRENT_STATE_FORMAT = 7
CURRENT_EVIDENCE_FORMAT = READS_REPORT_EVIDENCE_FORMAT
MAX_TEST_REPORT_CASES = 100_000
_REPORT_FIELDS = frozenset({"test_report", "reads_report"})


def _canonical_json(document: object) -> bytes:
    text = json.dumps(
        document,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return text.encode("utf-8") + b"\n"


def encode_document(document: object) -> bytes:
    """Encode a raw state document with the codec's canonical JSON spelling."""
    return _canonical_json(document)


def _event_wire_value(value: object) -> object:
    if isinstance(value, Snapshot):
        return json.loads(encode_snapshot(value))
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, EvidenceEvent):
        report_fields = _report_fields(value)
        return {
            **{
                field.name: _event_wire_value(getattr(value, field.name))
                for field in fields(value)
                if field.name not in _REPORT_FIELDS
            },
            **report_fields,
        }
    if is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _event_wire_value(getattr(value, field.name))
            for field in fields(value)
        }
    if tuple in type(value).__mro__:
        return [
            _event_wire_value(item)
            for item in cast(tuple[object, ...], value)
        ]
    if list in type(value).__mro__:
        return [_event_wire_value(item) for item in cast(list[object], value)]
    return value


def _event_payload(event: Event) -> dict[str, object]:
    value = _event_wire_value(event)
    if type(value) is not dict:
        raise StoreError(f"event {type(event).__name__}: payload must encode as an object")
    return cast(dict[str, object], value)


def encode_event_record(record: EventRecord) -> bytes:
    """Encode a new canonical event record using current payload formats."""
    event = record.folded_event
    if isinstance(event, event_module.AnchorAdvanced) and event.unit_version == "":
        raise StoreError("an AnchorAdvanced record must name its resolved unit_version")
    document: dict[str, object] = {
        "actor": record.actor,
        "event": type(event).__name__,
        "pack_digest": record.pack_digest,
        "payload": _event_payload(event),
        "prev": record.prev,
        "recorded_at": record.recorded_at,
        "revision": record.revision,
        "run_id": record.run_id,
    }
    if record.event_format == 2:
        document["event_format"] = 2
        if record.origin:
            document["origin"] = record.origin
            document["origin_format"] = record.origin_format
        elif isinstance(event, event_module.MergeRecorded):
            document["satisfied"] = list(record.satisfied)
        if record.generated:
            document["generated"] = True
    elif record.event_format != 1:
        raise StoreError(f"unsupported event format {record.event_format}")
    return _canonical_json(document)


def _pack_rebound_object(rebound: PackRebound) -> dict[str, object]:
    return {
        "evidence_head_sequence": rebound.evidence_head_sequence,
        "new_inventory_digest": rebound.new_inventory_digest,
        "new_test_set_digest": rebound.new_test_set_digest,
        "old_inventory_digest": rebound.old_inventory_digest,
        "old_test_set_digest": rebound.old_test_set_digest,
        "reason": rebound.reason,
    }


def encode_snapshot(snapshot: Snapshot) -> bytes:
    """Encode every Snapshot field as stable canonical JSON plus one newline."""
    document = {
        "anchor_mode": snapshot.anchor_mode.value,
        **({"effects_required": True} if snapshot.effects_required else {}),
        "tier": snapshot.tier.value,
        "formal_certificate_digest": snapshot.formal_certificate_digest,
        "deviations": [
            {
                "amendment_version": deviation.amendment_version,
                "deviation_id": deviation.deviation_id,
                "deviation_type": deviation.deviation_type.value,
                "impact_set": list(deviation.impact_set),
                "release_impact_set": list(deviation.release_impact_set),
                "status": deviation.status.value,
                "unit": {
                    "name": deviation.unit.name,
                    "version": deviation.unit.version,
                },
            }
            for deviation in snapshot.deviations
        ],
        "revision": snapshot.revision,
        "event_head": snapshot.event_head,
        "state_format": CURRENT_STATE_FORMAT,
        "evidence_heads": [
            {
                "anchored": head.anchored,
                "anchor_run_id": head.anchor_run_id,
                "head": head.head,
                "head_sequence": head.head_sequence,
                "unit_name": head.unit_name,
                "unit_version": head.unit_version,
                "pack_summaries": [
                    {
                        "green": summary.green,
                        "pack_digest": summary.pack_digest,
                        "red_seen": summary.red_seen,
                    }
                    for summary in head.pack_summaries
                ],
            }
            for head in snapshot.evidence_heads
        ],
        "releases": [
            {
                "archetype": release.archetype.value,
                "closure": (
                    None
                    if release.closure is None
                    else {
                        "no_completion_claim": (
                            release.closure.no_completion_claim
                        ),
                        "observations": list(release.closure.observations),
                        "roster_snapshot": [
                            [name, version, status]
                            for name, version, status in release.closure.roster_snapshot
                        ],
                        "trigger": release.closure.trigger,
                        "trigger_kind": release.closure.trigger_kind.value,
                    }
                ),
                "criteria": (
                    None
                    if release.criteria is None
                    else {
                        "go_no_go_authority": (
                            release.criteria.go_no_go_authority
                        ),
                        "launch_criteria": list(
                            release.criteria.launch_criteria
                        ),
                        "rollback_triggers": list(
                            release.criteria.rollback_triggers
                        ),
                        "verification_window": (
                            release.criteria.verification_window
                        ),
                    }
                ),
                "includes": [
                    {"name": ref.name, "version": ref.version}
                    for ref in release.includes
                ],
                "release_id": release.release_id,
                "state": release.state.value,
                "bundle_inventory_digest": release.bundle_inventory_digest,
            }
            for release in snapshot.releases
        ],
        "units": [
            {
                "acceptance_pack_version": unit.acceptance_pack_version,
                "acceptance_pack_digest": unit.acceptance_pack_digest,
                "acceptance_test_set_digest": unit.acceptance_test_set_digest,
                "previous_acceptance_pack_digest": unit.previous_acceptance_pack_digest,
                "refreeze_green_required": unit.refreeze_green_required,
                "depends_on": list(unit.depends_on),
                "name": unit.name,
                "pack_history": list(unit.pack_history),
                **(
                    {
                        "rebound_history": [
                            _pack_rebound_object(rebound)
                            for rebound in unit.rebound_history
                        ]
                    }
                    if unit.rebound_history
                    else {}
                ),
                "published_once": unit.published_once,
                "status": unit.status.value,
                "version": unit.version,
                **(
                    {"pack_binding": unit.pack_binding}
                    if unit.pack_binding in {"late", "rebound"}
                    else {}
                ),
            }
            for unit in snapshot.units
        ],
        **(
            {"ci_policy": snapshot.ci_policy.value}
            if snapshot.ci_policy is not CiPolicy.LEDGER
            else {}
        ),
        **(
            {
                "ci_exceptions": [
                    {"name": item.unit_name, "reason": item.reason}
                    for item in snapshot.ci_exceptions
                ]
            }
            if snapshot.ci_exceptions
            else {}
        ),
    }
    return _canonical_json(document)


def _format_report_fields(evidence_format: int) -> frozenset[str]:
    """The report fields a record of this evidence format spells out."""
    if evidence_format == READS_REPORT_EVIDENCE_FORMAT:
        return _REPORT_FIELDS
    if evidence_format == TEST_REPORT_EVIDENCE_FORMAT:
        return frozenset({"test_report"})
    return frozenset()


def _report_fields(event: EvidenceEvent) -> dict[str, str]:
    names = _format_report_fields(event.evidence_format)
    if event.test_report and "test_report" not in names:
        raise StoreError("only format-3 and format-4 evidence can carry test_report")
    if event.reads_report and "reads_report" not in names:
        raise StoreError("only format-4 evidence can carry reads_report")
    return _decode_report_fields(
        {"test_report": event.test_report, "reads_report": event.reads_report},
        event.evidence_format, "",
    )


def _decode_report_fields(
    obj: Mapping[str, object], evidence_format: int, path: str,
) -> dict[str, str]:
    """Check the report digests a record of this format spells out; only format 4's test
    report may be empty."""
    return {
        name: _digest(
            obj[name], _child(path, name),
            allow_empty=(
                name == "test_report" and evidence_format == READS_REPORT_EVIDENCE_FORMAT
            ),
        )
        for name in sorted(_format_report_fields(evidence_format))
    }


def encode_evidence_event(event: EvidenceEvent) -> bytes:
    body = {
            "command_line": event.command_line,
            "kind": event.kind.value,
            "outcome": event.outcome.value,
            "parent": event.parent,
            "recorded_at": event.recorded_at,
            "sequence": event.sequence,
            "unit": {"name": event.unit.name, "version": event.unit.version},
    }
    body.update(_report_fields(event))
    if event.evidence_format == 1:
        if event.pack_digest:
            raise StoreError("legacy evidence format cannot carry pack_digest")
        return _canonical_json(body)
    if not 2 <= event.evidence_format <= CURRENT_EVIDENCE_FORMAT:
        raise StoreError(
            f"unsupported evidence format {event.evidence_format}; "
            f"expected 2 to {CURRENT_EVIDENCE_FORMAT}"
        )
    body["evidence_format"] = event.evidence_format
    body["pack_digest"] = event.pack_digest
    return _canonical_json(body)


def valid_test_id(test_id: str) -> bool:
    return 1 <= len(test_id) <= 4096 and test_id.isprintable() and "::" in test_id


def encode_test_report(report: TestReport, *, max_bytes: int) -> bytes:
    """Encode the sorted ID-to-outcome object, bounding its escaped size."""
    if not 1 <= len(report) <= MAX_TEST_REPORT_CASES:
        raise StoreError(f"test report must contain 1..{MAX_TEST_REPORT_CASES} test cases")
    with io.BytesIO() as encoded:
        encoded.write(b"{")
        separator = b""
        for test_id in sorted(report):
            if not valid_test_id(test_id):
                raise StoreError("test report IDs must be 1..4096 printable characters")
            key = json.dumps(test_id, ensure_ascii=False).encode("utf-8")
            entry = separator + key + b':"' + report[test_id].value.encode("ascii") + b'"'
            if encoded.tell() + len(entry) + len(b"}\n") > max_bytes:
                raise StoreError(f"encoded test report exceeds the {max_bytes}-byte artifact bound")
            encoded.write(entry)
            separator = b","
        encoded.write(b"}\n")
        return encoded.getvalue()


def encode_reads_report(report: ReadsReport, *, max_bytes: int) -> bytes:
    """Encode the canonical reads report, refusing one over the artifact bound."""
    encoded = _canonical_json(
        {"files": report["files"], "unlisted": {**report["unlisted"]}}
    )
    if len(encoded) > max_bytes:
        raise StoreError(f"encoded reads report exceeds the {max_bytes}-byte artifact bound")
    return encoded


def encode_bundle_inventory(inventory: BundleInventory) -> bytes:
    # Enforce the decoder's invariants at encode time too: a supported API
    # must never durably commit an artifact that can never be read back.
    previous = ""
    for entry in inventory.entries:
        RelPath.parse(entry.path)
        if entry.path <= previous and previous:
            raise StoreError(
                f"inventory entries must be strictly sorted by path; "
                f"{entry.path!r} follows {previous!r}"
            )
        previous = entry.path
    return _canonical_json(
        {
            "entries": [
                {"digest": entry.digest, "path": entry.path}
                for entry in inventory.entries
            ],
            "exclusions": list(inventory.exclusions),
        }
    )


def _effect_name(effect: ObservationEffect | ActionEffect) -> str:
    return effect.name


def effects_objects(
    effects: tuple[ObservationEffect | ActionEffect, ...],
) -> list[dict[str, object]]:
    """Canonical effect objects shared by inventory encoding and presentation."""
    result: list[dict[str, object]] = []
    for effect in sorted(effects, key=_effect_name):
        match effect:
            case ObservationEffect():
                row: dict[str, object] = {
                    "kind": "observation", "name": effect.name,
                    "source": effect.source, "capture": effect.capture,
                }
            case ActionEffect():
                if not isinstance(effect.outcome, ActionOutcome):
                    raise StoreError("effect outcome must be an ActionOutcome")
                row = {
                    "kind": "action", "name": effect.name,
                    "system": effect.system, "outcome": effect.outcome.value,
                }
            case _:
                assert_never(effect)
        if effect.detail:
            row["detail"] = effect.detail
        elif not isinstance(effect.detail, str):
            raise StoreError("effect detail must be a string")
        result.append(row)
    # Apply the same strict field and uniqueness rules at both ingresses.
    try:
        _decode_effects(result)
    except DecodeError as error:
        raise StoreError(str(error)) from error
    return result


def _effect_string(value: object, path: str) -> str:
    text = _string(value, path)
    if not text.strip():
        raise DecodeError(f"{path}: expected a non-blank string")
    return text


def _decode_effects(value: object) -> tuple[ObservationEffect | ActionEffect, ...]:
    result: list[ObservationEffect | ActionEffect] = []
    names: set[str] = set()
    for index, raw in enumerate(_array(value, "effects")):
        path = f"effects[{index}]"
        obj = _object(raw, path)
        kind = _string(obj.get("kind"), f"{path}.kind")
        if kind == "observation":
            required = frozenset({"kind", "name", "source", "capture"})
        elif kind == "action":
            required = frozenset({"kind", "name", "system", "outcome"})
        else:
            raise DecodeError(f"{path}.kind: expected observation or action")
        obj = _fields(obj, path, required, frozenset({"detail"}))
        for key, value in obj.items():
            if isinstance(value, str):
                try:
                    value.encode("utf-8")
                except UnicodeEncodeError as error:
                    raise DecodeError(
                        f"{path}.{key}: must be valid UTF-8 without surrogate code points"
                    ) from error
        name = _effect_string(obj["name"], f"{path}.name")
        if re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", name) is None:
            raise DecodeError(f"{path}.name: expected a lowercase hyphenated name")
        if name in names:
            raise DecodeError(f"{path}.name: duplicate name {name!r}")
        names.add(name)
        detail = _string(obj.get("detail", ""), f"{path}.detail")
        if kind == "observation":
            result.append(ObservationEffect(
                name, _effect_string(obj["source"], f"{path}.source"),
                _effect_string(obj["capture"], f"{path}.capture"), detail,
            ))
        else:
            result.append(ActionEffect(
                name, _effect_string(obj["system"], f"{path}.system"),
                _enum_value(obj["outcome"], f"{path}.outcome", ActionOutcome), detail,
            ))
    return tuple(sorted(result, key=_effect_name))


def decode_effects_file(data: bytes) -> tuple[ObservationEffect | ActionEffect, ...]:
    obj = _fields(
        _decode_json(data, "effects file"), "",
        frozenset({"effects_format", "effects"}),
    )
    if _integer(obj["effects_format"], "effects_format") != 1:
        raise DecodeError("effects_format: expected 1")
    return _decode_effects(obj["effects"])


def _decode_evidence_policy(value: object, path: str) -> EvidencePolicy:
    obj = _fields(
        value, path, frozenset({"evidence_format"}), frozenset({"command", "reports"}),
    )
    if _integer(obj["evidence_format"], _child(path, "evidence_format")) != 1:
        raise DecodeError(f"{_child(path, 'evidence_format')}: expected 1")
    reports_required = "reports" in obj
    if reports_required and obj["reports"] != "required":
        raise DecodeError(f"{_child(path, 'reports')}: expected 'required'")
    if "command" not in obj:
        if not reports_required:
            raise DecodeError(f"{path or '$'}: expected command, reports or both")
        return EvidencePolicy(reports_required=True)

    command_path = _child(path, "command")
    command = _strings(obj["command"], command_path)
    if not command or not all(command):
        raise DecodeError(f"{command_path}: expected a non-empty list of non-empty strings")
    token_count = sum(argument.count(JUNIT_TOKEN) for argument in command)
    if token_count > 1 or (reports_required and token_count != 1):
        raise DecodeError(
            f"{command_path}: expected at most one {JUNIT_TOKEN} token, "
            "exactly one with required reports"
        )
    if not valid_command_line(shlex.join(command)):
        raise DecodeError(f"{command_path}: stored command must contain 1..4096 printable characters")
    return EvidencePolicy(command, reports_required)


def decode_evidence_policy_file(data: bytes) -> EvidencePolicy:
    try:
        value = _decode_json(data, "evidence-policy file")
    except (ValueError, RecursionError) as error:
        raise DecodeError(f"$: invalid JSON: {error}") from error
    policy = _decode_evidence_policy(value, "")
    # Only a new file is held to this: an inventory frozen before D-64 may repeat the token.
    if count_token(policy.command, READS_TOKEN) > 1:
        raise DecodeError(f"command: expected at most one {READS_TOKEN} token")
    return policy


def _evidence_policy_object(policy: EvidencePolicy) -> dict[str, object]:
    obj: dict[str, object] = {"evidence_format": 1}
    if policy.command:
        obj["command"] = list(policy.command)
    if policy.reports_required:
        obj["reports"] = "required"
    if _decode_evidence_policy(obj, "evidence_policy") != policy:
        raise StoreError("invalid acceptance pack evidence policy")
    return obj


def encode_pack_inventory(inventory: PackInventory) -> bytes:
    """Encode one canonical acceptance-pack inventory (D-14)."""
    if not inventory.entries:
        raise StoreError("acceptance pack inventory must contain at least one entry")
    if type(inventory.pack_format) is not int or inventory.pack_format not in {1, 2, 3}:
        raise StoreError(
            f"unsupported acceptance pack format {inventory.pack_format}; expected 1, 2 or 3"
        )
    if inventory.pack_format == 2 and not any(
        entry.role == "test" for entry in inventory.entries
    ):
        raise StoreError(
            "acceptance pack format 2 must contain at least one role 'test' entry"
        )
    if inventory.pack_format == 3:
        if (
            inventory.effects is None
            or sum(entry.role == "effects" for entry in inventory.entries) != 1
            or len(inventory.entries) < 2
        ):
            raise StoreError(
                "pack format 3 requires effects, exactly one effects entry and another entry"
            )
    elif inventory.effects is not None:
        raise StoreError("legacy pack formats cannot carry effects")
    policy = inventory.evidence_policy
    if sum(entry.role == "evidence" for entry in inventory.entries) != int(policy is not None):
        raise StoreError("acceptance pack evidence policy requires exactly one evidence entry")
    if policy is not None and not any(
        entry.role in {"", "spec", "test"} for entry in inventory.entries
    ):
        raise StoreError("acceptance pack evidence policy requires a spec or test entry")
    previous = ""
    for entry in inventory.entries:
        RelPath.parse(entry.path)
        if previous and entry.path <= previous:
            raise StoreError(
                "pack inventory entries must be strictly sorted by path; "
                f"{entry.path!r} follows {previous!r}"
            )
        if len(entry.sha256) != 64 or any(
            character not in "0123456789abcdef" for character in entry.sha256
        ):
            raise StoreError(
                f"pack entry {entry.path!r}: sha256 must be 64 lowercase hexadecimal characters"
            )
        if type(entry.size) is not int or entry.size < 0:
            raise StoreError(f"pack entry {entry.path!r}: size must be non-negative")
        if inventory.pack_format == 1:
            if entry.role not in {"", "spec", "evidence"}:
                raise StoreError(
                    f"pack entry {entry.path!r}: pack format 1 cannot carry role {entry.role!r}"
                )
        elif entry.role != "evidence" and entry.role not in (
            {"test", "spec", "effects"}
            if inventory.pack_format == 3 else {"test", "spec"}
        ):
            raise StoreError(
                f"pack entry {entry.path!r}: invalid role {entry.role!r} "
                f"for pack format {inventory.pack_format}"
            )
        previous = entry.path
    entries = [
        {
            "path": entry.path,
            "sha256": entry.sha256,
            "size": entry.size,
            **({"role": entry.role} if inventory.pack_format >= 2 or entry.role == "evidence" else {}),
        }
        for entry in inventory.entries
    ]
    return _canonical_json(
        {
            "pack_format": inventory.pack_format,
            "entries": entries,
            **({"effects": effects_objects(inventory.effects)} if inventory.effects is not None else {}),
            **({"evidence_policy": _evidence_policy_object(policy)} if policy is not None else {}),
        }
    )


def encode_formal_tables(tables: EmittedTables) -> bytes:
    return _canonical_json(tables)


def encode_formal_relation(relation: Relation) -> bytes:
    return _canonical_json(
        {
            "initial": relation.initial,
            "states": list(relation.states),
            "transitions": [list(row) for row in relation.transitions],
        }
    )


def encode_formal_certificate(certificate: FormalCertificate) -> bytes:
    return _canonical_json(
        {
            "checker_version": certificate.checker_version,
            "invariants": [
                [universe_name, invariant_id, held]
                for universe_name, invariant_id, held in sorted(
                    certificate.invariants
                )
            ],
            "tables_digest": certificate.tables_digest,
            "universes": [list(universe) for universe in sorted(certificate.universes)],
            "witnesses": [
                [witness_id, invariant_id, discriminated]
                for witness_id, invariant_id, discriminated in sorted(
                    certificate.witnesses
                )
            ],
        }
    )


def _criteria_object(criteria: LaunchCriteria | None) -> object:
    if criteria is None:
        return None
    return {
        "go_no_go_authority": criteria.go_no_go_authority,
        "launch_criteria": list(criteria.launch_criteria),
        "rollback_triggers": list(criteria.rollback_triggers),
        "verification_window": criteria.verification_window,
    }


def _closure_object(closure: ClosureRecord | None) -> object:
    if closure is None:
        return None
    return {
        "no_completion_claim": closure.no_completion_claim,
        "observations": list(closure.observations),
        "roster_snapshot": [list(row) for row in closure.roster_snapshot],
        "trigger": closure.trigger,
        "trigger_kind": closure.trigger_kind.value,
    }


def _count_objects(rows: tuple[tuple[str, int], ...]) -> list[object]:
    return [[status, count] for status, count in rows]


def encode_system_map(map: SystemMap, source_state_digest: str) -> bytes:
    """Encode a complete map and the exact state digest it projects."""
    if len(source_state_digest) != 64 or any(
        character not in "0123456789abcdef" for character in source_state_digest
    ):
        raise StoreError(
            "source_state_digest: expected 64 lowercase hexadecimal characters"
        )
    document = {
        "map_format": 5,
        "source_state_digest": source_state_digest,
        "map": {
            "event_head": map.event_head,
            "anchor_mode": map.anchor_mode,
            "tier": map.tier,
            **({"effects_required": True} if map.effects_required else {}),
            **(
                {"ci_policy": map.ci_policy}
                if map.ci_policy != CiPolicy.LEDGER.value
                else {}
            ),
            **(
                {
                    "ci_exceptions": [list(row) for row in map.ci_exceptions]
                }
                if map.ci_exceptions
                else {}
            ),
            "deviations": [
                {
                    "amendment_version": deviation.amendment_version,
                    "deviation_id": deviation.deviation_id,
                    "deviation_type": deviation.deviation_type,
                    "impact_set": list(deviation.impact_set),
                    "release_impact_set": list(deviation.release_impact_set),
                    "status": deviation.status,
                    "unit": {
                        "name": deviation.unit.name,
                        "version": deviation.unit.version,
                    },
                }
                for deviation in map.deviations
            ],
            "evidence_heads": [
                {
                    "anchored": head.anchored,
                    "anchor_run_id": head.anchor_run_id,
                    "head": head.head,
                    "head_sequence": head.head_sequence,
                    "unit_name": head.unit_name,
                    "unit_version": head.unit_version,
                    "pack_summaries": [
                        {
                            "green": summary.green,
                            "pack_digest": summary.pack_digest,
                            "red_seen": summary.red_seen,
                        }
                        for summary in head.pack_summaries
                    ],
                }
                for head in map.evidence_heads
            ],
            "formal_certificate_digest": map.formal_certificate_digest,
            "next_actions": [
                {
                    "command": action.command,
                    "reason": action.reason,
                    "subject_id": action.subject_id,
                    "subject_kind": action.subject_kind,
                }
                for action in map.next_actions
            ],
            "producer_edges": [list(edge) for edge in map.producer_edges],
            "releases": [
                {
                    "archetype": release.archetype,
                    "bundle_inventory_digest": release.bundle_inventory_digest,
                    "closure": _closure_object(release.closure),
                    "criteria": _criteria_object(release.criteria),
                    "includes": [
                        {"name": ref.name, "version": ref.version}
                        for ref in release.includes
                    ],
                    "release_id": release.release_id,
                    "state": release.state,
                }
                for release in map.releases
            ],
            "revision": map.revision,
            "status_facts": {
                "anchor_mode": map.status_facts.anchor_mode,
                "tier": map.status_facts.tier,
                **({"effects_required": True} if map.status_facts.effects_required else {}),
                **(
                    {"ci_policy": map.status_facts.ci_policy}
                    if map.status_facts.ci_policy != CiPolicy.LEDGER.value
                    else {}
                ),
                **(
                    {
                        "ci_exceptions": [
                            list(row) for row in map.status_facts.ci_exceptions
                        ]
                    }
                    if map.status_facts.ci_exceptions
                    else {}
                ),
                "anchored_current": map.status_facts.anchored_current,
                "anchor_run_claims": [
                    list(row) for row in map.status_facts.anchor_run_claims
                ],
                "deviation_counts": _count_objects(
                    map.status_facts.deviation_counts
                ),
                "evidence_chains": map.status_facts.evidence_chains,
                "formal_certificate_recorded": (
                    map.status_facts.formal_certificate_recorded
                ),
                "next_action_count": map.status_facts.next_action_count,
                "late_bound_pack_units": list(
                    map.status_facts.late_bound_pack_units
                ),
                "rebound_pack_units": list(
                    map.status_facts.rebound_pack_units
                ),
                "pack_rebounds": list(map.status_facts.pack_rebounds),
                "unbound_pack_units": list(
                    map.status_facts.unbound_pack_units
                ),
                "release_counts": _count_objects(map.status_facts.release_counts),
                "unit_counts": _count_objects(map.status_facts.unit_counts),
            },
            "units": [
                {
                    "acceptance_pack_version": unit.acceptance_pack_version,
                    "acceptance_pack_digest": unit.acceptance_pack_digest,
                    "acceptance_test_set_digest": unit.acceptance_test_set_digest,
                    "blocking_deviation_ids": list(unit.blocking_deviation_ids),
                    "depends_on": list(unit.depends_on),
                    "name": unit.name,
                    "pack_binding": unit.pack_binding,
                    "pack_history": list(unit.pack_history),
                    "rebound_history": [
                        _pack_rebound_object(rebound)
                        for rebound in unit.rebound_history
                    ],
                    "published_once": unit.published_once,
                    "status": unit.status,
                    "version": unit.version,
                }
                for unit in map.units
            ],
        },
    }
    return _canonical_json(document)


def _child(path: str, field: str) -> str:
    return field if path == "" else f"{path}.{field}"


def _object(value: object, path: str) -> dict[str, object]:
    if type(value) is not dict:
        raise DecodeError(f"{path or '$'}: expected object")
    raw = cast(dict[object, object], value)
    result: dict[str, object] = {}
    for key, item in raw.items():
        if type(key) is not str:
            raise DecodeError(f"{path or '$'}: expected string field name")
        result[key] = item
    return result


def _array(value: object, path: str) -> list[object]:
    if type(value) is not list:
        raise DecodeError(f"{path}: expected array")
    return cast(list[object], value)


def _string(value: object, path: str) -> str:
    if type(value) is not str:
        raise DecodeError(f"{path}: expected string")
    return value


def _integer(value: object, path: str) -> int:
    # Exact type equality is intentional: bool is an int subclass in Python.
    if type(value) is not int:
        raise DecodeError(f"{path}: expected integer")
    return value


def _boolean(value: object, path: str) -> bool:
    if type(value) is not bool:
        raise DecodeError(f"{path}: expected boolean")
    return value


def _fields(
    value: object,
    path: str,
    required: frozenset[str],
    optional: frozenset[str] = frozenset(),
) -> dict[str, object]:
    obj = _object(value, path)
    for field in obj:
        if field not in required and field not in optional:
            raise DecodeError(f"{_child(path, field)}: unknown field")
    for field in sorted(required):
        if field not in obj:
            raise DecodeError(f"{_child(path, field)}: missing required field")
    return obj


def _strings(value: object, path: str) -> tuple[str, ...]:
    return tuple(
        _string(item, f"{path}[{index}]")
        for index, item in enumerate(_array(value, path))
    )


def _enum_value[
    E
](value: object, path: str, enum_type: Callable[[str], E]) -> E:
    text = _string(value, path)
    try:
        return enum_type(text)
    except ValueError as error:
        raise DecodeError(f"{path}: unknown enum value {text!r}") from error


_UNIT_FIELDS = frozenset(
    {
        "name",
        "version",
        "status",
        "depends_on",
        "acceptance_pack_version",
        "acceptance_pack_digest",
        "acceptance_test_set_digest",
        "pack_history",
        "published_once",
        "previous_acceptance_pack_digest",
        "refreeze_green_required",
    }
)
_UNIT_OPTIONAL_FIELDS = frozenset({"pack_binding", "rebound_history"})
_UNIT_REF_FIELDS = frozenset({"name", "version"})
_DEVIATION_FIELDS = frozenset(
    {
        "deviation_id",
        "deviation_type",
        "unit",
        "status",
        "amendment_version",
        "impact_set",
        "release_impact_set",
    }
)
_CRITERIA_FIELDS = frozenset(
    {
        "launch_criteria",
        "verification_window",
        "rollback_triggers",
        "go_no_go_authority",
    }
)
_CLOSURE_FIELDS = frozenset(
    {
        "trigger",
        "trigger_kind",
        "roster_snapshot",
        "no_completion_claim",
        "observations",
    }
)
_RELEASE_FIELDS = frozenset(
    {
        "release_id",
        "archetype",
        "state",
        "includes",
        "criteria",
        "closure",
        "bundle_inventory_digest",
    }
)
_EVIDENCE_HEAD_FIELDS = frozenset(
    {
        "unit_name",
        "unit_version",
        "head",
        "head_sequence",
        "anchored",
        "anchor_run_id",
        "pack_summaries",
    }
)
_EVIDENCE_PACK_SUMMARY_FIELDS = frozenset(
    {"pack_digest", "red_seen", "green"}
)
_EVIDENCE_EVENT_FIELDS = frozenset(
    {
        "evidence_format",
        "unit",
        "sequence",
        "parent",
        "kind",
        "command_line",
        "outcome",
        "recorded_at",
        "pack_digest",
    }
)
_LEGACY_EVIDENCE_EVENT_FIELDS = frozenset(
    {"unit", "sequence", "parent", "kind", "command_line", "outcome", "recorded_at"}
)
_INVENTORY_ENTRY_FIELDS = frozenset({"path", "digest"})
_BUNDLE_INVENTORY_FIELDS = frozenset({"entries", "exclusions"})
_PACK_ENTRY_V1_FIELDS = frozenset({"path", "sha256", "size"})
_PACK_ENTRY_V2_FIELDS = frozenset({"path", "sha256", "size", "role"})
_PACK_INVENTORY_FIELDS = frozenset({"pack_format", "entries"})
_PACK_REBOUND_FIELDS = frozenset(
    {
        "old_inventory_digest",
        "new_inventory_digest",
        "old_test_set_digest",
        "new_test_set_digest",
        "reason",
        "evidence_head_sequence",
    }
)
_CI_EXCEPTION_FIELDS = frozenset({"name", "reason"})
_FORMAL_CERTIFICATE_FIELDS = frozenset(
    {
        "checker_version",
        "tables_digest",
        "universes",
        "invariants",
        "witnesses",
    }
)
_FORMAL_RELATION_FIELDS = frozenset({"initial", "states", "transitions"})
_SNAPSHOT_FIELDS = frozenset(
    {
        "revision",
        "event_head",
        "units",
        "deviations",
        "releases",
        "evidence_heads",
        "anchor_mode",
        "tier",
        "formal_certificate_digest",
        "state_format",
    }
)
_SNAPSHOT_OPTIONAL_FIELDS = frozenset({"ci_policy", "ci_exceptions", "effects_required"})
_SYSTEM_MAP_DOCUMENT_FIELDS = frozenset(
    {"map_format", "source_state_digest", "map"}
)
_SYSTEM_MAP_FIELDS = frozenset(
    {
        "revision",
        "event_head",
        "units",
        "producer_edges",
        "deviations",
        "releases",
        "evidence_heads",
        "anchor_mode",
        "tier",
        "formal_certificate_digest",
        "next_actions",
        "status_facts",
    }
)
_SYSTEM_MAP_OPTIONAL_FIELDS = frozenset({"ci_policy", "ci_exceptions", "effects_required"})
_SYSTEM_MAP_UNIT_FIELDS = frozenset(
    {
        "name",
        "version",
        "status",
        "depends_on",
        "acceptance_pack_version",
        "acceptance_pack_digest",
        "acceptance_test_set_digest",
        "pack_binding",
        "pack_history",
        "rebound_history",
        "published_once",
        "blocking_deviation_ids",
    }
)
_NEXT_ACTION_FIELDS = frozenset(
    {"subject_kind", "subject_id", "command", "reason"}
)
_STATUS_FACTS_FIELDS = frozenset(
    {
        "unit_counts",
        "deviation_counts",
        "release_counts",
        "evidence_chains",
        "anchored_current",
        "anchor_run_claims",
        "anchor_mode",
        "tier",
        "formal_certificate_recorded",
        "next_action_count",
        "late_bound_pack_units",
        "rebound_pack_units",
        "pack_rebounds",
        "unbound_pack_units",
    }
)
_STATUS_FACTS_OPTIONAL_FIELDS = frozenset({"ci_policy", "ci_exceptions", "effects_required"})


def _digest(value: object, path: str, *, allow_empty: bool = False) -> str:
    digest = _string(value, path)
    if allow_empty and digest == "":
        return digest
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise DecodeError(f"{path}: expected 64 lowercase hexadecimal characters")
    return digest


_EVENT_RECORD_FIELDS = frozenset(
    {
        "event",
        "payload",
        "recorded_at",
        "prev",
        "revision",
        "actor",
        "run_id",
        "pack_digest",
    }
)
_EVENT_TYPE_NAMES = (
    "PreLogHistoryRecorded",
    "UnitSpecified",
    "AcceptanceFrozen",
    "AcceptancePackBound",
    "AcceptancePackRebound",
    "UnitMarkedReady",
    "WorkStarted",
    "UnitMarkedDone",
    "UnitPublished",
    "UnitSuperseded",
    "UnitRespecified",
    "ReverificationStarted",
    "DeviationOpened",
    "UnitBlocked",
    "DeviationAmended",
    "UnitInvalidated",
    "DeviationRejected",
    "DeviationClosed",
    "ReleasePrepared",
    "UnitReleaseBound",
    "ReleaseCriteriaSet",
    "BundleBound",
    "EvidenceRecorded",
    "AnchorAdvanced",
    "AnchorModeSet",
    "TierSet",
    "CiPolicySet",
    "EffectsRequired",
    "OpenInCiMarked",
    "OpenInCiCleared",
    "FormalCertificateRecorded",
    "MergeRecorded",
    "DeploymentStarted",
    "VerificationStarted",
    "ReleaseSucceeded",
    "ReleaseRolledBack",
    "ReleaseFailedUnrecovered",
    "ReleaseRetired",
    "ReleaseInvalidated",
)
_EVENT_TYPES: dict[str, type[object]] = {
    name: cast(type[object], getattr(event_module, name))
    for name in _EVENT_TYPE_NAMES
}


def _embedded_event_error(path: str, error: StoreError) -> DecodeError:
    detail = str(error)
    if detail.startswith("$: "):
        return DecodeError(f"{path}: {detail[3:]}")
    location, separator, message = detail.partition(":")
    if separator and " " not in location:
        return DecodeError(f"{path}.{location}:{message}")
    return DecodeError(f"{path}: {detail}")


def _decode_embedded_snapshot(value: object, path: str) -> Snapshot:
    """Decode immutable snapshot bytes at their format, then upgrade in memory."""
    # Local import avoids codec <-> upgrader initialization recursion. This is
    # the single route for Snapshot-valued fields anywhere in the event union.
    from vouch_mk2.store.upgrade import upgrade_document

    raw = _object(value, path)
    try:
        upgraded, _steps = upgrade_document(
            raw,
            store_name=f"event record {path}",
        )
        return decode_snapshot(_canonical_json(upgraded))
    except StoreError as error:
        raise _embedded_event_error(path, error) from error


def _decode_event_value(value: object, annotation: object, path: str) -> object:
    if annotation is str:
        return _string(value, path)
    if annotation is int:
        return _integer(value, path)
    if annotation is bool:
        return _boolean(value, path)
    if annotation is Snapshot:
        return _decode_embedded_snapshot(value, path)
    origin = get_origin(annotation)
    arguments = get_args(annotation)
    if origin is tuple:
        values = _array(value, path)
        if len(arguments) == 2 and arguments[1] is Ellipsis:
            return tuple(
                _decode_event_value(item, arguments[0], f"{path}[{index}]")
                for index, item in enumerate(values)
            )
        if len(values) != len(arguments):
            raise DecodeError(f"{path}: expected {len(arguments)} items")
        return tuple(
            _decode_event_value(item, item_type, f"{path}[{index}]")
            for index, (item, item_type) in enumerate(zip(values, arguments))
        )
    if origin is types.UnionType:
        if value is None and type(None) in arguments:
            return None
        candidates = tuple(item for item in arguments if item is not type(None))
        failures: list[str] = []
        for candidate in candidates:
            try:
                return _decode_event_value(value, candidate, path)
            except DecodeError as error:
                failures.append(str(error))
        raise DecodeError(f"{path}: no union member matched ({'; '.join(failures)})")
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        return _enum_value(value, path, annotation)
    if isinstance(annotation, type) and is_dataclass(annotation):
        annotations = get_type_hints(annotation)
        names = frozenset(field.name for field in fields(annotation))
        if annotation is EvidenceEvent:
            raw = _object(value, path)
            format_path = _child(path, "evidence_format")
            evidence_format = _integer(raw.get("evidence_format"), format_path)
            if not 1 <= evidence_format <= CURRENT_EVIDENCE_FORMAT:
                raise DecodeError(f"{format_path}: unsupported version {evidence_format}")
            absent = _REPORT_FIELDS - _format_report_fields(evidence_format)
            obj = _fields(raw, path, names - absent)
            _decode_report_fields(obj, evidence_format, path)
            obj = {**obj, **dict.fromkeys(absent, "")}
        elif annotation is event_module.AnchorAdvanced:
            # Only the pre-unit shape may omit the version. An explicit empty
            # version is neither a legacy record nor an exact reference.
            obj = _fields(
                value, path, names - {"unit_version"}, frozenset({"unit_version"})
            )
            if "unit_version" not in obj:
                obj = {**obj, "unit_version": ""}
            elif _string(obj["unit_version"], _child(path, "unit_version")) == "":
                raise DecodeError(f"{_child(path, 'unit_version')}: must be non-empty")
        elif annotation is event_module.UnitRespecified:
            # Pre-D-36 records did not retain the inventory across respecify.
            obj = _fields(
                value, path, names - {"previous_pack_digest"},
                frozenset({"previous_pack_digest"}),
            )
            obj = {"previous_pack_digest": "", **obj}
            _digest(
                obj["previous_pack_digest"],
                _child(path, "previous_pack_digest"), allow_empty=True,
            )
        else:
            obj = _fields(value, path, names)
        return annotation(
            **{
                field.name: _decode_event_value(
                    obj[field.name],
                    annotations[field.name],
                    _child(path, field.name),
                )
                for field in fields(annotation)
            }
        )
    raise DecodeError(f"{path}: unsupported event payload type {annotation!r}")


def _event_pack_digest(event: Event) -> str:
    match event:
        case event_module.AcceptanceFrozen(pack_digest=digest):
            return digest
        case event_module.AcceptancePackBound(pack_digest=digest):
            return digest
        case event_module.AcceptancePackRebound(new_pack_digest=digest):
            return digest
        case event_module.EvidenceRecorded(event=evidence):
            return evidence.pack_digest
        case _:
            return ""


def decode_event_record(data: bytes) -> EventRecord:
    """Strictly decode one immutable canonical event-log record.

    Canonicality is checked against the original JSON value, because decoded
    embedded payloads may have been upgraded in memory and must not make their
    historical content-addressed bytes appear non-canonical.
    """
    raw = _object(_decode_json(data, "event record"), "")
    event_format = 1
    if "event_format" in raw:
        event_format = _integer(raw["event_format"], "event_format")
        if event_format != 2:
            raise DecodeError(f"event_format: unsupported explicit version {event_format}")
        obj = _fields(
            raw, "", _EVENT_RECORD_FIELDS | {"event_format"},
            frozenset({"origin", "origin_format", "satisfied", "generated"}),
        )
    else:
        obj = _fields(raw, "", _EVENT_RECORD_FIELDS)
    event_name = _string(obj["event"], "event")
    event_type = _EVENT_TYPES.get(event_name)
    if event_type is None:
        raise DecodeError(f"event: unknown event type {event_name!r}")
    decoded = _decode_event_value(obj["payload"], event_type, "payload")
    event = cast(Event, decoded)
    if isinstance(event, event_module.MergeRecorded):
        _digest(event.ours_head, "payload.ours_head")
        _digest(event.theirs_head, "payload.theirs_head")
    origin = ""
    origin_format = None
    satisfied: tuple[str, ...] = ()
    generated = False
    if event_format == 2:
        if ("origin" in obj) != ("origin_format" in obj):
            raise DecodeError("origin and origin_format must appear together")
        if "origin" in obj:
            origin = _digest(obj["origin"], "origin")
            origin_format = _integer(obj["origin_format"], "origin_format")
            if origin_format not in {1, 2}:
                raise DecodeError("origin_format: expected 1 or 2")
        if "generated" in obj:
            generated = _boolean(obj["generated"], "generated")
            if not generated:
                raise DecodeError("generated: expected true when present")
            if origin_format == 1:
                raise DecodeError("generated: a copy must have origin_format 2")
        closes_merge = isinstance(event, event_module.MergeRecorded) and not origin
        if ("satisfied" in obj) != closes_merge:
            raise DecodeError("satisfied must appear only on the final record of a merge")
        if closes_merge:
            satisfied = tuple(
                _digest(value, f"satisfied[{index}]")
                for index, value in enumerate(_array(obj["satisfied"], "satisfied"))
            )
    revision = _integer(obj["revision"], "revision")
    if revision < 0:
        raise DecodeError("revision: must be non-negative")
    actor = _string(obj["actor"], "actor")
    recorded_at = _string(obj["recorded_at"], "recorded_at")
    if not recorded_at:
        raise DecodeError("recorded_at: must be non-empty")
    record = EventRecord(
        folded_event=event,
        recorded_at=recorded_at,
        prev=_parent(obj["prev"], "prev"),
        revision=revision,
        actor=actor,
        run_id=_string(obj["run_id"], "run_id"),
        pack_digest=_digest(obj["pack_digest"], "pack_digest", allow_empty=True),
        event_format=event_format,
        origin=origin,
        origin_format=origin_format,
        satisfied=satisfied,
        generated=generated,
    )
    expected_pack_digest = _event_pack_digest(event)
    if record.pack_digest != expected_pack_digest:
        raise DecodeError(
            "pack_digest: does not match the folded event's pack digest"
        )
    if _canonical_json(obj) != data:
        raise DecodeError("$: non-canonical event record encoding")
    return record


def _parent(value: object, path: str) -> str:
    parent = _string(value, path)
    if parent == "GENESIS":
        return parent
    return _digest(parent, path)


def _pack_role(value: object, path: str, *, effects_allowed: bool = False) -> str:
    role = _string(value, path)
    allowed = {"test", "spec", "effects"} if effects_allowed else {"test", "spec"}
    if role not in allowed:
        expected = (
            f"expected one of {sorted(allowed)!r}"
            if effects_allowed else "expected 'test' or 'spec'"
        )
        raise DecodeError(f"{path}: {expected}")
    return role


def _decode_unit(value: object, path: str) -> Unit:
    obj = _fields(value, path, _UNIT_FIELDS, _UNIT_OPTIONAL_FIELDS)
    digest = _digest(
        obj["acceptance_pack_digest"],
        _child(path, "acceptance_pack_digest"),
        allow_empty=True,
    )
    binding = (
        "at-freeze" if digest else ""
    ) if "pack_binding" not in obj else _decode_pack_binding(
        obj["pack_binding"], digest, _child(path, "pack_binding")
    )
    test_set_digest = _digest(
        obj["acceptance_test_set_digest"],
        _child(path, "acceptance_test_set_digest"),
        allow_empty=True,
    )
    if bool(test_set_digest) != bool(digest):
        raise DecodeError(
            f"{_child(path, 'acceptance_test_set_digest')}: must be empty iff "
            "acceptance pack digest is empty"
        )
    return Unit(
        name=_string(obj["name"], _child(path, "name")),
        version=_string(obj["version"], _child(path, "version")),
        status=_enum_value(obj["status"], _child(path, "status"), UnitStatus),
        depends_on=_strings(obj["depends_on"], _child(path, "depends_on")),
        acceptance_pack_version=_string(
            obj["acceptance_pack_version"],
            _child(path, "acceptance_pack_version"),
        ),
        acceptance_pack_digest=digest,
        acceptance_test_set_digest=test_set_digest,
        previous_acceptance_pack_digest=_digest(
            obj["previous_acceptance_pack_digest"],
            _child(path, "previous_acceptance_pack_digest"), allow_empty=True,
        ),
        refreeze_green_required=_boolean(
            obj["refreeze_green_required"], _child(path, "refreeze_green_required"),
        ),
        published_once=_boolean(
            obj["published_once"], _child(path, "published_once")
        ),
        pack_history=_strings(
            obj["pack_history"], _child(path, "pack_history")
        ),
        pack_binding=binding,
        rebound_history=(
            ()
            if "rebound_history" not in obj
            else tuple(
                _decode_pack_rebound(raw, f"{path}.rebound_history[{index}]")
                for index, raw in enumerate(
                    _array(obj["rebound_history"], f"{path}.rebound_history")
                )
            )
        ),
    )


def _decode_pack_rebound(value: object, path: str) -> PackRebound:
    obj = _fields(value, path, _PACK_REBOUND_FIELDS)
    sequence = _integer(
        obj["evidence_head_sequence"], f"{path}.evidence_head_sequence"
    )
    if sequence < 0:
        raise DecodeError(f"{path}.evidence_head_sequence: must be non-negative")
    reason = _string(obj["reason"], f"{path}.reason")
    if not reason.strip():
        raise DecodeError(f"{path}.reason: must be non-empty")
    return PackRebound(
        old_inventory_digest=_digest(
            obj["old_inventory_digest"], f"{path}.old_inventory_digest"
        ),
        new_inventory_digest=_digest(
            obj["new_inventory_digest"], f"{path}.new_inventory_digest"
        ),
        old_test_set_digest=_digest(
            obj["old_test_set_digest"], f"{path}.old_test_set_digest"
        ),
        new_test_set_digest=_digest(
            obj["new_test_set_digest"], f"{path}.new_test_set_digest"
        ),
        reason=reason,
        evidence_head_sequence=sequence,
    )


def _decode_pack_binding(value: object, digest: str, path: str) -> str:
    binding = _string(value, path)
    if binding not in {"", "at-freeze", "late", "rebound"}:
        raise DecodeError(
            f"{path}: expected '', 'at-freeze', 'late', or 'rebound'"
        )
    if bool(binding) != bool(digest):
        raise DecodeError(f"{path}: must be empty iff acceptance pack digest is empty")
    return binding


def _decode_unit_ref(value: object, path: str) -> UnitRef:
    obj = _fields(value, path, _UNIT_REF_FIELDS)
    return UnitRef(
        name=_string(obj["name"], _child(path, "name")),
        version=_string(obj["version"], _child(path, "version")),
    )


def _decode_deviation(value: object, path: str) -> Deviation:
    obj = _fields(value, path, _DEVIATION_FIELDS)
    return Deviation(
        deviation_id=_string(
            obj["deviation_id"], _child(path, "deviation_id")
        ),
        deviation_type=_enum_value(
            obj["deviation_type"],
            _child(path, "deviation_type"),
            DeviationType,
        ),
        unit=_decode_unit_ref(obj["unit"], _child(path, "unit")),
        status=_enum_value(
            obj["status"], _child(path, "status"), DeviationStatus
        ),
        amendment_version=_string(
            obj["amendment_version"],
            _child(path, "amendment_version"),
        ),
        impact_set=_strings(obj["impact_set"], _child(path, "impact_set")),
        release_impact_set=_strings(
            obj["release_impact_set"], _child(path, "release_impact_set")
        ),
    )


def _decode_criteria(value: object, path: str) -> LaunchCriteria | None:
    if value is None:
        return None
    obj = _fields(value, path, _CRITERIA_FIELDS)
    return LaunchCriteria(
        launch_criteria=_strings(
            obj["launch_criteria"], _child(path, "launch_criteria")
        ),
        verification_window=_string(
            obj["verification_window"], _child(path, "verification_window")
        ),
        rollback_triggers=_strings(
            obj["rollback_triggers"], _child(path, "rollback_triggers")
        ),
        go_no_go_authority=_string(
            obj["go_no_go_authority"], _child(path, "go_no_go_authority")
        ),
    )


# Roster snapshots record each member's status at closure time; "missing" is
# the honest marker for a member that was dangling when the record was taken.
_ROSTER_SNAPSHOT_STATUSES = frozenset(
    status.value for status in UnitStatus
) | {"missing"}


def _decode_roster_snapshot(
    value: object, path: str
) -> tuple[tuple[str, str, str], ...]:
    entries: list[tuple[str, str, str]] = []
    for index, raw_entry in enumerate(_array(value, path)):
        entry_path = f"{path}[{index}]"
        triple = _array(raw_entry, entry_path)
        if len(triple) != 3:
            raise DecodeError(f"{entry_path}: expected three-item array")
        status = _string(triple[2], f"{entry_path}[2]")
        if status not in _ROSTER_SNAPSHOT_STATUSES:
            raise DecodeError(
                f"{entry_path}[2]: unknown roster status {status!r}"
            )
        entries.append(
            (
                _string(triple[0], f"{entry_path}[0]"),
                _string(triple[1], f"{entry_path}[1]"),
                status,
            )
        )
    return tuple(entries)


def _decode_closure(value: object, path: str) -> ClosureRecord | None:
    if value is None:
        return None
    obj = _fields(value, path, _CLOSURE_FIELDS)
    return ClosureRecord(
        trigger=_string(obj["trigger"], _child(path, "trigger")),
        trigger_kind=_enum_value(
            obj["trigger_kind"],
            _child(path, "trigger_kind"),
            ClosureTriggerKind,
        ),
        roster_snapshot=_decode_roster_snapshot(
            obj["roster_snapshot"], _child(path, "roster_snapshot")
        ),
        no_completion_claim=_boolean(
            obj["no_completion_claim"], _child(path, "no_completion_claim")
        ),
        observations=_strings(
            obj["observations"], _child(path, "observations")
        ),
    )


def _decode_release(value: object, path: str) -> Release:
    obj = _fields(value, path, _RELEASE_FIELDS)
    includes_path = _child(path, "includes")
    includes = tuple(
        _decode_unit_ref(item, f"{includes_path}[{index}]")
        for index, item in enumerate(_array(obj["includes"], includes_path))
    )
    seen_members: set[tuple[str, str]] = set()
    for index, ref in enumerate(includes):
        key = (ref.name, ref.version)
        if key in seen_members:
            raise DecodeError(
                f"{includes_path}[{index}].name: duplicate roster binding "
                f"{ref.label()!r}"
            )
        seen_members.add(key)
    return Release(
        release_id=_string(obj["release_id"], _child(path, "release_id")),
        archetype=_enum_value(
            obj["archetype"], _child(path, "archetype"), ReleaseArchetype
        ),
        state=_enum_value(obj["state"], _child(path, "state"), ReleaseState),
        includes=includes,
        criteria=_decode_criteria(obj["criteria"], _child(path, "criteria")),
        closure=_decode_closure(obj["closure"], _child(path, "closure")),
        bundle_inventory_digest=_digest(
            obj["bundle_inventory_digest"],
            _child(path, "bundle_inventory_digest"),
            allow_empty=True,
        ),
    )


def _decode_evidence_head(value: object, path: str) -> EvidenceHead:
    obj = _fields(value, path, _EVIDENCE_HEAD_FIELDS)
    sequence = _integer(obj["head_sequence"], _child(path, "head_sequence"))
    if sequence < 1:
        raise DecodeError(f"{_child(path, 'head_sequence')}: must be at least 1")
    unit_name = _string(obj["unit_name"], _child(path, "unit_name"))
    if not unit_name:
        raise DecodeError(f"{_child(path, 'unit_name')}: must be non-empty")
    summaries_path = _child(path, "pack_summaries")
    summaries = tuple(
        _decode_evidence_pack_summary(item, f"{summaries_path}[{index}]")
        for index, item in enumerate(_array(obj["pack_summaries"], summaries_path))
    )
    digests = tuple(summary.pack_digest for summary in summaries)
    if digests != tuple(sorted(digests)):
        raise DecodeError(f"{summaries_path}: must be sorted by pack_digest")
    if len(digests) != len(set(digests)):
        raise DecodeError(f"{summaries_path}: duplicate pack_digest")
    return EvidenceHead(
        unit_name=unit_name,
        head=_digest(obj["head"], _child(path, "head")),
        head_sequence=sequence,
        anchored=_parent(obj["anchored"], _child(path, "anchored")),
        unit_version=_string(obj["unit_version"], _child(path, "unit_version")),
        pack_summaries=summaries,
        anchor_run_id=_string(
            obj["anchor_run_id"], _child(path, "anchor_run_id")
        ),
    )


def _decode_evidence_pack_summary(
    value: object, path: str
) -> EvidencePackSummary:
    obj = _fields(value, path, _EVIDENCE_PACK_SUMMARY_FIELDS)
    red_seen = _boolean(obj["red_seen"], _child(path, "red_seen"))
    green = _boolean(obj["green"], _child(path, "green"))
    return EvidencePackSummary(
        pack_digest=_digest(
            obj["pack_digest"], _child(path, "pack_digest"), allow_empty=True
        ),
        red_seen=red_seen,
        green=green,
    )


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    # json.loads is last-wins on duplicate keys by default — a crafted document
    # could show one value to a human reader and another to the decoder.
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise DecodeError(f"$: duplicate object key {key!r}")
        result[key] = value
    return result


def _decode_json(data: bytes, artifact: str) -> object:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise DecodeError(f"$: {artifact} must be UTF-8: {error}") from error
    try:
        return cast(
            object, json.loads(text, object_pairs_hook=_reject_duplicate_keys)
        )
    except json.JSONDecodeError as error:
        raise DecodeError(f"$: invalid JSON: {error}") from error


def decode_raw_document(data: bytes) -> dict[str, object]:
    """Decode only the raw JSON object needed by the explicit upgrade path."""
    return _object(_decode_json(data, "state"), "")


def decode_evidence_event(data: bytes) -> EvidenceEvent:
    raw = _object(_decode_json(data, "evidence event"), "")
    legacy = "evidence_format" not in raw
    evidence_format = 1
    required = _LEGACY_EVIDENCE_EVENT_FIELDS
    if not legacy:
        evidence_format = _integer(raw["evidence_format"], "evidence_format")
        if not 2 <= evidence_format <= CURRENT_EVIDENCE_FORMAT:
            raise DecodeError(
                f"evidence_format: expected 2 to {CURRENT_EVIDENCE_FORMAT}; "
                f"format {evidence_format} is not supported"
            )
        required = _EVIDENCE_EVENT_FIELDS | _format_report_fields(evidence_format)
    obj = _fields(raw, "", required)
    sequence = _integer(obj["sequence"], "sequence")
    if sequence < 1:
        raise DecodeError("sequence: must be at least 1")
    command_line = _string(obj["command_line"], "command_line")
    if not valid_command_line(command_line):
        raise DecodeError(
            "command_line: expected 1..4096 printable characters"
        )
    reports = _decode_report_fields(obj, evidence_format, "")
    event = EvidenceEvent(
        unit=_decode_unit_ref(obj["unit"], "unit"),
        sequence=sequence,
        parent=_parent(obj["parent"], "parent"),
        kind=_enum_value(obj["kind"], "kind", EvidenceKind),
        command_line=command_line,
        outcome=_enum_value(obj["outcome"], "outcome", EvidenceOutcome),
        recorded_at=_string(obj["recorded_at"], "recorded_at"),
        pack_digest=(
            ""
            if legacy
            else _digest(obj["pack_digest"], "pack_digest", allow_empty=True)
        ),
        evidence_format=evidence_format,
        test_report=reports.get("test_report", ""),
        reads_report=reports.get("reads_report", ""),
    )
    if not valid_unit_identifier(event.unit.name) or not valid_unit_identifier(
        event.unit.version
    ):
        raise DecodeError(
            f"unit: evidence ref {event.unit.label()!r} contains an invalid identifier"
        )
    # Content-addressed artifacts must have exactly ONE byte representation per
    # logical value, or digest identity is not event identity.
    canonical = encode_evidence_event(event)
    if canonical != data:
        raise DecodeError("$: non-canonical evidence event encoding")
    return event


def decode_test_report(data: bytes) -> TestReport:
    try:
        obj = _object(_decode_json(data, "test report"), "")
    except (RecursionError, ValueError) as error:
        raise DecodeError("$: invalid test report JSON") from error
    if not 1 <= len(obj) <= MAX_TEST_REPORT_CASES:
        raise DecodeError(f"$: expected 1..{MAX_TEST_REPORT_CASES} test cases")
    report: TestReport = {}
    for test_id, value in obj.items():
        if not valid_test_id(test_id):
            raise DecodeError("$: expected a printable classname::name ID of 1..4096 characters")
        report[test_id] = _enum_value(value, test_id, TestOutcome)
    try:
        canonical = encode_test_report(report, max_bytes=len(data))
    except StoreError as error:
        raise DecodeError("$: non-canonical test report encoding") from error
    if canonical != data:
        raise DecodeError("$: non-canonical test report encoding")
    return report


def _count(value: object, path: str) -> int:
    count = _integer(value, path)
    if count < 0:
        raise DecodeError(f"{path}: must not be negative")
    return count


def decode_reads_report(data: bytes) -> ReadsReport:
    try:
        raw = _decode_json(data, "reads report")
    except (RecursionError, ValueError) as error:
        raise DecodeError("$: invalid reads report JSON") from error
    obj = _fields(raw, "", frozenset({"files", "unlisted"}))
    files: dict[str, str] = {}
    for name, digest in _object(obj["files"], "files").items():
        try:
            RelPath.parse(name)
        except StoreError as error:
            raise DecodeError(f"files: {error}") from error
        files[name] = _digest(digest, f"files[{name!r}]")
    counts = _fields(obj["unlisted"], "unlisted", UnlistedReads.__required_keys__)
    report: ReadsReport = {
        "files": files,
        "unlisted": {
            "ignored": _count(counts["ignored"], "unlisted.ignored"),
            "outside": _count(counts["outside"], "unlisted.outside"),
            "store": _count(counts["store"], "unlisted.store"),
            "unreadable": _count(counts["unreadable"], "unlisted.unreadable"),
            "untracked": _count(counts["untracked"], "unlisted.untracked"),
        },
    }
    # Canonical JSON sorts the paths, so this also refuses any other order.
    if _canonical_json(report) != data:
        raise DecodeError("$: non-canonical reads report encoding")
    return report


def decode_bundle_inventory(data: bytes) -> BundleInventory:
    obj = _fields(
        _decode_json(data, "bundle inventory"), "", _BUNDLE_INVENTORY_FIELDS
    )
    entries: list[InventoryEntry] = []
    seen_paths: set[str] = set()
    previous = ""
    for index, raw in enumerate(_array(obj["entries"], "entries")):
        path = f"entries[{index}]"
        fields = _fields(raw, path, _INVENTORY_ENTRY_FIELDS)
        text = _string(fields["path"], f"{path}.path")
        try:
            RelPath.parse(text)
        except StoreError as error:
            raise DecodeError(f"{path}.path: {error}") from error
        if text in seen_paths:
            raise DecodeError(f"{path}.path: duplicate path {text!r}")
        if index > 0 and text < previous:
            raise DecodeError(f"{path}.path: entries must be sorted by path")
        seen_paths.add(text)
        previous = text
        entries.append(
            InventoryEntry(
                path=text,
                digest=_digest(fields["digest"], f"{path}.digest"),
            )
        )
    inventory = BundleInventory(
        entries=tuple(entries), exclusions=_strings(obj["exclusions"], "exclusions")
    )
    if encode_bundle_inventory(inventory) != data:
        raise DecodeError("$: non-canonical bundle inventory encoding")
    return inventory


def decode_pack_inventory(data: bytes) -> PackInventory:
    obj = _fields(
        _decode_json(data, "acceptance pack inventory"),
        "",
        _PACK_INVENTORY_FIELDS,
        frozenset({"effects", "evidence_policy"}),
    )
    pack_format = _integer(obj["pack_format"], "pack_format")
    if pack_format not in {1, 2, 3}:
        raise DecodeError(f"pack_format: expected 1, 2 or 3, got {pack_format}")
    if ("effects" in obj) != (pack_format == 3):
        raise DecodeError("effects: required only in pack format 3")
    policy = (
        _decode_evidence_policy(obj["evidence_policy"], "evidence_policy")
        if "evidence_policy" in obj else None
    )
    raw_entries = _array(obj["entries"], "entries")
    if not raw_entries:
        raise DecodeError("entries: acceptance pack inventory must not be empty")
    entries: list[PackEntry] = []
    seen_paths: set[str] = set()
    previous = ""
    for index, raw in enumerate(raw_entries):
        path = f"entries[{index}]"
        fields = _fields(
            raw,
            path,
            _PACK_ENTRY_V1_FIELDS if pack_format == 1 else _PACK_ENTRY_V2_FIELDS,
            frozenset({"role"}) if pack_format == 1 and policy is not None else frozenset(),
        )
        text = _string(fields["path"], f"{path}.path")
        try:
            RelPath.parse(text)
        except StoreError as error:
            raise DecodeError(f"{path}.path: {error}") from error
        if text in seen_paths:
            raise DecodeError(f"{path}.path: duplicate path {text!r}")
        if previous and text < previous:
            raise DecodeError(f"{path}.path: entries must be sorted by path")
        size = _integer(fields["size"], f"{path}.size")
        if size < 0:
            raise DecodeError(f"{path}.size: must be non-negative")
        # A policy entry keeps its role even in the whole-pack format.
        if policy is not None and fields.get("role") == "evidence":
            role = "evidence"
        elif pack_format == 1:
            role = ""
        else:
            role = _pack_role(fields["role"], f"{path}.role", effects_allowed=pack_format == 3)
        entries.append(
            PackEntry(
                path=text,
                sha256=_digest(fields["sha256"], f"{path}.sha256"),
                size=size,
                role=role,
            )
        )
        seen_paths.add(text)
        previous = text
    inventory = PackInventory(
        entries=tuple(entries), pack_format=pack_format,
        effects=_decode_effects(obj["effects"]) if pack_format == 3 else None,
        evidence_policy=policy,
    )
    if pack_format == 2 and not any(entry.role == "test" for entry in entries):
        raise DecodeError(
            "entries: acceptance pack format 2 must contain at least one role 'test' entry"
        )
    try:
        canonical = encode_pack_inventory(inventory)
    except StoreError as error:
        raise DecodeError(str(error)) from error
    if canonical != data:
        raise DecodeError("$: non-canonical acceptance pack inventory encoding")
    return inventory


def decode_formal_relation(data: bytes) -> Relation:
    obj = _fields(
        _decode_json(data, "formal relation"),
        "",
        _FORMAL_RELATION_FIELDS,
    )
    states = _strings(obj["states"], "states")
    transitions: list[tuple[str, str, str]] = []
    for index, raw in enumerate(_array(obj["transitions"], "transitions")):
        path = f"transitions[{index}]"
        row = _array(raw, path)
        if len(row) != 3:
            raise DecodeError(f"{path}: expected three-item array")
        transitions.append(
            (
                _string(row[0], f"{path}[0]"),
                _string(row[1], f"{path}[1]"),
                _string(row[2], f"{path}[2]"),
            )
        )
    relation = Relation(
        states=states,
        transitions=tuple(transitions),
        initial=_string(obj["initial"], "initial"),
        representatives=(),
    )
    if encode_formal_relation(relation) != data:
        raise DecodeError("$: non-canonical formal relation encoding")
    return relation


def decode_formal_certificate(data: bytes) -> FormalCertificate:
    obj = _fields(
        _decode_json(data, "formal certificate"),
        "",
        _FORMAL_CERTIFICATE_FIELDS,
    )
    universes: list[tuple[str, str, int, int]] = []
    for index, raw in enumerate(_array(obj["universes"], "universes")):
        path = f"universes[{index}]"
        row = _array(raw, path)
        if len(row) != 4:
            raise DecodeError(f"{path}: expected four-item array")
        state_count = _integer(row[2], f"{path}[2]")
        transition_count = _integer(row[3], f"{path}[3]")
        if state_count < 0:
            raise DecodeError(f"{path}[2]: must be non-negative")
        if transition_count < 0:
            raise DecodeError(f"{path}[3]: must be non-negative")
        universes.append(
            (
                _string(row[0], f"{path}[0]"),
                _digest(row[1], f"{path}[1]"),
                state_count,
                transition_count,
            )
        )
    invariants: list[tuple[str, str, bool]] = []
    for index, raw in enumerate(_array(obj["invariants"], "invariants")):
        path = f"invariants[{index}]"
        triple = _array(raw, path)
        if len(triple) != 3:
            raise DecodeError(f"{path}: expected three-item array")
        invariants.append(
            (
                _string(triple[0], f"{path}[0]"),
                _string(triple[1], f"{path}[1]"),
                _boolean(triple[2], f"{path}[2]"),
            )
        )
    witnesses: list[tuple[str, str, bool]] = []
    for index, raw in enumerate(_array(obj["witnesses"], "witnesses")):
        path = f"witnesses[{index}]"
        triple = _array(raw, path)
        if len(triple) != 3:
            raise DecodeError(f"{path}: expected three-item array")
        witnesses.append(
            (
                _string(triple[0], f"{path}[0]"),
                _string(triple[1], f"{path}[1]"),
                _boolean(triple[2], f"{path}[2]"),
            )
        )
    certificate = FormalCertificate(
        checker_version=_string(obj["checker_version"], "checker_version"),
        tables_digest=_digest(obj["tables_digest"], "tables_digest"),
        universes=tuple(universes),
        invariants=tuple(invariants),
        witnesses=tuple(witnesses),
    )
    if encode_formal_certificate(certificate) != data:
        raise DecodeError("$: non-canonical formal certificate encoding")
    return certificate


def decode_snapshot(data: bytes) -> Snapshot:
    """Strictly decode bytes into Snapshot; no raw JSON escapes this function."""
    # Decode UTF-8 explicitly first: json.loads on bytes BOM-sniffs and would
    # accept UTF-16/32 documents, giving one snapshot many byte encodings at
    # the single ingress (a UTF-8 BOM is also refused, by the JSON parser).
    raw = _object(_decode_json(data, "state"), "")
    if "state_format" not in raw:
        raise DecodeError(
            "state_format: missing required field (format 0); "
            "run `vouch-mk2 upgrade`"
        )
    state_format = _integer(raw["state_format"], "state_format")
    if state_format < CURRENT_STATE_FORMAT:
        raise DecodeError(
            f"state_format: format {state_format} is older than supported "
            f"format {CURRENT_STATE_FORMAT}; run `vouch-mk2 upgrade`"
        )
    if state_format > CURRENT_STATE_FORMAT:
        raise DecodeError(
            f"state_format: format {state_format} was written by a newer vouch"
        )
    obj = _fields(raw, "", _SNAPSHOT_FIELDS, _SNAPSHOT_OPTIONAL_FIELDS)
    revision = _integer(obj["revision"], "revision")
    if revision < 0:
        raise DecodeError("revision: must be non-negative")

    units = tuple(
        _decode_unit(item, f"units[{index}]")
        for index, item in enumerate(_array(obj["units"], "units"))
    )
    seen_refs: set[tuple[str, str]] = set()
    active_names: set[str] = set()
    for index, unit in enumerate(units):
        key = (unit.name, unit.version)
        if key in seen_refs:
            raise DecodeError(
                f"units[{index}].name: duplicate unit binding "
                f"{unit.ref().label()!r}"
            )
        seen_refs.add(key)
        if unit.status is not UnitStatus.SUPERSEDED:
            if unit.name in active_names:
                raise DecodeError(
                    f"units[{index}].name: duplicate active unit name {unit.name!r}"
                )
            active_names.add(unit.name)

    deviations = tuple(
        _decode_deviation(item, f"deviations[{index}]")
        for index, item in enumerate(
            _array(obj["deviations"], "deviations")
        )
    )
    seen_deviations: set[str] = set()
    for index, deviation in enumerate(deviations):
        if deviation.deviation_id in seen_deviations:
            raise DecodeError(
                f"deviations[{index}].deviation_id: duplicate deviation id "
                f"{deviation.deviation_id!r}"
            )
        seen_deviations.add(deviation.deviation_id)

    releases = tuple(
        _decode_release(item, f"releases[{index}]")
        for index, item in enumerate(_array(obj["releases"], "releases"))
    )
    seen_releases: set[str] = set()
    for index, release in enumerate(releases):
        if release.release_id in seen_releases:
            raise DecodeError(
                f"releases[{index}].release_id: duplicate release id "
                f"{release.release_id!r}"
            )
        seen_releases.add(release.release_id)

    evidence_heads = tuple(
        _decode_evidence_head(item, f"evidence_heads[{index}]")
        for index, item in enumerate(
            _array(obj["evidence_heads"], "evidence_heads")
        )
    )
    seen_heads: set[tuple[str, str]] = set()
    for index, head in enumerate(evidence_heads):
        key = (head.unit_name, head.unit_version)
        if key in seen_heads:
            raise DecodeError(
                f"evidence_heads[{index}].unit_name: duplicate unit ref "
                f"{head.ref().label()!r}"
            )
        seen_heads.add(key)

    snapshot = Snapshot(
        revision=revision,
        event_head=_digest(obj["event_head"], "event_head", allow_empty=True),
        units=units,
        deviations=deviations,
        releases=releases,
        evidence_heads=evidence_heads,
        anchor_mode=_enum_value(obj["anchor_mode"], "anchor_mode", AnchorMode),
        tier=_enum_value(obj["tier"], "tier", Tier),
        formal_certificate_digest=_digest(
            obj["formal_certificate_digest"],
            "formal_certificate_digest",
            allow_empty=True,
        ),
        effects_required=_boolean(obj.get("effects_required", False), "effects_required"),
        ci_policy=(
            CiPolicy.LEDGER
            if "ci_policy" not in obj
            else _enum_value(obj["ci_policy"], "ci_policy", CiPolicy)
        ),
        ci_exceptions=tuple(
            CiException(
                unit_name=_string(
                    row["name"], f"ci_exceptions[{index}].name"
                ),
                reason=_string(
                    row["reason"], f"ci_exceptions[{index}].reason"
                ),
            )
            for index, raw_exception in enumerate(
                _array(obj.get("ci_exceptions", []), "ci_exceptions")
            )
            for row in (
                _fields(
                    raw_exception,
                    f"ci_exceptions[{index}]",
                    _CI_EXCEPTION_FIELDS,
                ),
            )
        ),
    )
    violations = validate_snapshot(snapshot)
    if violations:
        raise DecodeError(
            "snapshot invariant violation(s): "
            + "; ".join(
                f"{violation.code}: {violation.detail}"
                for violation in violations
            )
        )
    return snapshot


def _decode_count_rows(
    value: object,
    path: str,
    enum_type: Callable[
        [str], UnitStatus | DeviationStatus | ReleaseState
    ],
) -> tuple[tuple[str, int], ...]:
    rows: list[tuple[str, int]] = []
    seen: set[str] = set()
    for index, raw in enumerate(_array(value, path)):
        row_path = f"{path}[{index}]"
        pair = _array(raw, row_path)
        if len(pair) != 2:
            raise DecodeError(f"{row_path}: expected two-item array")
        enum_value = _enum_value(pair[0], f"{row_path}[0]", enum_type)
        status = enum_value.value
        if status in seen:
            raise DecodeError(f"{row_path}[0]: duplicate status {status!r}")
        count = _integer(pair[1], f"{row_path}[1]")
        if count < 1:
            raise DecodeError(f"{row_path}[1]: count must be positive")
        seen.add(status)
        rows.append((status, count))
    return tuple(rows)


def _decode_system_map_unit(value: object, path: str) -> SystemMapUnit:
    obj = _fields(value, path, _SYSTEM_MAP_UNIT_FIELDS)
    digest = _digest(
        obj["acceptance_pack_digest"], f"{path}.acceptance_pack_digest", allow_empty=True
    )
    return SystemMapUnit(
        name=_string(obj["name"], f"{path}.name"),
        version=_string(obj["version"], f"{path}.version"),
        status=_enum_value(obj["status"], f"{path}.status", UnitStatus).value,
        depends_on=_strings(obj["depends_on"], f"{path}.depends_on"),
        acceptance_pack_version=_string(
            obj["acceptance_pack_version"], f"{path}.acceptance_pack_version"
        ),
        acceptance_pack_digest=digest,
        acceptance_test_set_digest=_digest(
            obj["acceptance_test_set_digest"],
            f"{path}.acceptance_test_set_digest",
            allow_empty=True,
        ),
        pack_history=_strings(obj["pack_history"], f"{path}.pack_history"),
        rebound_history=tuple(
            _decode_pack_rebound(raw, f"{path}.rebound_history[{index}]")
            for index, raw in enumerate(
                _array(obj["rebound_history"], f"{path}.rebound_history")
            )
        ),
        pack_binding=_decode_pack_binding(
            obj["pack_binding"], digest, f"{path}.pack_binding"
        ),
        published_once=_boolean(obj["published_once"], f"{path}.published_once"),
        blocking_deviation_ids=_strings(
            obj["blocking_deviation_ids"], f"{path}.blocking_deviation_ids"
        ),
    )


def _decode_system_map_deviation(
    value: object, path: str
) -> SystemMapDeviation:
    obj = _fields(value, path, _DEVIATION_FIELDS)
    return SystemMapDeviation(
        deviation_id=_string(obj["deviation_id"], f"{path}.deviation_id"),
        deviation_type=_enum_value(
            obj["deviation_type"], f"{path}.deviation_type", DeviationType
        ).value,
        unit=_decode_unit_ref(obj["unit"], f"{path}.unit"),
        status=_enum_value(
            obj["status"], f"{path}.status", DeviationStatus
        ).value,
        amendment_version=_string(
            obj["amendment_version"], f"{path}.amendment_version"
        ),
        impact_set=_strings(obj["impact_set"], f"{path}.impact_set"),
        release_impact_set=_strings(
            obj["release_impact_set"], f"{path}.release_impact_set"
        ),
    )


def _decode_system_map_release(value: object, path: str) -> SystemMapRelease:
    obj = _fields(value, path, _RELEASE_FIELDS)
    includes_path = f"{path}.includes"
    return SystemMapRelease(
        release_id=_string(obj["release_id"], f"{path}.release_id"),
        archetype=_enum_value(
            obj["archetype"], f"{path}.archetype", ReleaseArchetype
        ).value,
        state=_enum_value(obj["state"], f"{path}.state", ReleaseState).value,
        includes=tuple(
            _decode_unit_ref(item, f"{includes_path}[{index}]")
            for index, item in enumerate(_array(obj["includes"], includes_path))
        ),
        criteria=_decode_criteria(obj["criteria"], f"{path}.criteria"),
        closure=_decode_closure(obj["closure"], f"{path}.closure"),
        bundle_inventory_digest=_digest(
            obj["bundle_inventory_digest"],
            f"{path}.bundle_inventory_digest",
            allow_empty=True,
        ),
    )


def _decode_next_action(value: object, path: str) -> NextAction:
    obj = _fields(value, path, _NEXT_ACTION_FIELDS)
    return NextAction(
        subject_kind=_string(obj["subject_kind"], f"{path}.subject_kind"),
        subject_id=_string(obj["subject_id"], f"{path}.subject_id"),
        command=_string(obj["command"], f"{path}.command"),
        reason=_string(obj["reason"], f"{path}.reason"),
    )


def _non_negative(value: object, path: str) -> int:
    number = _integer(value, path)
    if number < 0:
        raise DecodeError(f"{path}: must be non-negative")
    return number


def _decode_status_facts(value: object, path: str) -> StatusFacts:
    obj = _fields(
        value, path, _STATUS_FACTS_FIELDS, _STATUS_FACTS_OPTIONAL_FIELDS
    )
    return StatusFacts(
        unit_counts=_decode_count_rows(
            obj["unit_counts"], f"{path}.unit_counts", UnitStatus
        ),
        deviation_counts=_decode_count_rows(
            obj["deviation_counts"], f"{path}.deviation_counts", DeviationStatus
        ),
        release_counts=_decode_count_rows(
            obj["release_counts"], f"{path}.release_counts", ReleaseState
        ),
        evidence_chains=_non_negative(
            obj["evidence_chains"], f"{path}.evidence_chains"
        ),
        anchored_current=_non_negative(
            obj["anchored_current"], f"{path}.anchored_current"
        ),
        anchor_run_claims=_decode_ci_exception_rows(
            obj["anchor_run_claims"], f"{path}.anchor_run_claims"
        ),
        anchor_mode=_enum_value(
            obj["anchor_mode"], f"{path}.anchor_mode", AnchorMode
        ).value,
        tier=_enum_value(obj["tier"], f"{path}.tier", Tier).value,
        effects_required=_boolean(obj.get("effects_required", False), f"{path}.effects_required"),
        ci_policy=(
            CiPolicy.LEDGER.value
            if "ci_policy" not in obj
            else _enum_value(
                obj["ci_policy"], f"{path}.ci_policy", CiPolicy
            ).value
        ),
        ci_exceptions=_decode_ci_exception_rows(
            obj.get("ci_exceptions", []), f"{path}.ci_exceptions"
        ),
        formal_certificate_recorded=_boolean(
            obj["formal_certificate_recorded"],
            f"{path}.formal_certificate_recorded",
        ),
        next_action_count=_non_negative(
            obj["next_action_count"], f"{path}.next_action_count"
        ),
        late_bound_pack_units=_strings(
            obj["late_bound_pack_units"], f"{path}.late_bound_pack_units"
        ),
        rebound_pack_units=_strings(
            obj["rebound_pack_units"], f"{path}.rebound_pack_units"
        ),
        pack_rebounds=_strings(obj["pack_rebounds"], f"{path}.pack_rebounds"),
        unbound_pack_units=_strings(
            obj["unbound_pack_units"], f"{path}.unbound_pack_units"
        ),
    )


def _decode_producer_edges(value: object, path: str) -> tuple[tuple[str, str], ...]:
    edges: list[tuple[str, str]] = []
    for index, raw in enumerate(_array(value, path)):
        edge_path = f"{path}[{index}]"
        pair = _array(raw, edge_path)
        if len(pair) != 2:
            raise DecodeError(f"{edge_path}: expected two-item array")
        edges.append(
            (
                _string(pair[0], f"{edge_path}[0]"),
                _string(pair[1], f"{edge_path}[1]"),
            )
        )
    return tuple(edges)


def _decode_ci_exception_rows(
    value: object, path: str
) -> tuple[tuple[str, str], ...]:
    rows: list[tuple[str, str]] = []
    for index, raw in enumerate(_array(value, path)):
        row_path = f"{path}[{index}]"
        row = _array(raw, row_path)
        if len(row) != 2:
            raise DecodeError(f"{row_path}: expected two-item array")
        rows.append(
            (
                _string(row[0], f"{row_path}[0]"),
                _string(row[1], f"{row_path}[1]"),
            )
        )
    return tuple(rows)


def _require_unique(
    values: tuple[str, ...] | tuple[tuple[str, str], ...],
    path: str,
    label: str,
) -> None:
    seen: set[str | tuple[str, str]] = set()
    for index, value in enumerate(values):
        if value in seen:
            raise DecodeError(f"{path}[{index}]: duplicate {label} {value!r}")
        seen.add(value)


def decode_system_map(data: bytes) -> tuple[SystemMap, str]:
    """Strictly decode the one canonical system-map document format."""
    document = _fields(
        _decode_json(data, "system map"), "", _SYSTEM_MAP_DOCUMENT_FIELDS
    )
    map_format = _integer(document["map_format"], "map_format")
    if map_format != 5:
        raise DecodeError(
            f"map_format: expected 5; format {map_format} is no longer supported"
        )
    source_state_digest = _digest(
        document["source_state_digest"], "source_state_digest"
    )
    obj = _fields(
        document["map"],
        "map",
        _SYSTEM_MAP_FIELDS,
        _SYSTEM_MAP_OPTIONAL_FIELDS,
    )
    revision = _non_negative(obj["revision"], "map.revision")
    units = tuple(
        _decode_system_map_unit(item, f"map.units[{index}]")
        for index, item in enumerate(_array(obj["units"], "map.units"))
    )
    deviations = tuple(
        _decode_system_map_deviation(item, f"map.deviations[{index}]")
        for index, item in enumerate(
            _array(obj["deviations"], "map.deviations")
        )
    )
    releases = tuple(
        _decode_system_map_release(item, f"map.releases[{index}]")
        for index, item in enumerate(_array(obj["releases"], "map.releases"))
    )
    evidence_heads = tuple(
        _decode_evidence_head(item, f"map.evidence_heads[{index}]")
        for index, item in enumerate(
            _array(obj["evidence_heads"], "map.evidence_heads")
        )
    )
    actions = tuple(
        _decode_next_action(item, f"map.next_actions[{index}]")
        for index, item in enumerate(
            _array(obj["next_actions"], "map.next_actions")
        )
    )
    # D-9: superseded history may share a name; the map mirrors the snapshot's
    # own uniqueness rules — exact NAME@VERSION unique, and at most one ACTIVE
    # record per name.
    _require_unique(
        tuple((unit.name, unit.version) for unit in units),
        "map.units",
        "unit binding",
    )
    _require_unique(
        tuple(unit.name for unit in units if unit.status != UnitStatus.SUPERSEDED.value),
        "map.units",
        "active unit name",
    )
    _require_unique(
        tuple(deviation.deviation_id for deviation in deviations),
        "map.deviations",
        "deviation id",
    )
    _require_unique(
        tuple(release.release_id for release in releases),
        "map.releases",
        "release id",
    )
    _require_unique(
        tuple((head.unit_name, head.unit_version) for head in evidence_heads),
        "map.evidence_heads",
        "unit ref",
    )
    map = SystemMap(
        revision=revision,
        event_head=_digest(
            obj["event_head"], "map.event_head", allow_empty=True
        ),
        units=units,
        producer_edges=_decode_producer_edges(
            obj["producer_edges"], "map.producer_edges"
        ),
        deviations=deviations,
        releases=releases,
        evidence_heads=evidence_heads,
        anchor_mode=_enum_value(
            obj["anchor_mode"], "map.anchor_mode", AnchorMode
        ).value,
        tier=_enum_value(obj["tier"], "map.tier", Tier).value,
        effects_required=_boolean(obj.get("effects_required", False), "map.effects_required"),
        ci_policy=(
            CiPolicy.LEDGER.value
            if "ci_policy" not in obj
            else _enum_value(
                obj["ci_policy"], "map.ci_policy", CiPolicy
            ).value
        ),
        ci_exceptions=_decode_ci_exception_rows(
            obj.get("ci_exceptions", []), "map.ci_exceptions"
        ),
        formal_certificate_digest=_digest(
            obj["formal_certificate_digest"],
            "map.formal_certificate_digest",
            allow_empty=True,
        ),
        next_actions=actions,
        status_facts=_decode_status_facts(obj["status_facts"], "map.status_facts"),
    )
    if map.status_facts.effects_required != map.effects_required:
        raise DecodeError("map.status_facts.effects_required: must equal map.effects_required")
    if map.status_facts.tier != map.tier:
        raise DecodeError(
            "map.status_facts.tier: must equal map.tier "
            f"({map.status_facts.tier!r} != {map.tier!r})"
        )
    if map.status_facts.ci_policy != map.ci_policy:
        raise DecodeError(
            "map.status_facts.ci_policy: must equal map.ci_policy"
        )
    if map.status_facts.ci_exceptions != map.ci_exceptions:
        raise DecodeError(
            "map.status_facts.ci_exceptions: must equal map.ci_exceptions"
        )
    expected_anchor_claims = tuple(
        (head.ref().label(), head.anchor_run_id)
        for head in map.evidence_heads
        if head.anchor_run_id
    )
    if map.status_facts.anchor_run_claims != expected_anchor_claims:
        raise DecodeError(
            "map.status_facts.anchor_run_claims: must equal the evidence-head claims"
        )
    if encode_system_map(map, source_state_digest) != data:
        raise DecodeError("$: non-canonical system map encoding")
    return map, source_state_digest
