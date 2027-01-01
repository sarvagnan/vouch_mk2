"""Thin command-line transport for structured Vouch checks."""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager, nullcontext, suppress
from enum import Enum
from typing import Callable, Protocol, cast, get_args, get_origin, get_type_hints

from vouch_mk2 import __version__
from vouch_mk2.checks import CheckReport, CheckResult, run_checks
from vouch_mk2.bundle import (
    build_inventory,
    build_pack_inventory,
    pack_test_set_digest,
)
from vouch_mk2.core import (
    Accepted,
    AnchorMode,
    Command,
    EvidenceEvent,
    EvidenceRecorded,
    EvidenceKind,
    EvidenceOutcome,
    FormalCertificateRecorded,
    LaunchCriteria,
    RecordEvidence,
    RecordFormalCertificate,
    Refused,
    Snapshot,
    Tier,
    UnitStatus,
    Unit,
    UnitRef,
    decide,
    valid_command_line,
)
from vouch_mk2.core import commands as command_module
from vouch_mk2.core.evidence_policy import (
    JUNIT_TOKEN,
    READS_REPORT_REQUIRED,
    READS_TOKEN,
    REPORT_REQUIRED,
    count_token,
    report_policy_violation,
    requires_reads_report,
    requires_report,
)
from vouch_mk2.core.merge_comparison import merge_snapshot_differences
from vouch_mk2.core.model import (
    EvidencePolicy,
    READS_REPORT_EVIDENCE_FORMAT,
    TEST_REPORT_EVIDENCE_FORMAT,
)
from vouch_mk2.formal.run import FormalRun, passed, run_formal
from vouch_mk2.git_merge import merge_git_stages
from vouch_mk2.hook import HookError, edit_target_from_json, hook_message
from vouch_mk2.init import (
    InitError,
    InitIncompletePublication,
    InitStatus,
    generated_workflow,
    init_project,
    refresh_workflow,
)
from vouch_mk2.ir import mk2
from vouch_mk2.ir.schema import Coverage, RequirementLevel, Verdict
from vouch_mk2.io import (
    read_regular_nofollow,
    write_atomic,
    write_atomic_with_parents,
)
from vouch_mk2.lock import build_lock, lock_digest, running_lock_bytes
from vouch_mk2.migrate import (
    MigrationRefused,
    _read_config_anchor,
    _read_config_tier,
    apply_migration,
    plan_migration,
    read_ledger,
    render_diff,
    validate_candidate,
)
from vouch_mk2.mcp import run_stdio
from vouch_mk2.projections import NextAction, next_actions, status_facts
from vouch_mk2.projections.evidence import ReadsComparison, UnboundRead
from vouch_mk2.reads import (
    GitProject,
    classify_reads,
    hash_tracked_reads,
    open_git_project,
    read_listed_paths,
    shown_name,
)
from vouch_mk2.store import (
    CURRENT_STATE_FORMAT,
    DEFAULT_MAX_ARTIFACT_BYTES,
    ArtifactKind,
    DecodeError,
    Store,
    StoreError,
    decode_system_map,
    digest_of,
)
from vouch_mk2.store.codec import (
    decode_raw_document,
    decode_test_report,
    encode_reads_report,
    encode_test_report,
)
from vouch_mk2.store.junit import read_junit_report
from vouch_mk2.store.upgrade import UpgradeRefused
from vouch_mk2.store.event_log import ci_run_id, commit_events, default_actor
from vouch_mk2.store.merge import merge_store_roots, read_verified_snapshot
from vouch_mk2.verify import (
    ProjectionRegenerationError,
    RefusedError,
    UpgradeResult,
    emit_context,
    emit_system_map,
    pending_anchor_is_only_unchecked,
    read_comparison_red_report,
    read_evidence_policy,
    read_evidence_view,
    record_evidence,
    record_formal_certificate,
    run_artifact_checks,
    upgrade_store,
)


class _Arguments(argparse.Namespace):
    command: str
    root: str
    json_output: bool
    ci: bool
    pending_anchor_ok: bool
    record: bool
    target: str | None
    output: str
    project: str
    pack_file: list[str]
    pack_test_file: list[str]
    pack_effects_file: str
    pack_evidence_file: list[str]
    reason: str
    lock_path: str | None
    test_job: list[str]
    edit_target: str | None
    ledger: str
    anchor_mode: str | None
    config: str | None
    drop_qualified: bool
    approve: bool
    dry_run: bool
    was_published: list[str]
    never_published: list[str]
    command_argv: list[str]
    redact_arg: list[int]
    junit_report: bool
    reads_report: bool
    tree: str
    exclude: list[str]
    tier: str
    actor: str
    other: str
    base: str
    head: str
    merged: str
    evidence_unit: UnitRef | None


class _VersionAction(argparse.Action):
    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: object,
        option_string: str | None = None,
    ) -> None:
        try:
            payload = running_lock_bytes()
        except StoreError as error:
            parser.exit(2, f"vouch-mk2: {error}\n")
        version = f"vouch-mk2 {__version__}"
        if payload is not None:
            version += f" lock {lock_digest(payload)}"
        print(version)
        parser.exit()


def _parser(program_name: str = "vouch-mk2") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=program_name)
    parser.add_argument(
        "--version", action=_VersionAction, nargs=0, help="show version and lock identity"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="run structured snapshot checks")
    check.add_argument(
        "--ci",
        action="store_true",
        help=(
            "enforce and name the store's recorded CI policy"
        ),
    )
    check.add_argument(
        "--pending-anchor-ok",
        action="store_true",
        help=(
            "exit successfully when the only mechanical NOT-CHECKED row is "
            "check.evidence-anchors reporting a pending CI anchor"
        ),
    )
    check.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="emit one JSON report instead of text",
    )
    check.add_argument(
        "--verbose",
        action="store_true",
        help="list every tier control (org.tier-controls) in text output",
    )
    check.add_argument(
        "--root",
        default=".",
        help="store root directory (default: current directory)",
    )
    check.add_argument(
        "--project",
        default="",
        help=(
            "project root for pack and workflow checks; pack checks default to "
            "the parent of --root when its basename is .vouch"
        ),
    )
    formal = commands.add_parser(
        "formal", help="explore and check the bounded runtime relation"
    )
    formal.add_argument(
        "--root",
        default="",
        help="store root directory (required with --record)",
    )
    formal.add_argument(
        "--actor",
        default=default_actor(),
        help="recorded actor claim (default: OS user)",
    )
    formal.add_argument(
        "--record",
        action="store_true",
        help="record the passing formal certificate in the store",
    )
    for name, help_text in (
        ("generate", "generate the canonical system map"),
        ("next", "show binding next actions"),
        ("status", "show aggregate snapshot status facts"),
        ("show-effects", "show each active unit's declared effects"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument(
            "--root",
            default=".",
            help="store root directory (default: current directory)",
        )
        if name in {"next", "status", "show-effects"}:
            command.add_argument(
                "--json",
                dest="json_output",
                action="store_true",
                help="emit structured invocations instead of text",
            )
    evidence = commands.add_parser(
        "show-evidence", help="show recorded evidence and current-pack witnesses"
    )
    evidence.add_argument(
        "--root",
        default=".",
        help="store root directory (default: current directory)",
    )
    evidence.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="emit one JSON result instead of text",
    )
    evidence.add_argument(
        "--unit",
        dest="evidence_unit",
        metavar="NAME@VERSION",
        type=_unit_ref,
        help="show only this exact unit version, including superseded versions",
    )
    bundle_inventory = commands.add_parser(
        "bundle-inventory",
        help="build and place a content-addressed bundle inventory",
    )
    bundle_inventory.add_argument("--root", required=True, help="store root directory")
    bundle_inventory.add_argument(
        "--tree", required=True, help="directory tree to inventory"
    )
    bundle_inventory.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="PATTERN",
        help="exclude a path pattern (repeatable)",
    )
    bundle_inventory.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="emit one JSON result instead of text",
    )
    upgrade = commands.add_parser(
        "upgrade", help="upgrade state.json to the current state format"
    )
    upgrade.add_argument(
        "--root",
        default=".",
        help="store root directory (default: current directory)",
    )
    upgrade.add_argument(
        "--actor",
        default=default_actor(),
        help="recorded actor claim for the pre-log checkpoint (default: OS user)",
    )
    upgrade.add_argument(
        "--dry-run",
        action="store_true",
        help="show required format steps without changing the store",
    )
    upgrade.add_argument(
        "--was-published",
        action="append",
        default=[],
        metavar="NAME@V",
        help="assert that an ambiguous legacy unit was previously published",
    )
    upgrade.add_argument(
        "--never-published",
        action="append",
        default=[],
        metavar="NAME@V",
        help="assert that an ambiguous legacy unit was never published",
    )
    context = commands.add_parser(
        "emit-context", help="emit deterministic agent context"
    )
    context.add_argument(
        "--root",
        default=".",
        help="store root directory (default: current directory)",
    )
    context.add_argument(
        "--target",
        default=None,
        help="optional caller-chosen context target path",
    )
    build = commands.add_parser(
        "build-lock", help="build the reproducible vouch.lock zipapp"
    )
    build.add_argument("--output", required=True, help="lock output path")
    self_check = commands.add_parser(
        "self-check",
        help="print the digest of the running vouch.lock; --expect pins it",
    )
    self_check.add_argument(
        "--expect",
        default=None,
        help=(
            "a 64-hex digest, or @PATH to a config.json carrying lock_digest; "
            "exit 1 unless the running lock's digest matches"
        ),
    )
    init = commands.add_parser(
        "init",
        help="initialize the closed D-7 project file set",
        epilog=(
            "Exit codes: 0 initialized; 2 refused with nothing written; "
            "3 suggestion files written—review/replace them and rerun init; "
            "4 incomplete publication—complete remnants remain; fix the cause "
            "and retry init."
        ),
    )
    init.add_argument("--project", required=True, help="target project directory")
    init.add_argument(
        "--tier",
        choices=tuple(tier.value for tier in Tier),
        default=Tier.LIGHTWEIGHT.value,
        help="initial assurance tier (default: lightweight)",
    )
    init.add_argument(
        "--lock",
        dest="lock_path",
        default=None,
        help="existing lock to vendor instead of building/copying the running code",
    )
    init.add_argument(
        "--test-job",
        action="append",
        default=[],
        help=(
            "GitHub Actions job id to place in the printed reusable-workflow "
            "caller gate; repeat for multiple project test jobs"
        ),
    )
    init.add_argument(
        "--actor",
        default=default_actor(),
        help="recorded actor claim (default: OS user)",
    )
    refresh = commands.add_parser(
        "refresh-workflow",
        help="replace the project's generated .github/workflows/vouch.yml",
    )
    refresh.add_argument("--project", required=True, help="target project directory")
    mcp = commands.add_parser(
        "mcp", help="serve read-only MCP over line-delimited stdio for ONE store"
    )
    mcp.add_argument(
        "--root",
        required=True,
        help="the store root this server is pinned to (tools take no root)",
    )
    hook = commands.add_parser("hook", help="run a warn-only check for an edit target")
    hook.add_argument(
        "--edit-target",
        default=None,
        help="edited file or directory; absent reads tool_input.file_path from stdin JSON",
    )
    migrate = commands.add_parser(
        "migrate", help="plan or approve a strict Vouch 0.6 ledger migration"
    )
    migrate.add_argument("--ledger", required=True, help="0.6 ledger JSON path")
    migrate.add_argument(
        "--anchor-mode",
        choices=("none", "ci"),
        default=None,
        help="mk2 anchor mode (overrides --config)",
    )
    migrate.add_argument(
        "--actor",
        default=default_actor(),
        help="recorded actor claim (default: OS user)",
    )
    migrate.add_argument(
        "--config",
        default=None,
        help="optional 0.6 config.json carrying anchor.mode and its legacy tier",
    )
    migrate.add_argument(
        "--drop-qualified",
        action="store_true",
        help="report and omit unrepresentable qualified releases",
    )
    migrate.add_argument(
        "--approve",
        action="store_true",
        help="write the validated candidate to a fresh target/.vouch",
    )
    migrate.add_argument(
        "--target",
        default=None,
        help="existing target project directory (required with --approve)",
    )
    merge = commands.add_parser(
        "merge", help="merge another event-log branch into this store by replay"
    )
    merge.add_argument("--root", required=True, help="our store root directory")
    merge.add_argument("--other", required=True, help="other store root directory")
    merge.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="emit one JSON result instead of text",
    )
    merge.add_argument(
        "--actor",
        default=default_actor(),
        help="recorded actor claim (default: OS user)",
    )
    check_merge = commands.add_parser(
        "check-merge", help="compare the proposed merged store with replay of HEAD onto BASE"
    )
    check_merge.add_argument("--base", required=True, help="base store root directory")
    check_merge.add_argument("--head", required=True, help="head store root directory")
    check_merge.add_argument("--merged", required=True, help="merged store root directory")
    merge_git = commands.add_parser(
        "merge-git-stages",
        help="recover a conflicted store from Git index stages without staging it",
    )
    merge_git.add_argument("--root", required=True, help="conflicted store root directory")
    merge_git.add_argument(
        "--actor",
        default=default_actor(),
        help="recorded actor claim (default: OS user)",
    )
    _add_lifecycle_parsers(commands)
    return parser


def _format_result(result: CheckResult, *, detail: str | None = None) -> str:
    details = (result.detail if detail is None else detail).splitlines() or [""]
    return "\n".join(
        f"{result.verdict.value.upper():<14} {result.check_id}"
        + (f"  {detail}" if detail else "")
        for detail in details
    )


def _tier_control_summary(tier: Tier) -> str:
    requirements = mk2.MK2.tier_requirements
    coverage: Counter[Coverage] = Counter()
    waived = 0
    for requirement in requirements:
        cell = requirement.cell(tier)
        if cell.level is RequirementLevel.WAIVED:
            waived += 1
        else:
            coverage[cell.coverage] += 1
    counts = (
        (coverage[Coverage.FULL], "fully checked"),
        (coverage[Coverage.PARTIAL], "partially checked"),
        (coverage[Coverage.NONE], "not checked"),
        (waived, "waived"),
    )
    breakdown = ", ".join(f"{count} {label}" for count, label in counts if count)
    return (
        f"{tier.value}: {len(requirements)} controls — {breakdown} "
        "(run check --verbose to list them)"
    )


def _present_text(report: CheckReport, *, tier: Tier, verbose: bool) -> None:
    print(f"revision: {report.revision}")
    print("mechanical")
    for result in report.mechanical:
        print(_format_result(result))
    print("organizational (never mechanically provable)")
    for result in report.organizational:
        detail = None
        if result.check_id == mk2.ORG_TIER_CONTROLS and not verbose:
            detail = _tier_control_summary(tier)
        print(_format_result(result, detail=detail))
    print(f"composed: {report.composed().value.upper()}")


def _result_object(result: CheckResult) -> dict[str, str]:
    return {
        "check_id": result.check_id,
        "verdict": result.verdict.value,
        "detail": result.detail,
    }


def _present_json(report: CheckReport) -> None:
    payload = {
        "revision": report.revision,
        "mechanical": [_result_object(result) for result in report.mechanical],
        "organizational": [
            _result_object(result) for result in report.organizational
        ],
        "composed": report.composed().value,
    }
    print(json.dumps(payload, sort_keys=True))


def _present_formal(run: FormalRun) -> None:
    for universe in run.universes:
        print(f"universe: {universe.universe_name}")
        print(f"states: {universe.state_count}")
        print(f"transitions: {universe.transition_count}")
        print("invariants")
        for verdict in universe.invariants:
            print(f"{'PASS' if verdict.held else 'FAIL':<5} {verdict.invariant_id}")
            if verdict.detail:
                print(f"  {verdict.detail}")
            for violation in verdict.violations:
                print(f"  {violation}")
    print("witnesses")
    for verdict in run.witnesses:
        status = "DISCRIMINATED" if verdict.discriminated else "NOT-DISCRIMINATED"
        print(
            f"{status:<17} {verdict.witness_id} -> {verdict.invariant_id}"
        )


type _LifecycleHandler = Callable[[argparse.Namespace], int]
type _CommandClass = type[Command]


class _Subparsers(Protocol):
    def add_parser(
        self, name: str, **kwargs: object
    ) -> argparse.ArgumentParser: ...


def _kebab_case(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "-", name).lower().replace("_", "-")


def _unit_ref(value: str) -> UnitRef:
    if value.count("@") != 1:
        raise argparse.ArgumentTypeError("expected NAME@VERSION")
    name, version = value.split("@", 1)
    if not name or not version:
        raise argparse.ArgumentTypeError("expected NAME@VERSION")
    return UnitRef(name, version)


def _command_classes() -> tuple[_CommandClass, ...]:
    reflected = {
        value
        for value in vars(command_module).values()
        if isinstance(value, type)
        and dataclasses.is_dataclass(value)
        and hasattr(value, "ir_command")
    }
    command_classes = cast(set[_CommandClass], reflected)
    return tuple(sorted(command_classes, key=_command_class_label))


def _command_class_label(command_type: _CommandClass) -> str:
    return cast(str, command_type.ir_command)


_LIFECYCLE_COMMANDS: dict[str, _CommandClass] = {
    cast(str, command_type.ir_command): command_type
    for command_type in _command_classes()
}


def _add_lifecycle_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--root", required=True, help="store root directory")
    parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="emit one JSON result instead of text",
    )
    parser.add_argument(
        "--actor",
        default=default_actor(),
        help="recorded actor claim (default: OS user)",
    )


def _is_string_tuple(annotation: object) -> bool:
    return get_origin(annotation) is tuple and get_args(annotation) == (str, Ellipsis)


def _add_reflected_field(
    parser: argparse.ArgumentParser,
    field: dataclasses.Field[object],
    annotation: object,
) -> None:
    flag = "--" + field.name.replace("_", "-")
    required = (
        field.default is dataclasses.MISSING
        and field.default_factory is dataclasses.MISSING
    )
    if annotation is str:
        parser.add_argument(flag, required=required)
        return
    if _is_string_tuple(annotation):
        parser.add_argument(flag, action="append", required=required, default=[])
        return
    if annotation is UnitRef:
        parser.add_argument(flag, type=_unit_ref, required=required, metavar="NAME@VERSION")
        return
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        parser.add_argument(
            flag,
            choices=tuple(member.value for member in annotation),
            required=required,
        )
        return
    if annotation is LaunchCriteria:
        parser.add_argument("--launch-criteria", action="append", required=True)
        parser.add_argument("--verification-window", required=True)
        parser.add_argument("--rollback-trigger", action="append", required=True)
        parser.add_argument("--go-no-go-authority", required=True)
        return
    raise TypeError(
        f"unsupported lifecycle field {field.name!r} on "
        f"{field.type!r} ({annotation!r})"
    )


def _add_lifecycle_parsers(commands: _Subparsers) -> None:
    for verb, command_type in _LIFECYCLE_COMMANDS.items():
        documentation = (command_type.__doc__ or "").splitlines()[0]
        if not documentation or documentation.startswith(command_type.__name__ + "("):
            documentation = f"Record the {verb.replace('-', ' ')} command"
        parser = commands.add_parser(
            verb,
            help=documentation,
        )
        _add_lifecycle_common(parser)
        if command_type in {
            command_module.FreezeAcceptance,
            command_module.BindPack,
            command_module.RebindPack,
        }:
            parser.add_argument("--name", required=True)
            if command_type is command_module.FreezeAcceptance:
                parser.add_argument("--pack-version", required=True)
            if command_type is command_module.RebindPack:
                parser.add_argument("--reason", required=True)
            parser.add_argument(
                "--project",
                default=".",
                help="project root for --pack-file paths (default: current directory)",
            )
            parser.add_argument(
                "--pack-file",
                action="append",
                default=[],
                help="project-relative acceptance spec file (repeatable)",
            )
            parser.add_argument(
                "--pack-test-file",
                action="append",
                default=[],
                help="project-relative executable acceptance test file (repeatable)",
            )
            parser.add_argument(
                "--pack-effects-file", default="",
                help="project-relative effects declaration JSON",
            )
            if command_type is not command_module.BindPack:
                parser.add_argument(
                    "--pack-evidence-file",
                    action="append",
                    default=[],
                    metavar="PATH",
                    help="project-relative evidence policy JSON (requires a spec or test file)",
                )
            continue
        if command_type is command_module.RecordEvidence:
            parser.usage = (
                "%(prog)s [-h] --root ROOT [--json] [--actor ACTOR] --unit NAME@VERSION "
                "--kind {red,green,refactor} [--redact-arg INDEX] [--junit-report] "
                "[--reads-report [--project PATH]] -- <argv...>"
            )
            parser.epilog = (
                "the recorded outcome is the exit status of a process this verb spawned."
            )
            parser.add_argument("--unit", type=_unit_ref, required=True, metavar="NAME@VERSION")
            parser.add_argument(
                "--kind",
                choices=tuple(kind.value for kind in EvidenceKind),
                required=True,
            )
            parser.add_argument(
                "--redact-arg",
                action="append",
                type=int,
                default=[],
                metavar="INDEX",
                help=(
                    "store <redacted> for this zero-based child argv position "
                    "(repeatable; argv[0] cannot be redacted)"
                ),
            )
            parser.add_argument(
                "--junit-report",
                action="store_true",
                help="collect a JUnit XML report at the private path substituted for {junit}",
            )
            parser.add_argument(
                "--reads-report",
                action="store_true",
                help=(
                    "collect the NUL-terminated list of files the command read at the private "
                    "path substituted for {reads}; store hashes of those Git tracks"
                ),
            )
            parser.add_argument(
                "--project",
                default=".",
                metavar="PATH",
                help="project root for --reads-report, in a Git work tree (default: current directory)",
            )
            continue
        if command_type is command_module.RecordFormalCertificate:
            continue
        annotations = get_type_hints(command_type)
        for field in dataclasses.fields(command_type):
            if (
                command_type is command_module.AdvanceAnchor
                and field.name == "run_id"
            ):
                continue
            _add_reflected_field(parser, field, annotations[field.name])


def _deduplicated(values: Sequence[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(values))


def _command_kwargs(
    command_type: _CommandClass, namespace: argparse.Namespace
) -> dict[str, object]:
    annotations = get_type_hints(command_type)
    values: dict[str, object] = {}
    for field in dataclasses.fields(command_type):
        if (
            command_type is command_module.AdvanceAnchor
            and field.name == "run_id"
        ):
            continue
        annotation = annotations[field.name]
        if annotation is LaunchCriteria:
            values[field.name] = LaunchCriteria(
                launch_criteria=_deduplicated(namespace.launch_criteria),
                verification_window=namespace.verification_window,
                rollback_triggers=_deduplicated(namespace.rollback_trigger),
                go_no_go_authority=namespace.go_no_go_authority,
            )
            continue
        value = getattr(namespace, field.name)
        if (
            command_type is command_module.AdvanceAnchor
            and field.name == "unit_version"
            and value is None
        ):
            value = ""
        if _is_string_tuple(annotation):
            value = _deduplicated(value)
        elif isinstance(annotation, type) and issubclass(annotation, Enum):
            value = annotation(value)
        values[field.name] = value
    return values


def _wire_value(value: object) -> object:
    if isinstance(value, Enum):
        return value.value
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _wire_value(getattr(value, field.name))
            for field in dataclasses.fields(value)
        }
    if tuple in type(value).__mro__:
        return [_wire_value(item) for item in cast(tuple[object, ...], value)]
    if list in type(value).__mro__:
        return [_wire_value(item) for item in cast(list[object], value)]
    if isinstance(value, dict):
        return {str(key): _wire_value(item) for key, item in value.items()}
    return value


def _event_object(event: object) -> dict[str, object]:
    fields = cast(dict[str, object], _wire_value(event))
    if "event" in fields:
        fields["evidence"] = fields.pop("event")
    return {"event": _kebab_case(type(event).__name__), **fields}


def _present_refusal(
    json_output: bool, refusal: Refused | RefusedError
) -> int:
    if json_output:
        print(
            json.dumps(
                {
                    "accepted": False,
                    "violations": [
                        {"code": violation.code, "detail": violation.detail}
                        for violation in refusal.violations
                    ],
                },
                sort_keys=True,
            )
        )
    else:
        for violation in refusal.violations:
            print(f"{violation.code}: {violation.detail}", file=sys.stderr)
    return 2


def _present_accepted_json(revision: int, events: Sequence[object]) -> None:
    print(
        json.dumps(
            {
                "accepted": True,
                "revision": revision,
                "events": [_event_object(event) for event in events],
            },
            sort_keys=True,
        )
    )


def _accepted_text(command: Command, snapshot: Snapshot) -> str:
    name = getattr(command, "name", None)
    if isinstance(name, str):
        unit = snapshot.unit(name)
        if unit is not None:
            return f"{unit.ref().label()}: {unit.status.value}"
    deviation_id = getattr(command, "deviation_id", None)
    if isinstance(deviation_id, str):
        deviation = snapshot.deviation(deviation_id)
        if deviation is not None:
            return f"deviation {deviation_id}: {deviation.status.value}"
    release_id = getattr(command, "release_id", None)
    if isinstance(release_id, str):
        release = snapshot.release(release_id)
        if release is not None:
            return f"release {release_id}: {release.state.value}"
    if isinstance(command, command_module.AdvanceAnchor):
        head = (
            snapshot.evidence_head_ref(UnitRef(command.unit_name, command.unit_version))
            if command.unit_version
            else snapshot.evidence_head(command.unit_name)
        )
        if head is not None:
            return f"{head.ref().label()}: anchor {head.anchored[:16]}"
    tier = getattr(command, "tier", None)
    if isinstance(tier, Enum):
        return f"tier: {tier.value}"
    policy = getattr(command, "policy", None)
    if isinstance(policy, Enum):
        return f"ci policy: {policy.value}"
    mode = getattr(command, "mode", None)
    if isinstance(mode, Enum):
        return f"anchor mode: {mode.value}"
    return f"{cast(str, type(command).ir_command)}: recorded"


def _generic_lifecycle_handler(
    command_type: _CommandClass, namespace: argparse.Namespace
) -> int:
    constructor = cast(Callable[..., Command], command_type)
    run_id = ci_run_id()
    command_kwargs = _command_kwargs(command_type, namespace)
    if command_type is command_module.AdvanceAnchor:
        command_kwargs["run_id"] = run_id
    command = constructor(**command_kwargs)
    try:
        with Store.open(namespace.root) as store:
            with store.write_locked():
                snapshot = store.read_snapshot()
                decision = decide(snapshot, command)
                if isinstance(decision, Refused):
                    return _present_refusal(namespace.json_output, decision)
                next_snapshot = commit_events(
                    store,
                    snapshot,
                    decision.events,
                    actor=namespace.actor,
                    run_id=run_id,
                )
    except StoreError as error:
        print(f"vouch-mk2: {error}", file=sys.stderr)
        return 2
    if namespace.json_output:
        _present_accepted_json(next_snapshot.revision, decision.events)
    else:
        print(_accepted_text(command, next_snapshot))
    return 0


def _make_lifecycle_handler(command_type: _CommandClass) -> _LifecycleHandler:
    def handler(namespace: argparse.Namespace) -> int:
        return _generic_lifecycle_handler(command_type, namespace)

    return handler


def _pack_binding_handler(
    command_type: _CommandClass, namespace: argparse.Namespace
) -> int:
    from vouch_mk2.store import (
        ArtifactKind,
        decode_pack_inventory,
        digest_of,
        encode_pack_inventory,
    )

    data: bytes | None = None
    digest = ""
    inventory = None
    command: Command | None
    try:
        pack_files = tuple(cast(list[str], namespace.pack_file))
        pack_test_files = tuple(cast(list[str], namespace.pack_test_file))
        evidence_files: list[str] = (
            [] if command_type is command_module.BindPack
            else cast(list[str], namespace.pack_evidence_file)
        )
        if len(evidence_files) > 1:
            raise StoreError("pack.evidence-policy-invalid: --pack-evidence-file may be given only once")
        if evidence_files and not (pack_files or pack_test_files):
            raise StoreError(
                "pack.evidence-policy-invalid: --pack-evidence-file requires --pack-file or --pack-test-file"
            )
        if pack_files or pack_test_files:
            inventory = build_pack_inventory(
                namespace.project, pack_files, pack_test_files,
                namespace.pack_effects_file,
                evidence_file=evidence_files[0] if evidence_files else None,
            )
            data = encode_pack_inventory(inventory)
            digest = digest_of(ArtifactKind.ACCEPTANCE_PACK, data)
            test_set_digest = pack_test_set_digest(inventory)
        else:
            if namespace.pack_effects_file:
                raise StoreError(
                    "--pack-effects-file requires --pack-file or --pack-test-file"
                )
            test_set_digest = ""
            if command_type in {
                command_module.BindPack,
                command_module.RebindPack,
            }:
                raise StoreError(
                    f"{command_type.ir_command} refuses an empty acceptance pack inventory"
                )
        if command_type is command_module.FreezeAcceptance:
            command = command_module.FreezeAcceptance(
                name=namespace.name,
                pack_version=namespace.pack_version,
                pack_digest=digest,
                test_set_digest=test_set_digest,
                effects_declared=(inventory is not None and inventory.effects is not None),
            )
        elif command_type is command_module.BindPack:
            command = command_module.BindPack(
                name=namespace.name,
                pack_digest=digest,
                test_set_digest=test_set_digest,
                effects_declared=(inventory is not None and inventory.effects is not None),
            )
        elif command_type is command_module.RebindPack:
            command = None
        else:
            raise AssertionError("pack binding handler received another command")
        with Store.open(namespace.root) as store:
            with store.write_locked():
                snapshot = store.read_snapshot()
                if command_type is command_module.RebindPack:
                    unit = snapshot.unit(namespace.name)
                    old_inventory = (
                        None
                        if unit is None or not unit.acceptance_pack_digest
                        else decode_pack_inventory(
                            store.get_object(
                                ArtifactKind.ACCEPTANCE_PACK,
                                unit.acceptance_pack_digest,
                            )
                        )
                    )
                    command = command_module.RebindPack(
                        name=namespace.name,
                        pack_digest=digest,
                        test_set_digest=test_set_digest,
                        reason=namespace.reason,
                        old_inventory=old_inventory,
                        new_inventory=inventory,
                        old_pack_digest="" if unit is None else unit.acceptance_pack_digest,
                    )
                assert command is not None
                decision = decide(snapshot, command)
                if isinstance(decision, Refused):
                    return _present_refusal(namespace.json_output, decision)
                objects = (
                    ()
                    if data is None
                    else ((ArtifactKind.ACCEPTANCE_PACK, data),)
                )
                next_snapshot = commit_events(
                    store,
                    snapshot,
                    decision.events,
                    actor=namespace.actor,
                    run_id=ci_run_id(),
                    objects=objects,
                )
    except StoreError as error:
        print(f"vouch-mk2: {error}", file=sys.stderr)
        return 2
    if namespace.json_output:
        _present_accepted_json(next_snapshot.revision, decision.events)
    else:
        print(_accepted_text(command, next_snapshot))
    return 0


def _make_pack_binding_handler(command_type: _CommandClass) -> _LifecycleHandler:
    def handler(namespace: argparse.Namespace) -> int:
        return _pack_binding_handler(command_type, namespace)

    return handler


_SECRET_OPTIONS = frozenset(
    {"--token", "--password", "--secret", "--api-key", "--api_key"}
)
_OPAQUE_SECRET = re.compile(r"(?=.{24,}$)(?=.*[A-Za-z])(?=.*[0-9])[A-Za-z0-9_-]+")


@dataclasses.dataclass(frozen=True, slots=True)
class _EvidenceCapture:
    unit: UnitRef
    test_set_digest: str
    enforce_current: bool
    policy: EvidencePolicy | None


def _secret_looking_command(command_argv: Sequence[str]) -> bool:
    for index, argument in enumerate(command_argv):
        lowered = argument.lower()
        option = lowered.partition("=")[0]
        if option in _SECRET_OPTIONS:
            return True
        if lowered.startswith("aws_secret"):
            return True
        if (
            index > 0
            and _OPAQUE_SECRET.fullmatch(argument) is not None
            and re.fullmatch(r"[0-9a-fA-F]+", argument) is None
        ):
            return True
    return False


def _stream_child_stdout(command_argv: Sequence[str]) -> int:
    process = subprocess.Popen(command_argv, stdout=subprocess.PIPE)
    child_stdout = process.stdout
    if child_stdout is None:  # pragma: no cover - guaranteed by stdout=PIPE
        raise RuntimeError("child stdout pipe was not created")
    binary_stderr = getattr(sys.stderr, "buffer", None)
    try:
        while chunk := os.read(child_stdout.fileno(), 64 * 1024):
            if binary_stderr is None:
                sys.stderr.write(chunk.decode("utf-8", errors="replace"))
                sys.stderr.flush()
            else:
                binary_stderr.write(chunk)
                binary_stderr.flush()
    finally:
        child_stdout.close()
    return process.wait()


_TEST_REPORT_INVALID = "evidence.test-report-invalid"
_READS_REPORT_INVALID = "evidence.reads-report-invalid"


@contextmanager
def _refused_as(code: str) -> Iterator[None]:
    try:
        yield
    except (OSError, StoreError) as error:
        raise StoreError(f"{code}: {error}") from error


def _run_evidence_child(
    command_argv: list[str], *, json_output: bool, junit_report: bool, reads_report: bool,
) -> tuple[int, bytes | None, frozenset[bytes] | None]:
    """Return the exit status, the encoded test report and the paths of the reads report."""
    try:
        # TemporaryDirectory allocates atomically with mkdtemp and cleans up
        # even when execution, report validation, or the caller is interrupted.
        report_directory = (
            tempfile.TemporaryDirectory(prefix="vouch-report-")
            if junit_report or reads_report else nullcontext()
        )
        with report_directory as directory:
            if directory is not None:
                # mkdtemp applies the process umask, which can only remove bits from 0700;
                # restore the owner's bits so the child can write and Vouch can read.
                os.chmod(directory, 0o700)
            child_argv = command_argv
            junit_path = reads_path = None
            report_paths: dict[str, str] = {}
            if directory is not None and junit_report:
                junit_path = os.path.join(directory, "report.xml")
                report_paths[JUNIT_TOKEN] = junit_path
            if directory is not None and reads_report:
                reads_path = os.path.join(directory, "reads")
                report_paths[READS_TOKEN] = reads_path
            if report_paths:
                # In one pass, so that a token in a substituted path stays as it is.
                tokens = re.compile(f"({'|'.join(map(re.escape, report_paths))})")
                child_argv = [
                    "".join(report_paths.get(part, part) for part in tokens.split(item))
                    for item in child_argv
                ]
            try:
                returncode = (
                    _stream_child_stdout(child_argv)
                    if json_output
                    else subprocess.run(child_argv, check=False).returncode
                )
            except OSError as error:
                raise StoreError(f"cannot execute {command_argv[0]!r}: {error}") from error
            data = paths = None
            if returncode >= 0 and junit_path is not None:
                with _refused_as(_TEST_REPORT_INVALID):
                    report = read_junit_report(junit_path, max_bytes=DEFAULT_MAX_ARTIFACT_BYTES)
                    data = encode_test_report(report, max_bytes=DEFAULT_MAX_ARTIFACT_BYTES)
            if returncode >= 0 and reads_path is not None:
                with _refused_as(_READS_REPORT_INVALID):
                    paths = read_listed_paths(reads_path, max_bytes=DEFAULT_MAX_ARTIFACT_BYTES)
            return returncode, data, paths
    except OSError as error:
        code = _TEST_REPORT_INVALID if junit_report else _READS_REPORT_INVALID
        raise StoreError(f"{code}: {error}") from error


def _shown_names(names: Sequence[str]) -> str:
    shown = ", ".join(shown_name(name) for name in names[:10])
    return shown if len(names) <= 10 else f"{shown}, and {len(names) - 10} more"


def _collect_reads(
    paths: frozenset[bytes], project: GitProject, *, directory: str, store_root: str,
) -> bytes:
    """Encode the reads report and name the untracked files, which it only counts."""
    reads = classify_reads(paths, project, directory=directory, store_root=store_root)
    data = encode_reads_report(
        hash_tracked_reads(reads, project), max_bytes=DEFAULT_MAX_ARTIFACT_BYTES,
    )
    if reads.untracked:
        print(
            f"vouch-mk2: {len(reads.untracked)} listed file(s) untracked by Git, counted but "
            f"not named in the store: {_shown_names(reads.untracked)}",
            file=sys.stderr,
        )
    return data


def _record_evidence_handler(namespace: argparse.Namespace) -> int:
    command_argv = cast(list[str], namespace.command_argv)
    junit_report = cast(bool, namespace.junit_report)
    reads_report = cast(bool, namespace.reads_report)
    if junit_report and count_token(command_argv, JUNIT_TOKEN) != 1:
        print(
            "vouch-mk2: evidence.test-report-invalid: --junit-report requires "
            "exactly one {junit} token in the child argv",
            file=sys.stderr,
        )
        return 2
    if reads_report and count_token(command_argv, READS_TOKEN) != 1:
        print(
            f"vouch-mk2: {_READS_REPORT_INVALID}: --reads-report requires "
            "exactly one {reads} token in the child argv",
            file=sys.stderr,
        )
        return 2
    if not command_argv:
        print("vouch-mk2: record-evidence requires -- <argv...>", file=sys.stderr)
        return 2
    redacted_positions = cast(list[int], namespace.redact_arg)
    if (
        len(set(redacted_positions)) != len(redacted_positions)
        or any(
            position <= 0 or position >= len(command_argv)
            for position in redacted_positions
        )
    ):
        print(
            "vouch-mk2: evidence.redaction-invalid: --redact-arg positions "
            "must be unique and select an existing child argument after argv[0]",
            file=sys.stderr,
        )
        return 2
    stored_argv = list(command_argv)
    for position in redacted_positions:
        stored_argv[position] = "<redacted>"
    stored_command_line = shlex.join(stored_argv)
    if not valid_command_line(stored_command_line):
        print(
            "vouch-mk2: evidence.command-line-invalid: stored command descriptor "
            "must contain 1..4096 printable characters",
            file=sys.stderr,
        )
        return 2
    if _secret_looking_command(command_argv):
        if redacted_positions:
            print(
                "vouch-mk2: warning: command line looks secret-bearing; explicitly "
                "selected values will be stored as <redacted>, while unselected "
                "arguments remain verbatim in the immutable evidence object",
                file=sys.stderr,
            )
        else:
            print(
                "vouch-mk2: warning: command line looks secret-bearing; it will be "
                "stored verbatim in an immutable evidence object",
                file=sys.stderr,
            )
    kind = EvidenceKind(namespace.kind)
    collects_report = junit_report or reads_report
    project: GitProject | None = None
    directory = ""
    try:
        if reads_report:
            with _refused_as(_READS_REPORT_INVALID):
                directory = os.getcwd()
                project = open_git_project(namespace.project)
        # Report runs capture read-only; reportless runs capture under the writer lock,
        # as before this unit. Housekeeping is deferred so that pre-launch policy
        # refusals leave every store file but the lock untouched; a policy-free
        # reportless run sweeps under the lock before launching, as it did at open.
        with Store.open(
            namespace.root, read_only=collects_report, sweep_orphans=False,
        ) as store:
            with (nullcontext() if collects_report else store.write_locked()):
                snapshot = store.read_snapshot()
                requested_unit = cast(UnitRef, namespace.unit)
                resolved = snapshot.unit_ref(requested_unit)
                capture = _EvidenceCapture(
                    unit=requested_unit if resolved is None else resolved.ref(),
                    test_set_digest=(
                        "" if resolved is None else resolved.acceptance_test_set_digest
                    ),
                    enforce_current=(
                        resolved is not None
                        and resolved.status is not UnitStatus.SUPERSEDED
                        and resolved.status is not UnitStatus.SPECIFIED
                        and bool(resolved.acceptance_pack_version)
                    ),
                    policy=read_evidence_policy(
                        store, "" if resolved is None else resolved.acceptance_pack_digest,
                    ),
                )
                policy = capture.policy
                if policy is not None:
                    if policy.command and tuple(command_argv) != policy.command:
                        raise StoreError(
                            "evidence.command-not-bound: child argv differs from the bound command"
                        )
                    if policy.command and redacted_positions:
                        raise StoreError(
                            "evidence.redaction-refused: a bound command cannot be redacted"
                        )
                    if requires_report(policy, kind) and not junit_report:
                        raise StoreError(f"{REPORT_REQUIRED.code}: {REPORT_REQUIRED.detail}")
                    if requires_reads_report(policy) and not reads_report:
                        raise StoreError(
                            f"{READS_REPORT_REQUIRED.code}: {READS_REPORT_REQUIRED.detail}"
                        )
                if not collects_report:
                    store.sweep_locked_orphans()
        returncode, report_data, listed_paths = _run_evidence_child(
            command_argv, json_output=namespace.json_output, junit_report=junit_report,
            reads_report=reads_report,
        )
        reads_data = None
        if listed_paths is not None and project is not None:
            # The command may have renamed the directory it ran in, removed it or hidden it.
            with suppress(OSError):
                directory = os.getcwd()
            with _refused_as(_READS_REPORT_INVALID):
                reads_data = _collect_reads(
                    listed_paths, project, directory=directory, store_root=namespace.root,
                )
    except StoreError as error:
        print(f"vouch-mk2: {error}", file=sys.stderr)
        return 2
    if returncode < 0:
        print(
            "vouch-mk2: record-evidence refused: child produced no verdict "
            f"(terminated by signal {-returncode})",
            file=sys.stderr,
        )
        return 2
    outcome = (
        EvidenceOutcome.TESTS_PASSED
        if returncode == 0
        else EvidenceOutcome.TESTS_FAILED
    )
    unit = capture.unit
    try:
        with Store.open(namespace.root, sweep_orphans=policy is None) as store:
            with store.write_locked():
                snapshot = store.read_snapshot()
                head = snapshot.evidence_head_ref(unit)
                sequence = 1 if head is None else head.head_sequence + 1
                parent = "GENESIS" if head is None else head.head
                event = EvidenceEvent(
                    unit=unit,
                    sequence=sequence,
                    parent=parent,
                    kind=kind,
                    command_line=stored_command_line,
                    outcome=outcome,
                    recorded_at=datetime.datetime.now(datetime.UTC).isoformat(
                        timespec="seconds"
                    ),
                    pack_digest=capture.test_set_digest,
                    evidence_format=(
                        READS_REPORT_EVIDENCE_FORMAT if reads_data is not None
                        else TEST_REPORT_EVIDENCE_FORMAT if report_data is not None
                        else 2
                    ),
                    test_report=(
                        "" if report_data is None else digest_of(ArtifactKind.TEST_REPORT, report_data)
                    ),
                    reads_report=(
                        "" if reads_data is None else digest_of(ArtifactKind.READS_REPORT, reads_data)
                    ),
                )
                if policy is not None:
                    current = snapshot.unit_ref(unit)
                    # If the binding moved, the library writer reports that
                    # refusal without comparing this run to the replacement pack.
                    if (
                        policy.reports_required
                        and kind in {EvidenceKind.RED, EvidenceKind.GREEN}
                        and current is not None
                        and current.status not in {UnitStatus.SUPERSEDED, UnitStatus.SPECIFIED}
                        and current.acceptance_test_set_digest == capture.test_set_digest
                    ):
                        assert report_data is not None
                        comparison = (
                            read_comparison_red_report(store, head, capture.test_set_digest)
                            if kind is EvidenceKind.GREEN else None
                        )
                        violation = report_policy_violation(kind, decode_test_report(report_data), comparison)
                        if violation is not None:
                            raise StoreError(f"{violation.code}: {violation.detail}")
                    store.sweep_locked_orphans()
                report_options: dict[str, bytes] = {}
                if report_data is not None:
                    report_options["test_report_data"] = report_data
                if reads_data is not None:
                    report_options["reads_report_data"] = reads_data
                digest = record_evidence(
                    store,
                    event,
                    actor=namespace.actor,
                    run_id=ci_run_id(),
                    captured_pack_digest=(
                        capture.test_set_digest if capture.enforce_current else None
                    ),
                    **report_options,
                )
                revision = store.read_snapshot().revision
    except RefusedError as error:
        return _present_refusal(namespace.json_output, error)
    except StoreError as error:
        print(f"vouch-mk2: {error}", file=sys.stderr)
        return 2
    recorded = EvidenceRecorded(event=event, event_digest=digest)
    if namespace.json_output:
        _present_accepted_json(revision, (recorded,))
    else:
        print(
            f"[evidence] recorded {kind.value} #{sequence} for "
            f"{unit.label()}: {digest[:16]}"
        )
    return 0


def _run_formal_command(
    root: str,
    *,
    record: bool,
    json_output: bool = False,
    actor: str | None = None,
) -> int:
    run = run_formal()
    if not json_output:
        _present_formal(run)
    if not passed(run):
        return 1
    if not record:
        return 0
    try:
        with Store.open(root) as store:
            with store.write_locked():
                digest = record_formal_certificate(
                    store,
                    run,
                    actor=default_actor() if actor is None else actor,
                    run_id=ci_run_id(),
                )
                revision = store.read_snapshot().revision
    except RefusedError as error:
        return _present_refusal(json_output, error)
    except StoreError as error:
        print(f"vouch-mk2: {error}", file=sys.stderr)
        return 2
    if json_output:
        event = FormalCertificateRecorded(certificate_digest=digest)
        _present_accepted_json(revision, (event,))
    else:
        print(f"formal certificate: {digest}")
    return 0


def _record_formal_certificate_handler(namespace: argparse.Namespace) -> int:
    return _run_formal_command(
        namespace.root,
        record=True,
        json_output=namespace.json_output,
        actor=namespace.actor,
    )


def _merge_handler(namespace: argparse.Namespace) -> int:
    try:
        result = merge_store_roots(
            namespace.root,
            namespace.other,
            actor=namespace.actor,
            run_id=ci_run_id(),
        )
    except StoreError as error:
        print(f"vouch-mk2: {error}", file=sys.stderr)
        return 2
    if isinstance(result, Refused):
        return _present_refusal(namespace.json_output, result)
    if namespace.json_output:
        print(
            json.dumps(
                {
                    "accepted": True,
                    "mode": result.mode,
                    "replayed_records": result.replayed_records,
                    "skipped_records": result.skipped_records,
                    "revision": result.snapshot.revision,
                    **(
                        {"incorporated_batches": result.incorporated_batches}
                        if result.incorporated_batches else {}
                    ),
                },
                sort_keys=True,
            )
        )
    else:
        print(
            f"merge: {result.mode}; revision {result.snapshot.revision}; "
            f"replayed {result.replayed_records} source record(s)"
            + (
                f"; skipped {result.skipped_records} redundant open-in-CI clear(s)"
                if result.skipped_records else ""
            )
            + (
                f"; skipped {result.incorporated_batches} already-incorporated batch(es)"
                if result.incorporated_batches else ""
            )
        )
    return 0


def _check_merge_state_format(store: Store) -> int:
    state_format = decode_raw_document(store.read_state_bytes()).get("state_format", 0)
    if type(state_format) is not int:
        raise DecodeError("state_format: expected integer")
    return state_format


def _copy_check_merge_file(entry: os.DirEntry[str], destination: str) -> None:
    if stat.S_ISFIFO(entry.stat().st_mode):
        raise shutil.SpecialFileError(f"`{entry.path}` is a named pipe")
    with open(entry.path, "rb") as source:
        fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        with os.fdopen(fd, "wb") as target:
            os.fchmod(fd, 0o644)
            shutil.copyfileobj(source, target)


def _copy_check_merge_store(source: str, destination: str) -> None:
    with os.scandir(source) as scan:
        entries = list(scan)
    os.mkdir(destination, 0o700)
    os.chmod(destination, 0o700, follow_symlinks=False)
    errors: list[tuple[str, str, str]] = []
    for entry in entries:
        target = os.path.join(destination, entry.name)
        try:
            if entry.is_symlink():
                os.symlink(os.readlink(entry.path), target)
                shutil.copystat(entry.path, target, follow_symlinks=False)
            elif entry.is_dir():
                _copy_check_merge_store(entry.path, target)
            else:
                _copy_check_merge_file(entry, target)
        except shutil.Error as error:
            errors.extend(error.args[0])
        except OSError as error:
            errors.append((entry.path, target, str(error)))
    try:
        info = os.stat(source)
        # Writable opens use the objects directory's mtime to decide whether to sweep.
        os.utime(destination, ns=(info.st_atime_ns, info.st_mtime_ns))
    except OSError as error:
        errors.append((source, destination, str(error)))
    if errors:
        raise shutil.Error(errors)


def _present_check_merge(
    message: str, upgrades: Sequence[str], details: Iterable[str] = (), *, passed: bool = False,
) -> int:
    print(f"{'PASS' if passed else 'FAIL'} check-merge: {message}")
    for line in upgrades:
        print(line)
    for detail in details:
        print(f"  {detail}")
    return 0 if passed else 1


def _check_merge_handler(namespace: _Arguments) -> int:
    inputs = {"BASE": namespace.base, "HEAD": namespace.head}
    roots = (*inputs.values(), namespace.merged)
    upgrades: list[str] = []
    try:
        for root in roots:
            try:
                os.lstat(os.path.join(root, "state.json"))
            except (FileNotFoundError, NotADirectoryError):
                print(f"vouch-mk2: {root!r} has no state.json", file=sys.stderr)
                return 2

        older_inputs: dict[str, int] = {}
        for side, root in inputs.items():
            with Store.open(root, read_only=True) as store:
                state_format = _check_merge_state_format(store)
            if state_format < 4:
                raise StoreError(f"{side} is at format {state_format}, from before the event log")
            if state_format < CURRENT_STATE_FORMAT:
                older_inputs[side] = state_format

        # Resolve the parent before tempfile can probe an input store for writability.
        configured_temp = (
            tempfile.tempdir or os.getenv("TMPDIR") or os.getenv("TEMP") or os.getenv("TMP")
        )
        temp_parent = os.path.realpath(os.fsdecode(configured_temp or "/tmp"))
        # Compare filesystem identities, not spellings: on a case-insensitive volume an input
        # can be reached under another spelling of an ancestor of the temporary directory.
        root_stats = [(root, os.stat(root)) for root in map(os.path.realpath, roots)]
        ancestor = temp_parent
        while True:
            ancestor_stat = os.stat(ancestor)
            for root, root_stat in root_stats:
                if os.path.samestat(ancestor_stat, root_stat):
                    raise StoreError(
                        f"temporary directory {temp_parent!r} is inside store {root!r}"
                    )
            parent = os.path.dirname(ancestor)
            if parent == ancestor:
                break
            ancestor = parent

        with tempfile.TemporaryDirectory(prefix="vouch-check-merge-", dir=temp_parent) as scratch:
            os.chmod(scratch, 0o700, follow_symlinks=False)
            for side, state_format in older_inputs.items():
                copy = os.path.join(scratch, side.lower())
                _copy_check_merge_store(inputs[side], copy)
                with Store.open(copy) as store:
                    if _check_merge_state_format(store) != state_format:
                        raise StoreError(f"{side} state format changed while making a private copy")
                    upgrade_store(store, dry_run=False, published_once={})
                upgrades.append(
                    f"  upgraded a private copy of {side} from format {state_format} "
                    f"to {CURRENT_STATE_FORMAT}"
                )
                inputs[side] = copy

            with (
                Store.open(inputs["BASE"], read_only=True) as base,
                Store.open(inputs["HEAD"], read_only=True) as head,
                Store.open(namespace.merged, read_only=True) as merged,
            ):
                read_verified_snapshot(base, "base")
                read_verified_snapshot(head, "head")
                merged_format = _check_merge_state_format(merged)
                if merged_format < CURRENT_STATE_FORMAT:
                    raise StoreError(f"MERGED is at format {merged_format}. Run `vouch-mk2 upgrade`.")
                merged_snapshot = read_verified_snapshot(merged, "merged")

            base_copy = os.path.join(scratch, "base")
            if "BASE" not in older_inputs:
                _copy_check_merge_store(inputs["BASE"], base_copy)
            result = merge_store_roots(base_copy, inputs["HEAD"], actor="check-merge", run_id="")
            if isinstance(result, Refused):
                return _present_check_merge(
                    "replay refused", upgrades,
                    (f"{violation.code}: {violation.detail}" for violation in result.violations),
                )
            with Store.open(base_copy, read_only=True) as replayed:
                replayed_snapshot = replayed.read_snapshot()
    except (OSError, StoreError) as error:
        return _present_check_merge(str(error), upgrades)

    differences = merge_snapshot_differences(replayed_snapshot, merged_snapshot)
    if differences:
        return _present_check_merge("replay differs from MERGED", upgrades, differences)
    return _present_check_merge(f"replay matches MERGED ({result.mode})", upgrades, passed=True)


def _merge_git_stages_handler(namespace: argparse.Namespace) -> int:
    try:
        result = merge_git_stages(namespace.root, actor=namespace.actor)
    except StoreError as error:
        print(f"vouch-mk2: {error}", file=sys.stderr)
        return 2
    if isinstance(result, Refused):
        return _present_refusal(False, result)
    print(
        f"merge-git-stages: {result.mode}; revision {result.snapshot.revision}; "
        f"replayed {result.replayed_records} source record(s)"
        + (
            f"; skipped {result.skipped_records} redundant open-in-CI clear(s)"
            if result.skipped_records else ""
        )
        + (
            f"; skipped {result.incorporated_batches} already-incorporated batch(es)"
            if result.incorporated_batches else ""
        )
    )
    next_step = shlex.join(("git", "add", "--", namespace.root))
    print(f"review the resolved store, then run: {next_step}")
    return 0


LIFECYCLE_VERBS: dict[str, _LifecycleHandler] = {
    verb: (
        _record_evidence_handler
        if command_type is command_module.RecordEvidence
        else _record_formal_certificate_handler
        if command_type is command_module.RecordFormalCertificate
        else _make_pack_binding_handler(command_type)
        if command_type in {
            command_module.FreezeAcceptance,
            command_module.BindPack,
            command_module.RebindPack,
        }
        else _make_lifecycle_handler(command_type)
    )
    for verb, command_type in _LIFECYCLE_COMMANDS.items()
}


_SUBJECT_FIELDS = {
    "unit": "name",
    "deviation": "deviation_id",
    "release": "release_id",
    "evidence": "unit_name",
}


@dataclasses.dataclass(frozen=True, slots=True)
class _Invocation:
    argv: tuple[str, ...]
    placeholders: tuple[str, ...]
    placeholder_indexes: frozenset[int]


# Fields whose specialized parser replaces the reflected flag with a different
# required CLI input. Kept next to the renderer so a new special case cannot
# drift silently: tests/test_lifecycle_cli_regressions.py parses every rendered
# invocation with the real parser.
_SPECIALIZED_REQUIRED: dict[tuple[str, str], tuple[tuple[str, str], ...]] = {
    ("bind-pack", "pack_digest"): (("--pack-file", "<PACK_FILE>"),),
    ("rebind-pack", "pack_digest"): (("--pack-file", "<PACK_FILE>"),),
}


def _required_field_arguments(
    field: dataclasses.Field[object], annotation: object, command: str = ""
) -> tuple[tuple[str, str], ...]:
    specialized = _SPECIALIZED_REQUIRED.get((command, field.name))
    if specialized is not None:
        return specialized
    if annotation is LaunchCriteria:
        return (
            ("--launch-criteria", "<LAUNCH_CRITERIA>"),
            ("--verification-window", "<VERIFICATION_WINDOW>"),
            ("--rollback-trigger", "<ROLLBACK_TRIGGER>"),
            ("--go-no-go-authority", "<GO_NO_GO_AUTHORITY>"),
        )
    return (
        (
            "--" + field.name.replace("_", "-"),
            f"<{field.name.upper()}>",
        ),
    )


def _structured_invocation(
    action: NextAction, root: str, program_name: str = "vouch-mk2"
) -> _Invocation:
    command_type = _LIFECYCLE_COMMANDS.get(action.command)
    if command_type is None:
        raise ValueError(f"next action names unknown command {action.command!r}")
    subject_field = _SUBJECT_FIELDS.get(action.subject_kind)
    if subject_field is None:
        raise ValueError(
            f"next action has unknown subject kind {action.subject_kind!r}"
        )
    fields = dataclasses.fields(command_type)
    if subject_field not in {field.name for field in fields}:
        raise ValueError(
            f"next action subject {action.subject_kind!r} does not bind "
            f"{action.command!r}"
        )

    subject_flag = "--" + subject_field.replace("_", "-")
    argv = [
        program_name,
        action.command,
        "--root",
        root,
        subject_flag,
        action.subject_id,
    ]
    if action.subject_kind == "evidence":
        ref = _unit_ref(action.subject_id)
        argv[-1] = ref.name
        argv.extend(("--unit-version", ref.version))
    placeholders: list[str] = []
    placeholder_indexes: set[int] = set()
    annotations = get_type_hints(command_type)
    for field in fields:
        required = (
            field.default is dataclasses.MISSING
            and field.default_factory is dataclasses.MISSING
        )
        if field.name == subject_field or not required:
            continue
        for flag, placeholder in _required_field_arguments(
            field, annotations[field.name], action.command
        ):
            argv.extend((flag, placeholder))
            placeholders.append(flag)
            placeholder_indexes.add(len(argv) - 1)
    return _Invocation(
        argv=tuple(argv),
        placeholders=tuple(placeholders),
        placeholder_indexes=frozenset(placeholder_indexes),
    )


def invocation_for(
    action: NextAction, root: str, program_name: str = "vouch-mk2"
) -> str:
    """Render one complete, shell-safe next-action invocation."""
    invocation = _structured_invocation(action, root, program_name)
    command = " ".join(
        token if index in invocation.placeholder_indexes else shlex.quote(token)
        for index, token in enumerate(invocation.argv)
    )
    return f"{command}  # {action.reason}"


def _next_action_object(
    action: NextAction, root: str, program_name: str = "vouch-mk2"
) -> dict[str, object]:
    invocation = _structured_invocation(action, root, program_name)
    return {
        "command": action.command,
        "subject_kind": action.subject_kind,
        "subject_id": action.subject_id,
        "reason": action.reason,
        "argv": list(invocation.argv),
        "placeholders": list(invocation.placeholders),
    }


def _bundle_inventory_handler(namespace: argparse.Namespace) -> int:
    from vouch_mk2.store import ArtifactKind, encode_bundle_inventory

    try:
        inventory = build_inventory(
            namespace.tree, tuple(cast(list[str], namespace.exclude))
        )
        data = encode_bundle_inventory(inventory)
        with Store.open(namespace.root) as store:
            with store.write_locked():
                digest = store.put_object(ArtifactKind.BUNDLE_INVENTORY, data)
    except StoreError as error:
        print(f"vouch-mk2: {error}", file=sys.stderr)
        return 2
    if namespace.json_output:
        print(
            json.dumps(
                {"accepted": True, "inventory_digest": digest},
                sort_keys=True,
            )
        )
    else:
        print(f"bundle inventory {digest}")
    return 0


def _format_counts(rows: tuple[tuple[str, int], ...]) -> str:
    return ",".join(f"{status}={count}" for status, count in rows)


def _effect_unit_name(unit: Unit) -> str:
    return unit.name


def _reads_lines(reads: ReadsComparison) -> list[str]:
    unbound = reads["unbound"]

    def counted(items: list[UnboundRead], what: str) -> list[str]:
        if not items:
            return []
        test_side = [item["path"] for item in items if item["test_side"]]
        suffix = f" (test side: {_shown_names(test_side)})" if test_side else ""
        return [f"{len(items)} unbound {what}{suffix}"]

    removed = [item for item in unbound if item["since_red"] == "removed"]
    lines = [
        f"{reads['listed']} listed by GREEN's report, "
        f"{len(unbound) - len(removed)} bound by no active pack"
    ]
    if not reads["compared_with_red"]:
        lines.append("RED has no reads report to compare with")
    changed = [item for item in unbound if item["since_red"] == "changed"]
    added = [item for item in unbound if item["since_red"] == "added"]
    lines += counted(changed, "changed since RED's report")
    lines += counted(added, "only in GREEN's report")
    lines += counted(removed, "only in RED's report")
    if untracked := reads["unlisted"]["untracked"]:
        lines.append(f"{untracked} untracked by Git, counted but not named")
    return lines


def _show_evidence(root: str, json_output: bool, unit_ref: UnitRef | None) -> int:
    try:
        with Store.open(root, read_only=True) as store:
            view = read_evidence_view(store, store.read_snapshot(), unit_ref=unit_ref)
    except StoreError as error:
        print(f"vouch-mk2: {error}", file=sys.stderr)
        return 2
    units = view["units"]
    if unit_ref is not None and not units:
        print(f"vouch-mk2: unknown unit {unit_ref.label()!r}", file=sys.stderr)
        return 2
    if json_output:
        print(json.dumps(view, sort_keys=True))
    else:
        for unit in units:
            test_set = unit["current_test_set"] or "-"
            current_green = str(unit["current_pack_green"]).lower()
            print(
                f"{unit['unit']} ({unit['status']}): "
                f"current_test_set={test_set} current_pack_green={current_green}"
            )
            if unit["chain_error"]:
                print(f"  chain_error: {unit['chain_error']}")
            for record in unit["records"]:
                mark = f" counts={record['counts']}" if record["counts"] else ""
                print(
                    f"  {record['sequence']} {record['kind']}{mark}  {record['command']}  "
                    f"[{record['outcome']} "
                    f"test_set={record['test_set'] or '-'} "
                    f"recorded_at={record['recorded_at']!r} digest={record['digest']}]"
                )
            comparison = unit["test_comparison"]
            if comparison is not None:
                print(f"  tests: {comparison['relation']}")
            if unit["reads"] is not None:
                for line in _reads_lines(unit["reads"]):
                    print(f"  reads: {line}")
            for note in unit["notes"]:
                print(f"  {note}")
    return 1 if any(unit["chain_error"] for unit in units) else 0


def _show_effects(root: str, json_output: bool) -> int:
    from vouch_mk2.core import ActionEffect, ObservationEffect
    from vouch_mk2.store import ArtifactKind, decode_pack_inventory
    from vouch_mk2.store.codec import effects_objects
    from typing import assert_never

    rows: list[dict[str, object]] = []
    lines: list[str] = []
    try:
        with Store.open(root, read_only=True) as store:
            snapshot = store.read_snapshot()
            for unit in sorted(snapshot.units, key=_effect_unit_name):
                if unit.status is UnitStatus.SUPERSEDED:
                    continue
                declaration = "no-pack"
                effects = None
                text = "no pack bound, effects not declared"
                if unit.acceptance_pack_digest:
                    try:
                        inventory = decode_pack_inventory(
                            store.get_object(
                                ArtifactKind.ACCEPTANCE_PACK, unit.acceptance_pack_digest,
                            )
                        )
                    except StoreError:
                        declaration = "unavailable"
                        text = "pack inventory unavailable"
                    else:
                        if inventory.effects is None:
                            declaration = "not-declared"
                            text = "effects not declared"
                        else:
                            declaration = "declared"
                            effects = effects_objects(inventory.effects)
                            descriptions: list[str] = []
                            for effect in inventory.effects:
                                match effect:
                                    case ActionEffect():
                                        descriptions.append(
                                            f"action {effect.name} (system: {effect.system}; "
                                            f"declared outcome: {effect.outcome.value})"
                                        )
                                    case ObservationEffect():
                                        descriptions.append(
                                            f"observation {effect.name} (source: {effect.source}; "
                                            f"captures: {effect.capture})"
                                        )
                                    case _:
                                        assert_never(effect)
                            text = (
                                " | ".join(descriptions) if descriptions else "declares no effects"
                            )
                rows.append({
                    "unit": unit.ref().label(), "declaration": declaration, "effects": effects,
                })
                # Preserve one line per unit even when a disclosure contains newlines.
                lines.append(
                    f"{unit.ref().label()}: {text}".replace("\r", "\\r").replace("\n", "\\n")
                )
    except StoreError as error:
        print(f"vouch-mk2: {error}", file=sys.stderr)
        return 2
    if json_output:
        print(json.dumps(
            {"effects_required": snapshot.effects_required, "units": rows}, sort_keys=True,
        ))
    else:
        for line in lines:
            print(line)
    return 0


def _status_object(facts: object) -> dict[str, object]:
    from vouch_mk2.projections import StatusFacts

    if not isinstance(facts, StatusFacts):
        raise TypeError("status projection returned an unexpected value")
    return {
        "unit_counts": dict(facts.unit_counts),
        "deviation_counts": dict(facts.deviation_counts),
        "release_counts": dict(facts.release_counts),
        "evidence_chains": facts.evidence_chains,
        "anchored_current": facts.anchored_current,
        "anchor_run_claims": [list(row) for row in facts.anchor_run_claims],
        "anchor_mode": facts.anchor_mode,
        "tier": facts.tier,
        "ci_policy": facts.ci_policy,
        "effects_required": facts.effects_required,
        "ci_exceptions": [list(row) for row in facts.ci_exceptions],
        "formal_certificate_recorded": facts.formal_certificate_recorded,
        "next_action_count": facts.next_action_count,
        "unbound_pack_units": list(facts.unbound_pack_units),
        "late_bound_pack_units": list(facts.late_bound_pack_units),
        "rebound_pack_units": list(facts.rebound_pack_units),
        "pack_rebounds": list(facts.pack_rebounds),
    }


def _present_upgrade(result: UpgradeResult, *, dry_run: bool) -> None:
    prefix = "dry-run: " if dry_run else ""
    if not result.steps:
        suffix = "" if dry_run else "; projections regenerated"
        print(f"{prefix}already at format {CURRENT_STATE_FORMAT}{suffix}")
    else:
        for from_format, to_format in result.steps:
            print(f"{prefix}{from_format} -> {to_format}")
        for ref, was_published in result.assertions:
            assertion = "was-published" if was_published else "never-published"
            print(f"{prefix}assert {assertion} {ref}")
        print(f"{prefix}state format: {CURRENT_STATE_FORMAT}")
    action = "would rebuild" if dry_run else "rebuilt"
    print(
        f"{prefix}{action} {result.evidence_head_summaries_rebuilt} "
        "evidence-head summaries"
    )
    print(f"{prefix}version-1 merge markers: {result.version_1_merge_markers}")
    if dry_run:
        print("dry-run: no changes written")


def _expected_lock_digest(spec: str) -> str | None:
    """Resolve ``--expect``: a literal 64-hex digest, or ``@PATH`` naming a
    config.json whose ``lock_digest`` is read (strictly: object, string, 64-hex)."""
    if spec.startswith("@"):
        payload = read_regular_nofollow(spec[1:], "lock config")
        if payload is None:
            return None
        try:
            decoded: object = json.loads(payload)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None
        if not isinstance(decoded, dict):
            return None
        value = decoded.get("lock_digest")
        spec = value if isinstance(value, str) else ""
    if len(spec) == 64 and all(c in "0123456789abcdef" for c in spec):
        return spec
    return None


def main(argv: Sequence[str] | None = None) -> int:
    process_invocation = argv is None
    arguments = list(sys.argv[1:] if process_invocation else argv)
    program_name = (
        os.path.basename(sys.argv[0]) or "vouch-mk2"
        if process_invocation
        else "vouch-mk2"
    )
    parser = _parser(program_name)
    evidence_argv: list[str] | None = None
    if (
        arguments
        and arguments[0] == command_module.RecordEvidence.ir_command
    ):
        try:
            separator = arguments.index("--")
        except ValueError:
            evidence_argv = []
        else:
            lifecycle_arguments = arguments[:separator]
            child_arguments = arguments[separator + 1 :]
            arguments = lifecycle_arguments
            if "--help" not in lifecycle_arguments:
                evidence_argv = child_arguments
    namespace = _Arguments(
        command="",
        root=".",
        json_output=False,
        ci=False,
        pending_anchor_ok=False,
        record=False,
        target=None,
        output="",
        project="",
        pack_file=[],
        pack_test_file=[],
        reason="",
        lock_path=None,
        test_job=[],
        edit_target=None,
        ledger="",
        anchor_mode=None,
        config=None,
        drop_qualified=False,
        approve=False,
        dry_run=False,
        was_published=[],
        never_published=[],
        command_argv=[],
        redact_arg=[],
        junit_report=False,
        reads_report=False,
        tree="",
        exclude=[],
        tier=Tier.LIGHTWEIGHT.value,
        actor=default_actor(),
        other="",
        evidence_unit=None,
    )
    parsed = parser.parse_args(arguments, namespace=namespace)
    if not isinstance(parsed, _Arguments):
        raise TypeError("argparse returned an unexpected namespace type")
    if evidence_argv is not None:
        if not evidence_argv and not parsed.junit_report and not parsed.reads_report:
            parser.error("record-evidence requires -- <argv...>")
        parsed.command_argv = evidence_argv

    if parsed.command == "merge":
        return _merge_handler(parsed)
    if parsed.command == "check-merge":
        return _check_merge_handler(parsed)
    if parsed.command == "merge-git-stages":
        return _merge_git_stages_handler(parsed)

    lifecycle_handler = LIFECYCLE_VERBS.get(parsed.command)
    if lifecycle_handler is not None:
        return lifecycle_handler(parsed)

    if parsed.command == "bundle-inventory":
        return _bundle_inventory_handler(parsed)

    if parsed.command == "build-lock":
        try:
            source_root = os.path.dirname(os.path.dirname(__file__))
            payload = build_lock(source_root)
            write_atomic_with_parents(
                parsed.output, payload, 0o755, "vouch.lock"
            )
        except (OSError, StoreError) as error:
            print(f"vouch-mk2: {error}", file=sys.stderr)
            return 2
        print(f"vouch.lock {lock_digest(payload)}")
        return 0

    if parsed.command == "self-check":
        try:
            payload = running_lock_bytes()
        except StoreError as error:
            print(f"vouch-mk2: {error}", file=sys.stderr)
            return 2
        if payload is None:
            print("not running from a lock")
            return 1
        actual = lock_digest(payload)
        print(actual)
        if parsed.expect is None:
            return 0
        expected = _expected_lock_digest(parsed.expect)
        if expected is None:
            print("vouch-mk2: --expect must be a 64-hex digest or @config.json", file=sys.stderr)
            return 2
        if actual != expected:
            print(f"vouch-mk2: lock digest mismatch: expected {expected}", file=sys.stderr)
            return 1
        return 0

    if parsed.command == "refresh-workflow":
        try:
            refresh_workflow(parsed.project)
        except (OSError, StoreError) as error:
            print(f"vouch-mk2: {error}", file=sys.stderr)
            return 2
        return 0

    if parsed.command == "init":
        try:
            if parsed.lock_path is not None:
                payload = read_regular_nofollow(parsed.lock_path, "lock input")
                if payload is None:
                    raise InitError(f"{parsed.lock_path}: lock input does not exist")
            else:
                payload = running_lock_bytes()
                if payload is None:
                    source_root = os.path.dirname(os.path.dirname(__file__))
                    payload = build_lock(source_root)
            # Validate caller job ids before initialization; the ids belong in
            # the adopter's existing workflow and never in the generated file.
            generated_workflow(tuple(parsed.test_job))
            report = init_project(
                parsed.project,
                payload,
                tier=Tier(parsed.tier),
                anchor_mode=(
                    AnchorMode.CI if parsed.test_job else AnchorMode.NONE
                ),
                actor=parsed.actor,
            )
        except InitIncompletePublication as error:
            print(f"vouch-mk2: {error}", file=sys.stderr)
            return 4
        except (InitError, StoreError) as error:
            print(f"vouch-mk2: {error}", file=sys.stderr)
            return 2
        for result in report:
            print(f"{result.status.value} {result.path}")
        if any(result.status is InitStatus.SUGGESTED for result in report):
            print(
                "Action required: review each .vouch-suggested file, replace "
                "the colliding project file if appropriate, then rerun init."
            )
            return 3
        if parsed.test_job:
            print("Add this job to the workflow that owns your project test jobs:")
            print("  vouch:")
            print(f"    needs: [{', '.join(parsed.test_job)}]")
            print(
                "    if: github.event_name == 'push' && github.ref == "
                "format('refs/heads/{0}', "
                "github.event.repository.default_branch)"
            )
            print("    uses: ./.github/workflows/vouch.yml")
            print("    with:")
            print("      anchoring: true")
            print("    permissions:")
            print("      contents: write")
        else:
            print(
                "Anchoring disabled: no --test-job gate was supplied; direct "
                "runs validate only."
            )
        print("Vouch requires Python 3.14+")
        return 0

    if parsed.command == "mcp":
        run_stdio(parsed.root)
        return 0

    if parsed.command == "hook":
        try:
            edit_target = parsed.edit_target
            if edit_target is None:
                edit_target = edit_target_from_json(sys.stdin.read())
            if not edit_target:
                print("vouch: no edit target; skipping")
                return 0
            print(hook_message(edit_target))
        except (HookError, StoreError, OSError) as error:
            print(f"vouch: hook error: {error}")
        return 0

    if parsed.command == "migrate":
        try:
            ledger_data = read_regular_nofollow(parsed.ledger, "0.6 ledger")
            if ledger_data is None:
                raise StoreError(f"{parsed.ledger}: 0.6 ledger does not exist")
            document = read_ledger(ledger_data)
            config_anchor: AnchorMode | None = None
            config_tier = None
            if parsed.config is not None:
                config_data = read_regular_nofollow(parsed.config, "0.6 config")
                if config_data is None:
                    raise StoreError(f"{parsed.config}: 0.6 config does not exist")
                config_anchor = _read_config_anchor(config_data)
                config_tier = _read_config_tier(config_data)
            if parsed.anchor_mode is not None:
                anchor_mode = AnchorMode(parsed.anchor_mode)
            elif config_anchor is not None:
                anchor_mode = config_anchor
            else:
                anchor_mode = AnchorMode.NONE
            plan = plan_migration(
                document,
                anchor_mode,
                config_tier=config_tier,
                drop_qualified=parsed.drop_qualified,
            )
            validation = validate_candidate(plan.candidate)
        except DecodeError as error:
            print(f"vouch-mk2: migration decode error: {error}", file=sys.stderr)
            return 1
        except StoreError as error:
            print(f"vouch-mk2: {error}", file=sys.stderr)
            return 2

        print(render_diff(plan, validation), end="")
        failed = any(row.verdict is Verdict.FAIL for row in validation)
        if plan.refusals:
            return 1
        if not parsed.approve:
            return 1 if failed else 0
        if parsed.target is None:
            print("vouch-mk2: migrate --approve requires --target", file=sys.stderr)
            return 2
        try:
            report_path = apply_migration(
                plan,
                parsed.target,
                None,
                actor=parsed.actor,
            )
        except MigrationRefused as error:
            print(f"vouch-mk2: {error}", file=sys.stderr)
            return 1
        except StoreError as error:
            print(f"vouch-mk2: {error}", file=sys.stderr)
            return 2
        print(report_path)
        return 1 if failed else 0

    if parsed.command == "formal":
        if parsed.record and not parsed.root:
            print("vouch-mk2: formal --record requires --root", file=sys.stderr)
            return 2
        return _run_formal_command(
            parsed.root,
            record=parsed.record,
            actor=parsed.actor,
        )

    if parsed.command == "upgrade":
        was_published = set(parsed.was_published)
        never_published = set(parsed.never_published)
        conflicts = sorted(was_published & never_published)
        if conflicts:
            parser.error(
                "conflicting --was-published and --never-published assertion(s): "
                + ", ".join(conflicts)
            )
        assertions = {
            **{ref: True for ref in was_published},
            **{ref: False for ref in never_published},
        }
        try:
            with Store.open(parsed.root, read_only=parsed.dry_run) as store:
                result = upgrade_store(
                    store,
                    dry_run=parsed.dry_run,
                    published_once=assertions,
                    actor=parsed.actor,
                    run_id=ci_run_id(),
                )
        except UpgradeRefused as error:
            print(
                f"vouch-mk2: upgrade refused: {error}; {error.operator_hint}",
                file=sys.stderr,
            )
            return 2
        except ProjectionRegenerationError as error:
            state_outcome = (
                f"state upgraded to format {CURRENT_STATE_FORMAT}"
                if error.state_upgraded
                else f"state already at format {CURRENT_STATE_FORMAT}"
            )
            print(
                f"vouch-mk2: {state_outcome}; projection regeneration failed: "
                f"{error.projection_error} — run 'vouch-mk2 generate'",
                file=sys.stderr,
            )
            return 2
        except Exception as error:
            print(f"vouch-mk2: upgrade failed: {error}", file=sys.stderr)
            return 2
        _present_upgrade(result, dry_run=parsed.dry_run)
        return 0

    if parsed.command == "generate":
        try:
            with Store.open(parsed.root) as store:
                data = emit_system_map(store)
                emit_context(store, None)
            _map, source_digest = decode_system_map(data)
        except StoreError as error:
            print(f"vouch-mk2: {error}", file=sys.stderr)
            return 2
        print(
            f"map.json and vouch-context.md written "
            f"(source state {source_digest})"
        )
        return 0

    if parsed.command == "emit-context":
        try:
            with Store.open(parsed.root) as store:
                written = emit_context(store, parsed.target)
        except StoreError as error:
            print(f"vouch-mk2: {error}", file=sys.stderr)
            return 2
        print(written)
        return 0

    if parsed.command == "show-effects":
        return _show_effects(parsed.root, parsed.json_output)

    if parsed.command == "show-evidence":
        return _show_evidence(parsed.root, parsed.json_output, parsed.evidence_unit)

    if parsed.command in ("next", "status"):
        try:
            with Store.open(parsed.root, read_only=True) as store:
                snapshot = store.read_snapshot()
        except StoreError as error:
            print(f"vouch-mk2: {error}", file=sys.stderr)
            return 2
        actions = next_actions(snapshot)
        if parsed.command == "next":
            if parsed.json_output:
                print(
                    json.dumps(
                        {
                            "actions": [
                                _next_action_object(
                                    action, parsed.root, program_name
                                )
                                for action in actions
                            ]
                        },
                        sort_keys=True,
                    )
                )
                return 0
            if not actions:
                print("no next actions")
            for action in actions:
                print(invocation_for(action, parsed.root, program_name))
            return 0
        facts = status_facts(snapshot, actions)
        if parsed.json_output:
            print(json.dumps(_status_object(facts), sort_keys=True))
            return 0
        print(f"unit_counts: {_format_counts(facts.unit_counts)}")
        print(f"deviation_counts: {_format_counts(facts.deviation_counts)}")
        print(f"release_counts: {_format_counts(facts.release_counts)}")
        print(f"evidence_chains: {facts.evidence_chains}")
        print(f"anchored_current: {facts.anchored_current}")
        for unit, run_id in facts.anchor_run_claims:
            safe_run_id = run_id.replace("\r", "\\r").replace("\n", "\\n")
            print(f"anchor: {unit} advanced by workflow run {safe_run_id}")
        print(f"anchor_mode: {facts.anchor_mode}")
        print(f"tier: {facts.tier}")
        print(f"ci_policy: {facts.ci_policy}")
        for name, reason in facts.ci_exceptions:
            print(f"ci_exception: {name} reason={reason}")
        recorded = "true" if facts.formal_certificate_recorded else "false"
        print(f"formal_certificate_recorded: {recorded}")
        print(f"next_action_count: {facts.next_action_count}")
        print(
            "unbound_pack_units: " + ",".join(facts.unbound_pack_units)
        )
        print(
            "late_bound_pack_units: " + ",".join(facts.late_bound_pack_units)
        )
        print(
            "rebound_pack_units: " + ",".join(facts.rebound_pack_units)
        )
        for rebound in facts.pack_rebounds:
            print("pack_rebound: " + rebound)
        return 0

    try:
        with Store.open(parsed.root, read_only=True) as store:
            snapshot = store.read_snapshot()
            project = parsed.project or None
            normalized_root = os.path.normpath(parsed.root)
            inferred_project = None
            if project is None and os.path.basename(normalized_root) == ".vouch":
                inferred_project = os.path.abspath(os.path.dirname(normalized_root))
            artifact_results = run_artifact_checks(
                store,
                snapshot,
                project=project,
                inferred_project=inferred_project,
            )
    except StoreError as error:
        print(f"vouch-mk2: {error}", file=sys.stderr)
        return 2

    report = run_checks(
        snapshot,
        artifact_results=artifact_results,
        ci=parsed.ci,
    )
    if parsed.json_output:
        _present_json(report)
    else:
        _present_text(report, tier=snapshot.tier, verbose=parsed.verbose)
    if report.composed() is Verdict.PASS:
        return 0
    if parsed.pending_anchor_ok and pending_anchor_is_only_unchecked(report):
        return 0
    return 1
