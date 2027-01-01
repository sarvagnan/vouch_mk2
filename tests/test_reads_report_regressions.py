"""Regressions for reads-report@1 (D-64) at seams its pack names: the CLI and mk2's recorder."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import cast

import pytest

from vouch_mk2.cli import main


ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "scripts" / "reads_hook"


def _hooked(script: str, cwd: Path, out: Path, *more: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", script], cwd=cwd, capture_output=True, text=True, timeout=60,
        check=False,
        env={
            **os.environ, "PYTHONPATH": os.pathsep.join(map(str, (HOOK, *more))),
            "READS_OUT": str(out), "PYTHONDONTWRITEBYTECODE": "1",
        },
    )


def test_the_recorder_still_runs_the_sitecustomize_it_hides(tmp_path: Path) -> None:
    site = tmp_path / "site"
    site.mkdir()
    (site / "sitecustomize.py").write_text("import builtins\nbuiltins.FROM_SITE = 'yes'\n")
    completed = _hooked("print(FROM_SITE)", tmp_path, tmp_path / "reads", site)
    assert (completed.returncode, completed.stdout, completed.stderr) == (0, "yes\n", "")
    assert os.fsencode(site / "sitecustomize.py") in (tmp_path / "reads").read_bytes().split(b"\0")


def test_the_recorder_holds_no_descriptor_the_command_could_reuse(tmp_path: Path) -> None:
    (tmp_path / "read.txt").write_text("x\n")
    script = (
        "import os\n"
        "os.closerange(3, 64)\n"
        "mine = [os.open('mine.txt', os.O_RDWR | os.O_CREAT, 0o600) for _ in range(8)]\n"
        "open('read.txt').close()\n"
        "print(os.path.getsize('mine.txt'))\n"
    )
    completed = _hooked(script, tmp_path, tmp_path / "reads")
    assert (completed.returncode, completed.stdout, completed.stderr) == (0, "0\n", "")
    listed = (tmp_path / "reads").read_bytes().split(b"\0")
    assert "read.txt" in {os.path.basename(os.fsdecode(path)) for path in listed}


def test_the_recorder_does_not_run_itself_again_under_another_name(tmp_path: Path) -> None:
    alias, site = tmp_path / "alias", tmp_path / "site"
    for directory in (alias, site):
        directory.mkdir()
    # Like a second spelling of the directory on a case-insensitive filesystem.
    (alias / "sitecustomize.py").hardlink_to(HOOK / "sitecustomize.py")
    (site / "sitecustomize.py").write_text("import builtins\nbuiltins.FROM_SITE = 'yes'\n")
    completed = _hooked("print(FROM_SITE)", tmp_path, tmp_path / "reads", alias, site)
    assert (completed.returncode, completed.stdout, completed.stderr) == (0, "yes\n", "")


def test_the_recorder_follows_a_link_in_its_report_path(tmp_path: Path) -> None:
    (tmp_path / "a" / "deep").mkdir(parents=True)
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "link").symlink_to("../a/deep")
    completed = _hooked("", tmp_path, Path("b/link/../reads"))
    assert (completed.returncode, completed.stderr) == (0, "")
    assert (tmp_path / "a" / "reads").exists()
    assert not (tmp_path / "b" / "reads").exists()


def _started_project(tmp_path: Path) -> tuple[Path, str]:
    """A Git project whose tracked files include ``t.py``, with the started unit u@v1."""
    project = tmp_path / "proj"
    project.mkdir()
    root = str(project / ".vouch")
    assert main(["init", "--project", str(project)]) == 0
    (project / "t.py").write_text("x\n")
    (project / "effects.json").write_text('{"effects_format": 1, "effects": []}\n')
    for name, text in (("a/f.txt", "in a\n"), ("b/f.txt", "in b\n"), ("a/deep/g.txt", "g\n")):
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        (project / name).write_text(text)
    (project / "b" / "link").symlink_to("../a/deep")
    for arguments in (["init", "-q"], ["add", "-A"]):
        subprocess.run(["git", "-C", str(project), *arguments], check=True, timeout=60)
    for arguments in (
        ["specify", "--root", root, "--name", "u", "--version", "v1"],
        [
            "freeze", "--root", root, "--name", "u", "--pack-version", "u/1",
            "--project", str(project), "--pack-test-file", "t.py",
            "--pack-effects-file", "effects.json",
        ],
        ["mark-ready", "--root", root, "--name", "u"],
        ["start", "--root", root, "--name", "u"],
    ):
        assert main(arguments) == 0
    return project, root


def _stored(
    project: Path, root: str, listed: list[bytes], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> dict[str, dict[str, object]]:
    """Record a RED whose command lists these paths, and return the stored reads report."""
    monkeypatch.chdir(project)
    payload = project.parent / "payload"
    payload.write_bytes(b"".join(path + b"\0" for path in listed))
    capsys.readouterr()
    assert main([
        "record-evidence", "--root", root, "--unit", "u@v1", "--kind", "red", "--json",
        "--reads-report", "--", sys.executable, "-c",
        "import shutil, sys; shutil.copyfile(*sys.argv[1:]); sys.exit(1)", str(payload), "{reads}",
    ]) == 0
    receipt = cast(dict[str, list[dict[str, dict[str, str]]]], json.loads(capsys.readouterr().out))
    digest = receipt["events"][0]["evidence"]["reads_report"]
    return cast(
        dict[str, dict[str, object]],
        json.loads((Path(root) / "objects" / "sha256" / digest).read_text()),
    )


def _counts(**counts: int) -> dict[str, int]:
    return {
        "ignored": 0, "outside": 0, "store": 0, "unreadable": 0, "untracked": 0, **counts,
    }


def test_overlong_listed_paths_are_counted_where_they_point(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Resolving a path of millions of components one at a time would not finish."""
    project, root = _started_project(tmp_path)
    (tmp_path / "elsewhere" / "deep").mkdir(parents=True)
    (project / "b" / "out").symlink_to(tmp_path / "elsewhere" / "deep")
    deep, pad = b"a/" * 10_000_000, b"./" * 5000
    stored = _stored(project, root, [
        deep + b"x", deep + b"y", b"/" + deep + b"z", pad + b"t.py",
        # b/out points outside, and so does its parent.
        pad + b"b/out/../f.txt",
        # Too deep to exist, then back up to a link.
        b"x" * 5000 + b"/../b/out/../g.txt", b"a/" * 3000 + b"../" * 3000 + b"b/out/../h.txt",
    ], monkeypatch, capsys)
    assert stored == {"files": {}, "unlisted": _counts(outside=4, unreadable=3)}


def test_a_long_relative_path_the_command_could_open_is_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """With the directory in front of it, the path is longer than the system accepts."""
    project, root = _started_project(tmp_path)
    limit = os.pathconf(project, "PC_PATH_MAX")
    name = "./" * ((limit - 10) // 2) + "t.py"
    monkeypatch.chdir(project)
    with open(name) as opened:
        assert opened.read() == "x\n"
    with pytest.raises(OSError, match="too long"):
        os.stat(f"{project}/{name}")
    stored = _stored(project, root, [os.fsencode(name)], monkeypatch, capsys)
    assert (list(stored["files"]), stored["unlisted"]) == (["t.py"], _counts())


def test_an_ignored_file_is_not_hashed_under_the_tracked_name_of_an_overlong_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Git still tracks a/f.txt, but a is now a link to an ignored directory."""
    project, root = _started_project(tmp_path)
    (project / ".gitignore").write_text("build/\n")
    (project / "a").rename(tmp_path / "moved")
    (project / "build").mkdir()
    (project / "build" / "f.txt").write_text("secret\n")
    (project / "a").symlink_to("build")
    target = os.fsencode(project / "a" / "f.txt")
    assert _stored(project, root, [target], monkeypatch, capsys) == {
        "files": {}, "unlisted": _counts(ignored=1),
    }
    long = b"x" * 5000 + b"/"
    assert _stored(project, root, [long + target], monkeypatch, capsys) == {
        "files": {}, "unlisted": _counts(unreadable=1),
    }


def test_a_listed_path_the_system_refuses_is_not_evidence_for_another_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    project, root = _started_project(tmp_path)
    (project / "loop").symlink_to("loop")
    for refused in (b"loop/../t.py", b"missing/../t.py", b"a/f.txt/../f.txt", b"t.py/"):
        assert _stored(project, root, [refused], monkeypatch, capsys) == {
            "files": {}, "unlisted": _counts(unreadable=1),
        }, refused
    both = _stored(project, root, [b"missing/../t.py", b"t.py"], monkeypatch, capsys)
    assert (list(both["files"]), both["unlisted"]) == (["t.py"], _counts(unreadable=1))


def test_the_directory_the_command_ran_in_may_be_renamed_removed_or_hidden_by_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    project, root = _started_project(tmp_path)
    (project / "a").rename(project / "old")
    for name, change, listed in (
        ("old", "os.rename('../old', '../a')", b"f.txt"),
        ("gone", "os.rmdir('../gone')", os.fsencode(project / "t.py")),
        ("../hidden/launch", "os.chmod('..', 0)", os.fsencode(project / "t.py")),
    ):
        (project / name).mkdir(parents=True, exist_ok=True)
        monkeypatch.chdir(project / name)
        capsys.readouterr()
        try:
            status = main([
                "record-evidence", "--root", root, "--project", str(project), "--unit", "u@v1",
                "--kind", "red", "--json", "--reads-report", "--", sys.executable, "-c",
                f"import os, sys; {change}; open(sys.argv[1], 'wb').write({listed!r} + bytes(1)); "
                "sys.exit(1)", "{reads}",
            ])
        finally:
            monkeypatch.chdir(project)
            if (tmp_path / "hidden").exists():
                (tmp_path / "hidden").chmod(0o700)
        captured = capsys.readouterr()
        assert status == 0, captured.err
        receipt = cast(dict[str, list[dict[str, dict[str, str]]]], json.loads(captured.out))
        digest = receipt["events"][0]["evidence"]["reads_report"]
        stored = json.loads((Path(root) / "objects" / "sha256" / digest).read_text())
        expected = "a/f.txt" if name == "old" else "t.py"
        assert (list(stored["files"]), stored["unlisted"]) == ([expected], _counts())


def test_two_spellings_of_the_project_directory_list_one_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    project, root = _started_project(tmp_path)
    other = tmp_path / "PROJ"
    if not other.exists():
        pytest.skip("the filesystem is case-sensitive")
    stored = _stored(project, root, [
        os.fsencode(directory / name) for directory in (project, other)
        for name in ("t.py", "missing")
    ], monkeypatch, capsys)
    assert (list(stored["files"]), stored["unlisted"]) == (["t.py"], _counts(unreadable=1))


def test_a_token_in_the_temporary_directory_name_is_not_substituted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    project, root = _started_project(tmp_path)
    monkeypatch.chdir(project)
    temporary = tmp_path / "{reads}{junit}"
    temporary.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temporary))
    (tmp_path / "writer.py").write_text(
        "import sys\n"
        "junit, reads = sys.argv[1].split(',')\n"
        "open(junit, 'w').write('<testsuite><testcase classname=\"c\" name=\"t\">"
        "<failure/></testcase></testsuite>')\n"
        "open(reads, 'wb').write(b't.py\\0')\n"
        "sys.exit(1)\n"
    )
    assert main([
        "record-evidence", "--root", root, "--unit", "u@v1", "--kind", "red",
        "--junit-report", "--reads-report", "--", sys.executable,
        str(tmp_path / "writer.py"), "{junit},{reads}",
    ]) == 0


@pytest.mark.parametrize("given", ["", "missing/..", "t.py/..", "missing/../a", "t.py"])
def test_a_project_that_is_no_directory_as_given_is_refused_before_the_command_runs(
    given: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    project, root = _started_project(tmp_path)
    monkeypatch.chdir(project)
    capsys.readouterr()
    assert main([
        "record-evidence", "--root", root, "--unit", "u@v1", "--kind", "red", "--json",
        "--reads-report", "--project", given, "--",
        sys.executable, "-c", "open('ran', 'w').close()", "{reads}",
    ]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("vouch-mk2: evidence.reads-report-invalid")
    assert not (project / "ran").exists()
