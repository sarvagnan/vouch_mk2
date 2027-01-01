"""Frozen acceptance pack for reads-report@1 (D-64, a candidate of vouch_mk2-inv).

`record-evidence --reads-report` gives the command a path through the `{reads}` token and stores
which Git-tracked project files the command's report lists, with their hashes after the run;
`show-evidence` compares those no active pack binds with RED's and names the test-side ones.
The child here is a script this file writes, so the listed paths are known independently. Every
test here fails before the change, except tests marked ``# guard:``. The implementer may not edit
this file.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import cast

import pytest

from vouch_mk2.bundle import bind_pack
from vouch_mk2.cli import main
from vouch_mk2.core import Accepted, decide
from vouch_mk2.core.commands import RecordEvidence
from vouch_mk2.core.model import EvidenceEvent, EvidenceKind, EvidenceOutcome, UnitRef
from vouch_mk2.mcp import serve
from vouch_mk2.store import (
    Store,
    StoreError,
    decode_event_record,
    decode_evidence_event,
    decode_pack_inventory,
    encode_event_record,
    encode_evidence_event,
    encode_pack_inventory,
)
from vouch_mk2.verify import record_evidence

ROOT = Path(__file__).resolve().parents[1]
INVALID = "evidence.reads-report-invalid"
REQUIRED = "evidence.reads-report-required"
HEX64 = re.compile(r"[0-9a-f]{64}")
BOUND = 64 * 1024 * 1024
ORPHAN = ".state-victim.tmp"
SECRET = b"PIN=4821\n"
NOTHING = {"ignored": 0, "outside": 0, "store": 0, "unreadable": 0, "untracked": 0}

Json = dict[str, object]

# What the code before this unit writes for a format-3 record, byte for byte.
FORMAT3_EVIDENCE = (
    b'{"command_line":"run \'{junit}\'","evidence_format":3,"kind":"red",'
    b'"outcome":"tests-failed","pack_digest":"' + b"a" * 64 + b'","parent":"GENESIS",'
    b'"recorded_at":"2027-01-01T00:00:00+00:00","sequence":1,"test_report":"' + b"b" * 64
    + b'","unit":{"name":"u","version":"v1"}}\n'
)
FORMAT3_EVENT = (
    b'{"actor":"t","event":"EvidenceRecorded","event_format":2,"pack_digest":"'
    + b"a" * 64 + b'","payload":{"event":' + FORMAT3_EVIDENCE[:-1] + b',"event_digest":"' + b"c" * 64 + b'"},'
    b'"prev":"GENESIS","recorded_at":"2027-01-01T00:00:00+00:00","revision":1,"run_id":""}\n'
)

# A pack inventory the code before this unit wrote, whose bound command repeats the token.
REPEATED_TOKEN_PACK = (
    b'{"entries":[{"path":"packs/u.evidence.json","role":"evidence","sha256":"'
    + b"a" * 64
    + b'","size":1},{"path":"tests/t.py","role":"test","sha256":"'
    + b"b" * 64
    + b'","size":1}],"evidence_policy":{"command":["run","{reads}","{reads}"],"evidence_'
      b'format":1},"pack_format":2}'
    + b'\n'
)

READER = r'''import json, os, signal, subprocess, sys
spec = json.loads(os.environ["VOUCH_TEST_SPEC"])
if spec.get("sentinel"):
    open(spec["sentinel"], "w").close()
print("child output on stdout")
for name in spec.get("unstage", []):
    subprocess.run(["git", "-C", spec["project"], "rm", "-q", "--cached", "-f", "--", name], check=True)
if spec.get("environment"):
    with open(spec["environment"], "w") as handle:
        json.dump({name: os.environ.get(name) for name in spec["names"]}, handle)
paths = {}
for argument in sys.argv[1:]:
    for name in ("reads", "junit"):
        if argument.startswith(f"--{name}="):
            paths[name] = argument.split("=", 1)[1]
if spec.get("argv"):
    with open(spec["argv"], "w") as handle:
        json.dump(sys.argv[1:], handle)
if spec.get("side"):
    with open(spec["side"], "w") as handle:
        json.dump({name: {
            "path": path,
            "exists_at_start": os.path.lexists(path),
            "parent_mode": os.stat(os.path.dirname(path)).st_mode & 0o777,
        } for name, path in paths.items()}, handle)
if "junit" in paths and spec.get("tests") is not None:
    with open(paths["junit"], "w") as handle:
        handle.write("<testsuite>" + "".join(
            f'<testcase classname="t" name="{name}">{"<failure/>" if failed else ""}</testcase>'
            for name, failed in spec["tests"]) + "</testsuite>")
mode = spec.get("mode", "write")
path = paths.get("reads")
if mode == "write":
    with open(path, "wb") as handle:
        for item in spec["reads"]:
            handle.write(os.fsencode(item) + b"\0")
elif mode == "raw":
    with open(path, "w") as handle:
        handle.write(spec["raw"])
elif mode == "many":
    with open(path, "wb") as handle:
        handle.write(b"".join(b"/n%d\0" % index for index in range(spec["count"])))
elif mode == "repeat":
    with open(path, "wb") as handle:
        handle.write(b"greeter.py\0" * spec["count"])
elif mode == "pad":
    with open(path, "wb") as handle:
        # One path repeated, well formed, exactly `size` bytes long.
        handle.write((b"a" * 1023 + b"\0") * (spec["size"] // 1024 - 1))
        handle.write(b"a" * (1023 + spec["size"] % 1024) + b"\0")
elif mode == "symlink":
    os.symlink(spec["target"], path)
elif mode == "fifo":
    os.mkfifo(path)
elif mode == "kill":
    with open(path, "wb") as handle:
        handle.write(b"greeter.py\0")
    sys.stdout.flush()
    os.kill(os.getpid(), signal.SIGKILL)
raise SystemExit(spec.get("exit", 0))
'''

FILES = {
    "greeter.py": "def greet():\n    return 'hi'\n",
    "pyproject.toml": "[tool.x]\n",
    "docs/guide.md": "guide\n",
    "packs/u.spec.md": "# u\n",
    "packs/u.effects.json": '{"effects_format": 1, "effects": []}\n',
    "tests/t.py": "def test_x():\n    assert True\n",
    "tests/conftest.py": "# conftest\n",
    "tests/data/golden.json": "{}\n",
    ".gitignore": ".env\nbuild/\n/.vouch/.lock\n",
}


def _run(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = main(list(argv))
        except SystemExit as error:
            code = error.code if isinstance(error.code, int) else 2
    return code, out.getvalue(), err.getvalue()


def _must(*argv: str) -> str:
    code, out, err = _run(*argv)
    assert code == 0, (argv, out, err)
    return out


def _object(text: str) -> Json:
    document: object = json.loads(text)
    assert isinstance(document, dict)
    return cast(Json, document)


def _git(project: Path, *arguments: str) -> None:
    subprocess.run(
        ["git", "-C", str(project), *arguments], check=True, capture_output=True, timeout=60,
    )


def _write(project: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        target = project / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)


@pytest.fixture(autouse=True)
def _own_git_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the user's Git configuration and repository variables out of these tests."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(name, raising=False)


def _project(tmp_path: Path, name: str = "proj", *, git: bool = True) -> tuple[Path, str]:
    project = tmp_path / name
    project.mkdir(parents=True)
    _must("init", "--project", str(project))
    _write(project, FILES)
    (project / ".env").write_bytes(SECRET)
    (tmp_path / "reader.py").write_text(READER)
    if git:
        _git(project, "init", "-q")
        _git(project, "add", "-A")
    return project, str(project / ".vouch")


def _started(
    project: Path, root: str, name: str = "u", *, tests: tuple[str, ...] = ("tests/t.py",),
    policy: object | None = None,
) -> None:
    _must("specify", "--root", root, "--name", name, "--version", "v1")
    _must(*_freeze(project, root, name, tests=tests, policy=policy))
    _must("mark-ready", "--root", root, "--name", name)
    _must("start", "--root", root, "--name", name)


def _freeze(
    project: Path, root: str, name: str = "u", *, tests: tuple[str, ...] = ("tests/t.py",),
    policy: object | None = None,
) -> tuple[str, ...]:
    option: tuple[str, ...] = ()
    if policy is not None:
        (project / "packs" / "u.evidence.json").write_text(json.dumps(policy))
        option = ("--pack-evidence-file", "packs/u.evidence.json")
    return (
        "freeze", "--root", root, "--name", name, "--pack-version", f"{name}-pack/1",
        "--project", str(project), "--pack-file", "packs/u.spec.md",
        *(argument for test in tests for argument in ("--pack-test-file", test)),
        "--pack-effects-file", "packs/u.effects.json", *option,
    )


def _child(project: Path, *tokens: str) -> list[str]:
    return [sys.executable, str(project.parent / "reader.py"), *(tokens or ("--reads={reads}",))]


def _spec(monkeypatch: pytest.MonkeyPatch, **spec: object) -> None:
    monkeypatch.setenv("VOUCH_TEST_SPEC", json.dumps(spec))


def _try_record(
    project: Path, root: str, kind: str, *options: str, argv: list[str] | None = None,
) -> tuple[int, str, str]:
    return _run(
        "record-evidence", "--root", root, "--unit", "u@v1", "--kind", kind, "--json",
        *options, "--", *(_child(project) if argv is None else argv),
    )


def _recorded(
    project: Path, root: str, kind: str, monkeypatch: pytest.MonkeyPatch,
    reads: list[str] | None,
) -> Json:
    """Record one run that lists these project-relative files, or one without the option."""
    exit_code = 1 if kind == "red" else 0
    if reads is None:
        _spec(monkeypatch, mode="none", exit=exit_code)
        result = _try_record(project, root, kind)
    else:
        _spec(monkeypatch, reads=[str(project / name) for name in reads], exit=exit_code)
        result = _try_record(project, root, kind, "--reads-report", "--project", str(project))
    assert result[0] == 0, result
    return _evidence(result[1])


def _evidence(out: str) -> Json:
    return cast(Json, cast(list[Json], _object(out)["events"])[0]["evidence"])


def _stored(root: str, evidence: Json) -> Json:
    digest = evidence["reads_report"]
    assert isinstance(digest, str) and HEX64.fullmatch(digest), evidence
    return _object((Path(root) / "objects" / "sha256" / digest).read_text())


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _unit(root: str, label: str = "u@v1", *options: str) -> Json:
    document = _object(_must("show-evidence", "--root", root, "--json", *options))
    (unit,) = [
        cast(Json, item) for item in cast(list[object], document["units"])
        if cast(Json, item)["unit"] == label
    ]
    return unit


def _unbound(root: str) -> list[tuple[object, object, object]]:
    reads = cast(Json, _unit(root)["reads"])
    return [
        (item["path"], item["since_red"], item["test_side"])
        for item in cast(list[Json], reads["unbound"])
    ]


def _reads_lines(root: str) -> list[str]:
    text = _must("show-evidence", "--root", root, "--unit", "u@v1")
    return [line for line in text.splitlines() if line.startswith("  reads: ")]


def _store_files(root: str) -> dict[str, bytes]:
    base = Path(root)
    return {
        str(path.relative_to(base)): path.read_bytes()
        for path in sorted(base.rglob("*")) if path.is_file() and path.name != ".lock"
    }


def _row(root: str, check_id: str) -> str:
    _, out, _ = _run("check", "--root", root)
    rows = [line.split() for line in out.splitlines() if check_id in line.split()]
    assert len(rows) == 1, out
    return rows[0][0]


@pytest.fixture
def scratch_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    scratch = tmp_path / "scratch-tmp"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    return scratch


# R1


def test_tracked_files_are_stored_with_hashes_and_the_rest_are_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    project, root = _project(tmp_path)
    os.symlink("../tests/data/golden.json", project / "docs" / "golden-link.json")
    os.symlink("../.env", project / "docs" / "env-link")
    os.symlink(tmp_path / "reader.py", project / "docs" / "outside-link")
    (project / "docs" / "gone.md").write_text("gone\n")
    _git(project, "add", "-A")
    (project / "docs" / "gone.md").unlink()
    _started(project, root)
    _write(project, {
        "tests/new_helper.py": "new\n", "build/out.txt": "out\n", "vendor/inner.txt": "in\n",
    })
    _git(project / "vendor", "init", "-q")
    _git(project / "vendor", "add", "-A")
    (project / "greeter.py").write_text("changed after the add\n")
    monkeypatch.chdir(project / "docs")
    _spec(monkeypatch, exit=1, reads=[
        "guide.md",  # relative to the directory the command ran in
        str(project / "docs" / "guide.md"),  # the same file again
        str(project / "docs" / ".." / "greeter.py"),
        str(project / "docs" / "golden-link.json"),  # counts as its tracked target
        str(project / "docs"),  # a directory is skipped
        str(project / "docs" / "env-link"),  # ignored, through a tracked link
        str(project / ".env"),  # the same ignored file
        str(project / "build" / "out.txt"),  # ignored
        str(project / ".git" / "index"),  # neither tracked nor untracked to Git
        str(project / "vendor" / "inner.txt"),  # tracked only by a nested repository
        str(project / "tests" / "new_helper.py"),  # untracked
        str(project / "tests" / "*.py"),  # a name, not a pattern
        str(project / "docs" / "outside-link"),  # outside
        str(tmp_path / "reader.py"),  # the same outside file
        str(tmp_path / "nowhere"),  # outside, and missing
        str(project / ".vouch" / "state.json"),  # the store
        str(project / "docs" / "gone.md"),  # tracked but missing
        str(project / "missing.txt"),  # missing
    ])
    code, out, err = _try_record(
        project, root, "red", "--reads-report", "--project", str(project),
    )
    assert code == 0, (out, err)
    evidence = _evidence(out)
    assert evidence["evidence_format"] == 4
    assert evidence["test_report"] == ""
    assert "--reads={reads}" in cast(str, evidence["command_line"])
    assert _stored(root, evidence) == {
        "files": {
            "docs/guide.md": _sha("guide\n"),
            "greeter.py": _sha("changed after the add\n"),
            "tests/data/golden.json": _sha("{}\n"),
        },
        "unlisted": {"ignored": 4, "outside": 2, "store": 1, "unreadable": 3, "untracked": 1},
    }
    (record,) = cast(list[Json], _unit(root)["records"])
    assert record["reads_report"] == evidence["reads_report"]

    everything = b"\n".join(_store_files(root).values())
    for secret in (
        hashlib.sha256(SECRET).hexdigest(), ".env", "env-link", "new_helper", _sha("new\n"),
        "inner.txt", _sha("in\n"),
        str(tmp_path),
    ):
        # The command line this test runs holds absolute paths, so leave it out of the search.
        assert secret.encode() not in everything.replace(str(tmp_path / "reader.py").encode(), b"")
    assert "tests/new_helper.py" in err
    assert ".env" not in err


def test_the_project_defaults_to_the_current_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Also: a project below the top of its Git repository uses its own relative paths."""
    top = tmp_path / "top"
    top.mkdir()
    _git(top, "init", "-q")
    project, root = _project(top, git=False)
    _git(top, "add", "-A")
    (top / "above.txt").write_text("above\n")
    _git(top, "add", "-A")
    _started(project, root)
    monkeypatch.chdir(project)
    _spec(monkeypatch, exit=1, reads=["greeter.py", "../above.txt"])
    code, out, err = _try_record(project, root, "red", "--reads-report")
    assert code == 0, (out, err)
    assert _stored(root, _evidence(out)) == {
        "files": {"greeter.py": _sha(FILES["greeter.py"])}, "unlisted": {**NOTHING, "outside": 1},
    }


def test_git_variables_cannot_make_an_ignored_file_look_tracked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    project, root = _project(tmp_path)
    _started(project, root)
    index = tmp_path / "other-index"
    subprocess.run(
        ["git", "-C", str(project), "add", "-f", ".env"], check=True,
        env={**os.environ, "GIT_INDEX_FILE": str(index)}, timeout=60,
    )
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-q")
    monkeypatch.setenv("GIT_INDEX_FILE", str(index))
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_COMMON_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_TRACE", "1")  # Git then writes to stderr as well
    names = ["GIT_INDEX_FILE", "GIT_DIR", "GIT_COMMON_DIR", "GIT_TRACE"]
    side = tmp_path / "environment.json"
    _spec(
        monkeypatch, reads=[str(project / ".env"), str(project / "greeter.py")], exit=1,
        environment=str(side), names=names,
    )
    code, out, err = _try_record(project, root, "red", "--reads-report", "--project", str(project))
    assert code == 0, (out, err)
    evidence = _evidence(out)
    assert json.loads(side.read_text()) == {name: os.environ[name] for name in names}
    assert _stored(root, evidence) == {
        "files": {"greeter.py": _sha(FILES["greeter.py"])}, "unlisted": {**NOTHING, "ignored": 1},
    }


def _subprocess_record(
    project: Path, root: str, spec: Json, *, prelude: str = "", ending: str = "",
) -> subprocess.CompletedProcess[str]:
    """Record a RED in a fresh process, so that a hang is caught and a hook can be installed."""
    script = (
        f"import sys\n{prelude}\nfrom vouch_mk2.cli import main\ncode = main()\n{ending}\n"
        "sys.exit(code)\n"
    )
    return subprocess.run(
        [
            sys.executable, "-c", script, "record-evidence", "--root", root, "--unit", "u@v1",
            "--kind", "red", "--json", "--reads-report", "--project", str(project),
            "--", *_child(project),
        ],
        capture_output=True, text=True, timeout=120, check=False,
        env={
            **os.environ, "PYTHONPATH": str(ROOT / "src"),
            "VOUCH_TEST_SPEC": json.dumps({"exit": 1, **spec}),
        },
    )


def test_a_tracked_name_or_file_vouch_cannot_store_is_counted_as_unreadable(
    tmp_path: Path,
) -> None:
    project, root = _project(tmp_path)
    _write(project, {"docs/back\\slash.md": "x\n", "docs/pipe.md": "x\n"})
    _git(project, "add", "-A")
    (project / "docs" / "pipe.md").unlink()
    os.mkfifo(project / "docs" / "pipe.md")
    _started(project, root)
    reads = [str(project / "docs" / name) for name in ("back\\slash.md", "pipe.md")]
    completed = _subprocess_record(project, root, {"reads": reads})
    assert completed.returncode == 0, completed.stderr
    assert _stored(root, _evidence(completed.stdout)) == {
        "files": {}, "unlisted": {**NOTHING, "unreadable": 2},
    }


def test_vouch_opens_no_untracked_file(tmp_path: Path) -> None:
    project, root = _project(tmp_path)
    _started(project, root)
    _write(project, {"docs/new.md": "x\n", "tests/*.py": "a name, not a pattern\n"})
    listed = [".env", "docs/new.md", "docs/guide.md", "tests/*.py", "greeter.py"]
    completed = _subprocess_record(
        project, root,
        {
            "reads": [str(project / name) for name in listed],
            "unstage": ["docs/guide.md"], "project": str(project),
        },
        prelude=(
            "import os\nopened = []\n"
            "sys.addaudithook(lambda event, args: opened.append("
            "os.path.basename(os.fsdecode(args[0]))) "
            "if event == 'open' and isinstance(args[0], (str, bytes)) else None)\n"
            f"open(os.fsencode({str(project / 'pyproject.toml')!r}), 'rb').close()"
        ),
        ending=(
            "names = {'.env', 'new.md', 'guide.md', '*.py', 'greeter.py', 'pyproject.toml'}\n"
            "print('OPENED', sorted(names & set(opened)), file=sys.stderr)"
        ),
    )
    assert completed.returncode == 0, completed.stderr
    # pyproject.toml is the observer's own control, opened by its byte path.
    assert "OPENED ['greeter.py', 'pyproject.toml']" in completed.stderr, completed.stderr
    assert _stored(root, _evidence(completed.stdout)) == {
        "files": {"greeter.py": _sha(FILES["greeter.py"])},
        "unlisted": {**NOTHING, "ignored": 1, "untracked": 3},
    }


def test_the_store_is_recognised_under_another_spelling_of_its_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    project, root = _project(tmp_path)
    _started(project, root)
    other = project / ".VOUCH"
    if not other.exists():
        pytest.skip("the filesystem is case-sensitive")
    _git(project, "add", "-A")
    evidence = _recorded(project, str(other), "red", monkeypatch, [".vouch/state.json"])
    assert _stored(root, evidence) == {"files": {}, "unlisted": {**NOTHING, "store": 1}}


def test_untracked_names_go_to_stderr_cut_and_quoted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    project, root = _project(tmp_path)
    _started(project, root)
    names = ["docs/a\nb.md", *(f"docs/n{index:02d}.md" for index in range(11))]
    _write(project, dict.fromkeys(names, "x\n"))
    _spec(monkeypatch, reads=[str(project / name) for name in names], exit=1)
    code, _, err = _try_record(project, root, "red", "--reads-report", "--project", str(project))
    assert code == 0, err
    shown = [name for name in ('"docs/a\\nb.md"', *names[1:]) if name in err]
    assert len(shown) == 10, err
    assert "2 more" in err
    _spec(monkeypatch, reads=[str(project / names[0])], exit=1)
    code, _, err = _try_record(project, root, "red", "--reads-report", "--project", str(project))
    assert code == 0 and '"docs/a\\nb.md"' in err, err


# R2


def test_both_reports_share_one_private_directory_vouch_removes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scratch_tmp: Path,
) -> None:
    project, root = _project(tmp_path)
    _started(project, root)
    side = tmp_path / "side.json"
    _spec(
        monkeypatch, reads=[str(project / "greeter.py")], tests=[["a", True]], exit=1,
        side=str(side),
    )
    code, out, err = _try_record(
        project, root, "red", "--reads-report", "--junit-report", "--project", str(project),
        argv=_child(project, "--reads={reads}", "--junit={junit}"),
    )
    assert code == 0, (out, err)
    evidence = _evidence(out)
    assert evidence["evidence_format"] == 4
    assert HEX64.fullmatch(cast(str, evidence["test_report"]))
    assert list(cast(Json, _stored(root, evidence)["files"])) == ["greeter.py"]
    info = _object(side.read_text())
    seen = [cast(Json, info[name]) for name in ("reads", "junit")]
    for item in seen:
        assert Path(cast(str, item["path"])).is_relative_to(scratch_tmp)
        assert (item["exists_at_start"], item["parent_mode"]) == (False, 0o700)
    assert len({Path(cast(str, item["path"])).parent for item in seen}) == 1
    assert list(scratch_tmp.iterdir()) == []


# R3


def test_without_the_option_records_keep_their_format_and_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    decoded = decode_evidence_event(FORMAT3_EVIDENCE)
    assert decoded.reads_report == ""
    assert encode_evidence_event(decoded) == FORMAT3_EVIDENCE
    assert encode_event_record(decode_event_record(FORMAT3_EVENT)) == FORMAT3_EVENT

    project, root = _project(tmp_path)
    _started(project, root)
    argv = tmp_path / "argv.json"
    _spec(monkeypatch, mode="none", tests=[["a", True]], exit=1, argv=str(argv))
    for options, tokens, expected in (
        ((), ("--other={reads}",), 2),
        (("--junit-report",), ("--other={reads}", "--junit={junit}"), 3),
    ):
        code, out, err = _try_record(project, root, "red", *options, argv=_child(project, *tokens))
        assert code == 0, (out, err)
        evidence = _evidence(out)
        assert (evidence["evidence_format"], evidence["reads_report"]) == (expected, "")
        assert "{reads}" in cast(str, evidence["command_line"])
        received = json.loads(argv.read_text())
        assert received[0] == "--other={reads}"
        newest = cast(list[Json], _unit(root)["records"])[-1]
        written = Path(root) / "objects" / "sha256" / cast(str, newest["digest"])
        assert b"reads_report" not in written.read_bytes()
        state = _object((Path(root) / "state.json").read_text())
        head = Path(root) / "objects" / "sha256" / cast(str, state["event_head"])
        assert b"reads_report" not in head.read_bytes()


# R4


_BAD: dict[str, tuple[dict[str, object], tuple[str, ...], bool]] = {
    # case: (child spec, child tokens, whether the child starts)
    "no-token": ({}, ("--reads=x",), False),
    "token-twice": ({}, ("--reads={reads}", "{reads}"), False),
    "token-twice-in-one-argument": ({}, ("--reads={reads}{reads}",), False),
    "nothing-written": ({"mode": "none"}, (), True),
    "empty-file": ({"mode": "raw", "raw": ""}, (), True),
    "last-path-unterminated": ({"mode": "raw", "raw": "greeter.py\0docs"}, (), True),
    "empty-path": ({"mode": "raw", "raw": "greeter.py\0\0"}, (), True),
    "symlink": ({"mode": "symlink"}, (), True),
    "too-many-paths": ({"mode": "many", "count": 1_000_001}, (), True),
    "too-large": ({"mode": "pad", "size": BOUND + 1}, (), True),
}


@pytest.mark.parametrize("case", sorted(_BAD))
def test_a_bad_report_or_token_refuses_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scratch_tmp: Path, case: str,
) -> None:
    project, root = _project(tmp_path)
    _started(project, root)
    spec, tokens, starts = _BAD[case]
    target = tmp_path / "target"
    target.write_bytes(b"greeter.py\0")
    sentinel = tmp_path / "sentinel"
    _spec(
        monkeypatch, **{"reads": ["greeter.py"], **spec}, exit=1,
        sentinel=str(sentinel), target=str(target),
    )
    before = _store_files(root)
    code, out, err = _try_record(
        project, root, "red", "--reads-report", "--project", str(project),
        argv=_child(project, *tokens),
    )
    assert (code, out) == (2, ""), (out, err)
    assert any(line.startswith(f"vouch-mk2: {INVALID}") for line in err.splitlines()), err
    assert ("child output on stdout" in err) is starts
    assert sentinel.exists() is starts
    assert _store_files(root) == before
    assert list(scratch_tmp.iterdir()) == []


def test_a_report_at_the_size_bound_with_repeated_paths_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    project, root = _project(tmp_path)
    _started(project, root)
    monkeypatch.chdir(project)
    _spec(monkeypatch, mode="repeat", count=1_000_001, exit=1)
    repeated = _try_record(project, root, "red", "--reads-report")
    assert repeated[0] == 0, repeated[2]
    assert cast(Json, _stored(root, _evidence(repeated[1]))["files"]).keys() == {"greeter.py"}
    _spec(monkeypatch, mode="pad", size=BOUND, exit=1)
    code, _, err = _try_record(project, root, "red", "--reads-report")
    assert code == 0, err


def test_a_project_git_does_not_manage_is_refused_before_the_command_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    project, root = _project(tmp_path, git=False)
    _started(project, root)
    sentinel = tmp_path / "sentinel"
    _spec(monkeypatch, reads=["greeter.py"], exit=1, sentinel=str(sentinel))
    before = _store_files(root)
    for target in (project, tmp_path / "no-such-directory"):
        code, out, err = _try_record(
            project, root, "red", "--reads-report", "--project", str(target),
        )
        assert (code, out) == (2, ""), (out, err)
        assert f"vouch-mk2: {INVALID}" in err, err
    _git(project, "init", "-q")
    code, _, err = _try_record(
        project, root, "red", "--reads-report", "--project", str(project / ".git"),
    )
    assert code == 2 and f"vouch-mk2: {INVALID}" in err, err
    assert not sentinel.exists()
    assert _store_files(root) == before


def test_a_fifo_in_place_of_the_report_is_refused_without_blocking(tmp_path: Path) -> None:
    project, root = _project(tmp_path)
    _started(project, root)
    completed = _subprocess_record(project, root, {"mode": "fifo"})
    assert completed.returncode == 2, completed.stdout + completed.stderr
    assert INVALID in completed.stderr
    assert completed.stdout == ""


def test_a_child_killed_by_a_signal_is_refused_with_its_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scratch_tmp: Path,
) -> None:
    project, root = _project(tmp_path)
    _started(project, root)
    _spec(monkeypatch, mode="kill")
    before = _store_files(root)
    code, out, err = _try_record(
        project, root, "red", "--reads-report", "--project", str(project),
    )
    assert (code, out) == (2, ""), (out, err)
    assert "no verdict" in err, err
    assert _store_files(root) == before
    assert list(scratch_tmp.iterdir()) == []


# R5


def test_unbound_files_are_compared_with_red_and_test_side_changes_are_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    project, root = _project(tmp_path)
    _must("set-tier", "--root", root, "--tier", "standard")
    _started(project, root)
    _recorded(project, root, "red", monkeypatch, [
        "tests/t.py", "tests/conftest.py", "greeter.py", "docs/guide.md", "pyproject.toml",
    ])
    _write(project, {
        "tests/conftest.py": "import greeter\ngreeter.greet = lambda: 'hello'\n",
        "docs/guide.md": "new guide\n",
        "tests/untracked.py": "x\n",
    })
    _recorded(project, root, "green", monkeypatch, [
        "tests/t.py", "tests/conftest.py", "greeter.py", "docs/guide.md",
        "tests/data/golden.json", "tests/untracked.py",
    ])
    assert _unit(root)["reads"] == {
        "compared_with_red": True,
        "listed": 5,
        "unlisted": {**NOTHING, "untracked": 1},
        "unbound": [
            {"path": "docs/guide.md", "since_red": "changed", "test_side": False},
            {"path": "greeter.py", "since_red": "unchanged", "test_side": False},
            {"path": "pyproject.toml", "since_red": "removed", "test_side": True},
            {"path": "tests/conftest.py", "since_red": "changed", "test_side": True},
            {"path": "tests/data/golden.json", "since_red": "added", "test_side": True},
        ],
    }
    assert _reads_lines(root) == [
        "  reads: 5 listed by GREEN's report, 4 bound by no active pack",
        "  reads: 2 unbound changed since RED's report (test side: tests/conftest.py)",
        "  reads: 1 unbound only in GREEN's report (test side: tests/data/golden.json)",
        "  reads: 1 unbound only in RED's report (test side: pyproject.toml)",
        "  reads: 1 untracked by Git, counted but not named",
    ]
    assert _unit(root)["notes"] == []
    _must("mark-done", "--root", root, "--name", "u")
    _must("publish", "--root", root, "--name", "u")


def test_nothing_changed_gives_one_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project, root = _project(tmp_path)
    _started(project, root)
    for kind in ("red", "green"):
        _recorded(project, root, kind, monkeypatch, ["tests/t.py", "greeter.py"])
    assert _unbound(root) == [("greeter.py", "unchanged", False)]
    assert _reads_lines(root) == ["  reads: 2 listed by GREEN's report, 1 bound by no active pack"]


# R6


def test_only_the_counted_pair_is_compared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    project, root = _project(tmp_path)
    _started(project, root)
    assert _unit(root)["reads"] is None
    _recorded(project, root, "red", monkeypatch, None)
    _recorded(project, root, "green", monkeypatch, ["tests/conftest.py", "greeter.py"])
    assert cast(Json, _unit(root)["reads"])["compared_with_red"] is False
    assert _unbound(root) == [("greeter.py", "", False), ("tests/conftest.py", "", True)]
    assert _reads_lines(root) == [
        "  reads: 2 listed by GREEN's report, 2 bound by no active pack",
        "  reads: RED has no reads report to compare with",
    ]
    _recorded(project, root, "red", monkeypatch, ["greeter.py"])  # no GREEN counts any more
    assert _unit(root)["reads"] is None
    _recorded(project, root, "green", monkeypatch, None)  # the counted GREEN has no report
    assert _unit(root)["reads"] is None
    assert _reads_lines(root) == []


# R7


def test_any_active_pack_binds_and_a_superseded_one_does_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    project, root = _project(tmp_path)
    _started(project, root)
    _started(project, root, "w", tests=("tests/data/golden.json",))
    for kind in ("red", "green"):
        _recorded(project, root, kind, monkeypatch, [
            "tests/data/golden.json", "tests/t.py", "packs/u.spec.md", "packs/u.effects.json",
        ])
    assert _unbound(root) == []
    assert _unit(root, "u@v1", "--unit", "u@v1") == _unit(root)
    for kind, script in (("red", "raise SystemExit(1)"), ("green", "pass")):
        _must(
            "record-evidence", "--root", root, "--unit", "w@v1", "--kind", kind,
            "--", sys.executable, "-c", script,
        )
    _must("mark-done", "--root", root, "--name", "w")
    _must("publish", "--root", root, "--name", "w")
    _must("supersede", "--root", root, "--name", "w")
    assert _unbound(root) == [("tests/data/golden.json", "unchanged", True)]
    _must("specify", "--root", root, "--name", "label", "--version", "v1")
    _must("freeze", "--root", root, "--name", "label", "--pack-version", "label/1")
    assert _unbound(root) == [("tests/data/golden.json", "unchanged", True)]


_CONFIGURATION = (
    ".pytest.ini", "conftest.py", "jest.config.js", "package.json", "pyproject.toml",
    "pytest.ini", "setup.cfg", "tox.ini", "vite.config.ts", "vitest.config.mts",
)


@pytest.mark.parametrize("bound", ["nested", "top-level", "none"])
def test_the_test_side_is_the_bound_tests_directories_and_runner_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bound: str,
) -> None:
    project, root = _project(tmp_path)
    other = {"web/src/app.ts": "x\n", "testsuite/x.txt": "x\n", "my-package.json": "x\n"}
    nested = [f"web/{name}" for name in _CONFIGURATION]
    _write(project, {**dict.fromkeys(nested, "x\n"), **other, "top_test.py": "x\n"})
    _git(project, "add", "-A")
    tests = {"nested": ("tests/t.py",), "top-level": ("top_test.py",), "none": ()}[bound]
    _started(project, root, tests=tests)
    reads = [*nested, *other, "tests/data/golden.json"]
    for kind in ("red", "green"):
        _recorded(project, root, kind, monkeypatch, reads)
    side = {path for path, _, test_side in _unbound(root) if test_side}
    assert side == {*nested, *(("tests/data/golden.json",) if bound == "nested" else ())}


def test_long_lists_are_cut_and_odd_names_are_quoted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    project, root = _project(tmp_path)
    names = [f"tests/data/f{index:02d}.txt" for index in range(12)]
    _write(project, dict.fromkeys(names, "old\n"))
    _git(project, "add", "-A")
    _started(project, root)
    _recorded(project, root, "red", monkeypatch, names)
    _write(project, dict.fromkeys(names, "new\n"))
    _write(project, {"tests/a\n  reads: forged.txt": "x\n"})
    _git(project, "add", "-A")
    _recorded(project, root, "green", monkeypatch, [*names, "tests/a\n  reads: forged.txt"])
    assert _reads_lines(root) == [
        "  reads: 13 listed by GREEN's report, 13 bound by no active pack",
        "  reads: 12 unbound changed since RED's report (test side: "
        + ", ".join(names[:10]) + ", and 2 more)",
        '  reads: 1 unbound only in GREEN\'s report (test side: "tests/a\\n  reads: forged.txt")',
    ]


# R8


def _forge(root: str, command_line: str) -> None:
    """A format-2 RED written through the library, as a writer that skipped the policy would."""
    with Store.open(root) as store:
        unit = UnitRef(name="u", version="v1")
        resolved = store.read_snapshot().unit_ref(unit)
        assert resolved is not None
        record_evidence(store, EvidenceEvent(
            unit=unit, sequence=1, parent="GENESIS", kind=EvidenceKind.RED,
            command_line=command_line, outcome=EvidenceOutcome.TESTS_FAILED,
            recorded_at="2027-01-01T00:00:00+00:00",
            pack_digest=resolved.acceptance_test_set_digest,
        ), actor="forger")


def test_a_bound_command_with_the_token_requires_the_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    project, root = _project(tmp_path)
    _started(project, root, policy={"evidence_format": 1, "command": _child(project)})
    sentinel = tmp_path / "sentinel"
    (Path(root) / ORPHAN).write_bytes(b"orphan")
    before = _store_files(root)
    for kind in ("red", "green", "refactor"):
        _spec(monkeypatch, mode="none", sentinel=str(sentinel), exit=int(kind == "red"))
        code, out, err = _try_record(project, root, kind)
        assert (code, out) == (2, ""), (out, err)
        assert any(line.startswith(f"vouch-mk2: {REQUIRED}") for line in err.splitlines()), err
    assert not sentinel.exists()
    assert _store_files(root) == before
    assert _recorded(project, root, "red", monkeypatch, ["greeter.py"])["evidence_format"] == 4
    assert _recorded(project, root, "green", monkeypatch, ["greeter.py"])["evidence_format"] == 4
    assert _row(root, "check.evidence-chains") == "PASS"


def test_check_fails_a_record_that_skipped_the_bound_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    project, root = _project(tmp_path)
    _started(project, root, policy={"evidence_format": 1, "command": _child(project)})
    _forge(root, shlex.join(_child(project)))
    _, out, _ = _run("check", "--root", root)
    (line,) = [line for line in out.splitlines() if "check.evidence-chains" in line.split()]
    assert line.split()[0] == "FAIL"
    assert REQUIRED in line


def test_a_policy_file_may_hold_the_token_once_and_reports_still_mean_junit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    project, root = _project(tmp_path)
    _must("specify", "--root", root, "--name", "u", "--version", "v1")
    for command in (["run", "{reads}", "{reads}"], ["run", "{reads}{reads}"]):
        policy = {"evidence_format": 1, "command": command}
        code, _, err = _run(*_freeze(project, root, policy=policy))
        assert code == 2 and "pack.evidence-policy-invalid" in err, err
    both = _child(project, "--reads={reads}", "--junit={junit}")
    _must(*_freeze(
        project, root, policy={"evidence_format": 1, "command": both, "reports": "required"},
    ))
    _must("mark-ready", "--root", root, "--name", "u")
    _must("start", "--root", root, "--name", "u")
    _spec(monkeypatch, reads=[str(project / "greeter.py")], tests=[["a", True]], exit=1)
    code, _, err = _try_record(
        project, root, "red", "--reads-report", "--project", str(project), argv=both,
    )
    assert code == 2 and "evidence.report-required" in err, err
    code, out, err = _try_record(
        project, root, "red", "--reads-report", "--junit-report", "--project", str(project),
        argv=both,
    )
    assert code == 0, (out, err)


# R9


@pytest.mark.parametrize("which", ["missing-counted-green", "corrupt-uncounted-red"])
def test_a_missing_or_corrupt_reads_object_makes_the_chain_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, which: str,
) -> None:
    project, root = _project(tmp_path)
    _started(project, root)
    early = _recorded(project, root, "red", monkeypatch, ["docs/guide.md"])
    _recorded(project, root, "red", monkeypatch, ["greeter.py"])
    green = _recorded(project, root, "green", monkeypatch, ["greeter.py", "tests/t.py"])
    assert _row(root, "check.evidence-chains") == "PASS"
    assert _row(root, "check.event-log") == "PASS"
    objects = Path(root) / "objects" / "sha256"
    if which == "missing-counted-green":
        (objects / cast(str, green["reads_report"])).unlink()
    else:
        (objects / cast(str, early["reads_report"])).write_bytes(b"not a report")
    assert _row(root, "check.evidence-chains") == "FAIL"
    code, shown, _ = _run("show-evidence", "--root", root, "--json")
    (unit,) = cast(list[Json], _object(shown)["units"])
    assert code == 1
    assert unit["chain_error"] and unit["reads"] is None


@pytest.mark.parametrize("replayed", [False, True])
def test_a_merge_brings_the_reads_objects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replayed: bool,
) -> None:
    project, root = _project(tmp_path)
    _started(project, root)
    branch = tmp_path / "branch-store"
    shutil.copytree(root, branch)
    monkeypatch.chdir(project)
    for kind in ("red", "green"):
        _spec(monkeypatch, reads=["greeter.py"], tests=[["a", kind == "red"]], exit=int(kind == "red"))
        code, _, err = _try_record(
            project, str(branch), kind, "--reads-report", "--junit-report",
            argv=_child(project, "--reads={reads}", "--junit={junit}"),
        )
        assert code == 0, err
    expected = _unit(str(branch))
    assert expected["reads"] is not None and expected["test_comparison"] is not None
    if replayed:
        _must("specify", "--root", root, "--name", "other", "--version", "v1")
    _must("merge", "--root", root, "--other", str(branch), "--actor", "t")
    assert _unit(root) == expected
    assert _row(root, "check.evidence-chains") == "PASS"
    assert _row(root, "check.event-log") == "PASS"


def test_the_mcp_evidence_tool_shows_the_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    project, root = _project(tmp_path)
    _started(project, root)
    for kind in ("red", "green"):
        _recorded(project, root, kind, monkeypatch, ["greeter.py"])
    expected = _object(_must("show-evidence", "--root", root, "--json"))
    assert _unit(root)["reads"] is not None
    request = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "evidence", "arguments": {}},
    })
    (response,) = [_object(line) for line in serve(root, [request])]
    assert cast(Json, response["result"])["structuredContent"] == expected


def test_the_stored_object_is_canonical_and_strictly_decoded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    project, root = _project(tmp_path)
    _started(project, root)
    counts = b'"unlisted":{"ignored":1,"outside":0,"store":0,"unreadable":0,"untracked":0}}\n'
    guide, greeter = _sha("guide\n").encode(), _sha(FILES["greeter.py"]).encode()
    expected = (
        b'{"files":{"docs/guide.md":"' + guide + b'","greeter.py":"' + greeter + b'"},' + counts
    )
    digest = hashlib.sha256(b"vouch-mk2/reads-report\0" + expected).hexdigest()
    for reads in (["greeter.py", "docs/guide.md", ".env"], [".env", "docs/guide.md", "greeter.py"]):
        evidence = _recorded(project, root, "red", monkeypatch, [*reads, *reads])
        assert evidence["reads_report"] == digest
    assert (Path(root) / "objects" / "sha256" / digest).read_bytes() == expected

    from vouch_mk2.store.codec import decode_reads_report

    decode_reads_report(expected)
    for old, new in (
        (b'"docs/guide.md"', b'"../guide.md"'),
        (b'"docs/guide.md"', b'"z.md"'),  # out of order
        (b'"docs/guide.md"', b'"greeter.py"'),  # duplicate
        (guide, guide[:-1]),
        (b'"ignored":1', b'"ignored":-1'),
        (b'"ignored":1', b'"ignored":true'),
        (b'"ignored":1,', b""),
        (b'"ignored":1', b'"extra":0,"ignored":1'),
        (b'{"files"', b'{ "files"'),
    ):
        changed = expected.replace(old, new)
        assert changed != expected
        with pytest.raises(StoreError):
            decode_reads_report(changed)


def test_decide_accepts_only_well_formed_format_four(tmp_path: Path) -> None:
    project, root = _project(tmp_path)
    _started(project, root)
    with Store.open(root, read_only=True) as store:
        snapshot = store.read_snapshot()
    unit = UnitRef(name="u", version="v1")
    resolved = snapshot.unit_ref(unit)
    assert resolved is not None
    good, bad = "d" * 64, "not-a-digest"
    for evidence_format, test_report, reads_report, accepted in (
        (4, "", good, True), (4, good, good, True),
        (4, "", "", False), (4, "", bad, False), (4, bad, good, False),
        (2, "", good, False), (3, good, good, False),
    ):
        event = EvidenceEvent(
            unit=unit, sequence=1, parent="GENESIS", kind=EvidenceKind.RED, command_line="run",
            outcome=EvidenceOutcome.TESTS_FAILED, recorded_at="2027-01-01T00:00:00+00:00",
            pack_digest=resolved.acceptance_test_set_digest, evidence_format=evidence_format,
            test_report=test_report, reads_report=reads_report,
        )
        decision = decide(snapshot, RecordEvidence(event=event, event_digest="e" * 64))
        assert isinstance(decision, Accepted) is accepted, (evidence_format, test_report, decision)


# R10


def _hook_environment(out: Path) -> dict[str, str]:
    return {
        **os.environ, "PYTHONPATH": str(ROOT / "scripts" / "reads_hook"), "READS_OUT": str(out),
        "PYTHONDONTWRITEBYTECODE": "1",
    }


def test_the_python_recorder_lists_what_a_process_and_its_children_read(tmp_path: Path) -> None:
    for name in ("parent.txt", "child.txt"):
        (tmp_path / name).write_text("x\n")
    (tmp_path / "elsewhere").mkdir()
    for folder in (tmp_path, tmp_path / "elsewhere"):
        (folder / "same-name.txt").write_text("x\n")
    child = (
        "import os; open('child.txt').close(); open('written.txt', 'w').close(); "
        "folder = os.open('elsewhere', os.O_RDONLY); "
        "os.close(os.open('same-name.txt', os.O_RDONLY, dir_fd=folder))"
    )
    script = (
        "import os, subprocess, sys\n"
        "open('parent.txt').close()\n"
        "os.umask(0o777)\n"
        f"subprocess.run([sys.executable, '-c', {child!r}], check=True)\n"
    )
    out = tmp_path / "reads"
    completed = subprocess.run(
        [sys.executable, "-c", script], cwd=tmp_path, env=_hook_environment(out),
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert (completed.returncode, completed.stderr) == (0, "")
    data = out.read_bytes()
    assert data.endswith(b"\0")
    listed = {Path(os.fsdecode(item)) for item in data[:-1].split(b"\0")}
    assert all(path.is_absolute() for path in listed)
    names = {path.name for path in listed if path.parent.samefile(tmp_path)} if listed else set()
    assert {"parent.txt", "child.txt"} <= names
    assert not {"written.txt", "same-name.txt"} & names


def test_the_python_recorder_never_breaks_the_command(tmp_path: Path) -> None:
    environment = _hook_environment(tmp_path / "removed" / "reads")
    hook = ROOT / "scripts" / "reads_hook" / "sitecustomize.py"
    assert hook.is_file()
    os.mkfifo(tmp_path / "fifo")  # nobody reads it, so a plain open would wait for ever
    blocked = {**environment, "READS_OUT": str(tmp_path / "fifo")}
    off = {name: value for name, value in environment.items() if name != "READS_OUT"}
    for env in (environment, blocked, off):
        completed = subprocess.run(
            [sys.executable, "-c", f"open({str(hook)!r}).close(); print('ran')"], cwd=tmp_path,
            env=env, capture_output=True, text=True, timeout=60, check=False,
        )
        assert (completed.returncode, completed.stdout, completed.stderr) == (0, "ran\n", "")
    assert [path.name for path in tmp_path.iterdir()] == ["fifo"]


@pytest.mark.parametrize("passes", [True, False])
def test_the_owner_script_lists_unbound_files_before_a_freeze(
    tmp_path: Path, passes: bool,
) -> None:
    project, root = _project(tmp_path)
    _write(project, {
        "tests/t.py": (
            "from pathlib import Path\n\ndef test_x():\n"
            "    for name in ('tests/data/golden.json', 'tests/data/new.json', 'src/lib.txt', '.env',\n"
            "                 'docs/guide.md', 'tests/data/odd\\nname'):\n"
            "        Path(name).read_text()\n"
            f"    assert {passes}\n"
        ),
        "src/lib.txt": "x\n",
    })
    _git(project, "add", "-A")
    _started(project, root, "bound", tests=("docs/guide.md",))
    # Untracked, as before a freeze.
    _write(project, {"tests/data/new.json": "{}\n", "tests/data/odd\nname": "x\n"})
    completed = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "unbound_reads.py"), "tests/t.py"], cwd=project,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
        capture_output=True, text=True, timeout=120, check=False,
    )
    assert completed.returncode == (0 if passes else 1), completed.stdout + completed.stderr
    assert completed.stdout.splitlines() == [
        "pyproject.toml", "tests/conftest.py", "tests/data/golden.json",
        "tests/data/new.json", '"tests/data/odd\\nname"', "tests/t.py",
    ]
    assert "1 more under src/" in completed.stderr


# R11


def _normalised(path: Path) -> str:
    return " ".join(path.read_text().split())


def test_docs_state_what_the_reads_report_proves() -> None:
    claim = _normalised(ROOT / "docs" / "claim-boundary.md")
    for sentence in (
        "`record-evidence --reads-report` stores which Git-tracked project files the command's "
        "report lists and the hash of each after the command exited; the list is the command's "
        "claim and can be incomplete, so it is not the unit's dependencies.",
        "For a listed file that Git does not track, the reads report adds only a count to the "
        "store, never the file's name or hash.",
        "`show-evidence` compares the unbound files the counted GREEN's reads report lists with "
        "the counted RED's; the comparison never blocks publication.",
    ):
        assert sentence in claim, sentence
    assert "--reads-report" in (ROOT / "docs" / "commands.md").read_text()
    errors = (ROOT / "docs" / "errors.md").read_text()
    assert f"`{INVALID}`" in errors and f"`{REQUIRED}`" in errors
    schemas = (ROOT / "docs" / "schemas.md").read_text()
    section = schemas.split("## `show-evidence --json`", 1)[1].split("\n## ", 1)[0]
    for key in ("reads_report", "compared_with_red", "since_red", "test_side", "unlisted"):
        assert f'"{key}"' in section, key
    method = (ROOT / "docs" / "method.md").read_text()
    assert "scripts/unbound_reads.py" in method


def test_guard_the_fixtures_record_evidence_today(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:  # guard:
    project, root = _project(tmp_path)
    _started(project, root)
    _spec(monkeypatch, mode="none", exit=1)
    code, out, err = _try_record(project, root, "red")
    assert code == 0, (out, err)
    assert _evidence(out)["evidence_format"] == 2
    assert encode_evidence_event(decode_evidence_event(FORMAT3_EVIDENCE)) == FORMAT3_EVIDENCE
    assert encode_pack_inventory(decode_pack_inventory(REPEATED_TOKEN_PACK)) == REPEATED_TOKEN_PACK
    assert encode_event_record(decode_event_record(FORMAT3_EVENT)) == FORMAT3_EVENT


def test_guard_a_repeated_token_bound_before_stays_literal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:  # guard:
    root = str(tmp_path / "store")
    with Store.init(root) as store:
        pass
    _must("specify", "--root", root, "--name", "u", "--version", "v1")
    _must("freeze", "--root", root, "--name", "u", "--pack-version", "u-pack/1")
    with Store.open(root) as store:
        bind_pack(store, "u", decode_pack_inventory(REPEATED_TOKEN_PACK), actor="t")
    _must("mark-ready", "--root", root, "--name", "u")
    _must("start", "--root", root, "--name", "u")
    program = tmp_path / "bin" / "run"
    program.parent.mkdir()
    side = tmp_path / "argv"
    program.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {shlex.quote(str(side))}\nexit 1\n')
    program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{program.parent}{os.pathsep}{os.environ['PATH']}")
    code, out, err = _try_record(tmp_path, root, "red", argv=["run", "{reads}", "{reads}"])
    assert code == 0, (out, err)
    assert _evidence(out)["evidence_format"] == 2
    assert side.read_text() == "{reads}\n{reads}\n"
    assert _row(root, "check.evidence-chains") == "PASS"
