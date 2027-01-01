# reads-report@1 acceptance pack

**Owner:** Claude (acceptance owner). **Implementer:** Sol, who may not edit this file,
`tests/test_reads_report.py`, `packs/reads-report-1.effects.json` or
`packs/reads-report-1.evidence.json`.
**Decision:** D-64. **Seams (D-44):** the CLI on scratch projects that are Git repositories
(`init`, the lifecycle, `record-evidence --json` receipts as the oracle for recorded digests,
`show-evidence`, `check`, `merge`), in process and, for the FIFO case, as a subprocess with a
timeout; a child command the test writes itself, which writes the path list it is told to write;
the stored object's bytes, read from the store; `decide()` on a snapshot; the strict codec
(`decode_event_record`/`encode_event_record`, `decode_evidence_event`/`encode_evidence_event`)
with literal format-3 bytes from the code before this unit; the library write
`vouch_mk2.verify.record_evidence`, standing for a writer that skipped the policy; the MCP server
(`vouch_mk2.mcp.serve`); mk2's own two scripts run as subprocesses; the text of `docs/*.md`.
**Effects:** `packs/reads-report-1.effects.json`. **Evidence policy:**
`packs/reads-report-1.evidence.json` requires JUnit reports (D-54).

## Promise

**Recording.** `record-evidence ... --reads-report [--project PATH] ... -- <argv>` requires the
literal token `{reads}` exactly once in the child argv, as a whole argument or inside one, and a
project (`--project`, default the current directory) that is a directory inside a Git work tree
(`git rev-parse --is-inside-work-tree` must print `true`).
Both are checked before the child starts. The child gets the token replaced by a path that does
not exist yet, in a private directory made and removed exactly as D-52's is; with `--junit-report`
too, both paths are in one directory. The stored command line keeps the literal token, after redaction as in D-52. Without
the option `{reads}` is passed on as it is. A child killed by a signal is refused as today.

**The report.** A sequence of paths, each followed by a NUL byte; at least one; none empty. It is
opened without following a symlink and without blocking, must be a regular file, and at most the
store's artifact bound plus one byte is read. More than 1,000,000 distinct paths are refused
before any is looked up. A relative path is taken from the directory `record-evidence` ran in.
A token error, an unusable project, a failing Git command, or a missing or malformed report
refuses the recording: exit 2, no receipt, a stderr line starting
`vouch-mk2: evidence.reads-report-invalid`, no record and no object written. The child's own
output goes where it goes today.

**What is stored.** After the child exits, each listed path is resolved through symlinks, and the
distinct results are sorted into classes, the first that applies:

1. outside the (resolved) project: `outside`;
2. in the store directory given by `--root`, by directory identity whatever its spelling: `store`;
3. a directory: skipped, not counted;
4. missing, or its path or kind cannot be examined: `unreadable`;
5. tracked by Git (its project-relative path is exactly a name `git ls-files` lists for the
   project after the child exited): its project-relative path with the SHA-256 of its content, or
   `unreadable` if it is not a regular file, cannot be read, or has a name the store's path rules
   (`RelPath`) refuse;
6. reported by Git as untracked and not ignored: `untracked`;
7. anything else: `ignored`. This includes files in `.git`, in a submodule or nested repository,
   and under a spelling that differs from Git's by case or Unicode normalisation.

Only a file in class 5 is opened, and never by blocking on it. The object is
`{"files": {path: sha256}, "unlisted": {"ignored", "outside", "store", "unreadable",
"untracked"}}` in canonical JSON, in its own digest domain, decoded strictly (sorted unique valid
paths, 64-hex digests, non-negative integers that are not booleans, exactly these keys). An
encoded object over the artifact bound refuses the recording as above. For a listed file in
another class the report adds only a count to the store, never its name or hash (the command line
and JUnit IDs are stored by their own rules). The names of untracked files go to stderr, at
most ten and the number of the rest, quoted when not printable; ignored files are not named.
Git is asked without the repository-selecting variables in its environment (those
`git rev-parse --local-env-vars` lists, except the `GIT_CONFIG*` ones, which CI uses for
`safe.directory`), so they cannot make an ignored file look tracked; the child's environment is
unchanged. Only Git's stdout is read as names, so trace output on stderr is never one.

**Evidence format 4.** A record with a reads report has `evidence_format` 4, a `reads_report`
digest, and a `test_report` that is a digest or empty. Records without one keep formats 2 and 3
byte-for-byte, in their evidence objects and event-log records, and every older record decodes,
re-encodes and replays as before. `decide` refuses a format-4 record without a valid
`reads_report` or with an invalid nonempty `test_report`, and an older format with a
`reads_report`. Receipts show `reads_report` (empty for formats 2 and 3). Every format-4 record in
a chain must have its reads object resolve and decode strictly, otherwise the chain is unreadable,
as for test reports. Merges bring the objects.

**Bound commands (D-54).** A policy file's `command` may contain `{reads}` at most once
(`pack.evidence-policy-invalid` otherwise); a pack frozen by an older release whose command
repeats it still decodes, and the token stays literal there. For a unit whose bound command
contains `{reads}` exactly once, `--reads-report` is
required for every kind, refused before launch with `evidence.reads-report-required` after the
existing policy refusals, leaving the store files unchanged, and `check.evidence-chains` fails a
current-set record without one, naming that code. `reports: "required"` still means JUnit only.

**Reporting.** Every record in `show-evidence` has `reads_report`, and every unit has `reads`,
which is `null` unless D-49 marks a GREEN that counts and it has a reads report. Otherwise:

```json
{"compared_with_red": true, "listed": 5,
 "unlisted": {"ignored": 0, "outside": 0, "store": 0, "unreadable": 0, "untracked": 1},
 "unbound": [{"path": "tests/conftest.py", "since_red": "changed", "test_side": true}]}
```

`listed` and `unlisted` are the GREEN report's. `unbound` lists, sorted by path, each file in
either report whose path is in no current pack of a non-superseded unit. `compared_with_red` is
whether the counted RED has a reads report; if it has, `since_red` is `changed` (in both, other
hash), `unchanged`, `added` (GREEN's only) or `removed` (RED's only); if not, only GREEN's files
are listed and `since_red` is `""`. `test_side` is true for a file below the directory of one of
the unit's own bound test files, unless that directory is the project root, and for a file with
one of these names anywhere: `conftest.py`, `pytest.ini`, `.pytest.ini`, `pyproject.toml`,
`setup.cfg`, `tox.ini`, `package.json`, or a name starting `jest.config.`, `vitest.config.` or
`vite.config.`.

The text form adds, after the `tests:` line if there is one and before the notes, in this order
and each only when it applies:

```text
  reads: 5 listed by GREEN's report, 4 bound by no active pack
  reads: RED has no reads report to compare with
  reads: 2 unbound changed since RED's report (test side: tests/conftest.py)
  reads: 1 unbound only in GREEN's report (test side: tests/data/golden.json)
  reads: 1 unbound only in RED's report (test side: pyproject.toml)
  reads: 1 untracked by Git, counted but not named
```

The first line always appears with a report, and its second number leaves out removed files. The
parenthesis is left out when none of the counted files is test-side; it names at most ten, then
`, and N more`. A name with a non-printable character is shown as a JSON string. The comparison
changes no note, gate, check, refusal or exit code. The MCP `evidence` tool returns the same
object.

**mk2's recorder.** `scripts/reads_hook/sitecustomize.py`, put on `PYTHONPATH`, appends to the file
named by `READS_OUT` the absolute path of each file Python's `open` audit event shows being opened
for reading after the hook is installed, whether or not the open succeeds; child Python processes
that inherit the environment append to the same file. A relative path in an `os.open` event is
left out, because the event does not say which directory it is relative to. Without `READS_OUT`,
or when that file cannot be opened for appending without blocking, it does nothing and prints
nothing.
`scripts/unbound_reads.py PYTEST_ARGUMENT...`, run in the project, runs pytest with those
arguments through the hook, without writing bytecode, and prints to stdout, one per line, sorted,
the files it read outside `.vouch` and `src/` that Git tracks, or reports as untracked and not
ignored (a new pack's fixtures are untracked before the freeze), and that no current pack of a
non-superseded unit in `.vouch` binds. It stores nothing. A
name with a non-printable character is printed as a JSON string. Pytest's own output and
`N more under src/` go to stderr. It exits with pytest's status.

## Requirements

Each test fails before the change because `record-evidence` has no `--reads-report` option (so
argparse exits 2 without the refusal code), the receipt, record or unit lacks the new key,
`{reads}` has no meaning in a policy, `EvidenceEvent` has no `reads_report`, the scripts do not
exist, or the docs lack the text. The guards pass before and after: the second records and checks
a unit whose pack, bound by the code before this unit, repeats `{reads}`.

- **R1 — What is stored.** `test_tracked_files_are_stored_with_hashes_and_the_rest_are_counted`,
  `test_the_project_defaults_to_the_current_directory` (also a project below the repository's
  top), `test_git_variables_cannot_make_an_ignored_file_look_tracked`,
  `test_a_tracked_name_or_file_vouch_cannot_store_is_counted_as_unreadable`,
  `test_vouch_opens_no_untracked_file` (also a file the child unstages and a literal `*.py`),
  `test_the_store_is_recognised_under_another_spelling_of_its_root`, `test_untracked_names_go_to_stderr_cut_and_quoted`.
- **R2 — Private path.** `test_both_reports_share_one_private_directory_vouch_removes`.
- **R3 — Without the option.** `test_without_the_option_records_keep_their_format_and_bytes`.
- **R4 — Refusals.** `test_a_bad_report_or_token_refuses_and_writes_nothing` (10 cases),
  `test_a_report_at_the_size_bound_with_repeated_paths_is_accepted`,
  `test_a_project_git_does_not_manage_is_refused_before_the_command_starts`,
  `test_a_fifo_in_place_of_the_report_is_refused_without_blocking`,
  `test_a_child_killed_by_a_signal_is_refused_with_its_report`.
- **R5 — The comparison.**
  `test_unbound_files_are_compared_with_red_and_test_side_changes_are_named` (a `conftest.py` that
  patches the code under test is named; publication at `standard` still succeeds),
  `test_nothing_changed_gives_one_line`.
- **R6 — Only the counted pair.** `test_only_the_counted_pair_is_compared`.
- **R7 — Bound, test side, text limits.**
  `test_any_active_pack_binds_and_a_superseded_one_does_not`,
  `test_the_test_side_is_the_bound_tests_directories_and_runner_configuration` (3 cases),
  `test_long_lists_are_cut_and_odd_names_are_quoted`.
- **R8 — Bound commands.** `test_a_bound_command_with_the_token_requires_the_option`,
  `test_check_fails_a_record_that_skipped_the_bound_option`,
  `test_a_policy_file_may_hold_the_token_once_and_reports_still_mean_junit`.
- **R9 — Records elsewhere.**
  `test_a_missing_or_corrupt_reads_object_makes_the_chain_unreadable` (2 cases),
  `test_a_merge_brings_the_reads_objects` (2 cases), `test_the_mcp_evidence_tool_shows_the_reads`,
  `test_decide_accepts_only_well_formed_format_four`,
  `test_the_stored_object_is_canonical_and_strictly_decoded`
  (`vouch_mk2.store.codec.decode_reads_report(data)`, raising `StoreError`).
- **R10 — mk2's scripts.**
  `test_the_python_recorder_lists_what_a_process_and_its_children_read`,
  `test_the_python_recorder_never_breaks_the_command`,
  `test_the_owner_script_lists_unbound_files_before_a_freeze` (2 cases).
- **R11 — Docs.** `test_docs_state_what_the_reads_report_proves`.
- **Guards.** `test_guard_the_fixtures_record_evidence_today`,
  `test_guard_a_repeated_token_bound_before_stays_literal`, and the root-spelling test above where
  the filesystem is case-sensitive (it skips).

## Ground rules

- **Code.** Pure code stays pure (D-1): the comparison and the test-side rule belong with the
  `show-evidence` projection and receive decoded reports and bound paths; Git, file and process I/O
  stay in the CLI and the store. Share `git_merge._git_output`'s bounded Git call rather than
  writing a second one; it merges stderr into stdout today, which this unit must not read as names. Pass a new argument to `vouch_mk2.verify.record_evidence` only when there is
  a reads report (an existing test replaces that function). No change to any gate, `next`,
  `status`, the state format or the formal universes. Python 3.14, no new dependency.
- **Fallout (owner's).** `show-evidence@1`'s and `test-sets@1`'s frozen tests pin exact
  `show-evidence --json` keys and will fail. The owner adapts and rebinds them; Sol lists each such
  failure in the DONE file and does not edit them.
- **Docs.** The R11 sentences in `docs/claim-boundary.md`'s Evidence section, with the older-release
  boundary and the gaps (programs the recorder does not see, files looked for and not found,
  hashes taken after the exit, a tracked file edited to hold a secret is hashed);
  `docs/schemas.md`'s `show-evidence --json` and receipt sections from real output;
  `docs/errors.md` for both refusals; `docs/commands.md` regenerated; `docs/method.md` §1, one
  sentence that the owner runs `scripts/unbound_reads.py` before the freeze and binds any fixture
  that holds expected results. Keep every pinned phrase.
- **Out of scope.** Requiring a reads report by policy or tier; changes after GREEN; recorders for
  other languages; matching a file under a spelling that differs from Git's by case or Unicode
  normalisation (it is counted, never stored); reusing results.

## Limits (convergence bound, set before review)

A review blocks only on: a stored, counted, compared, named or displayed value that differs from
the Promise for a report the child can write; any stored trace of a listed file Git does not
track; a listed untracked file opened; a hang, crash, or unbounded read or allocation reachable
from a report; a directory left behind; a format-4 record or reads object that a check,
`show-evidence`, the MCP tool or a merge mishandles; an older record handled differently from
before; a change to a gate or the state format; a recorder that breaks the command it runs in; a
false statement in a changed doc; or a pinned phrase removed. Older releases failing on format-4
records is the declared boundary. Files changing while Vouch classifies them, hand-edited stores
and same-user races are outside it. Wording beyond what the tests pin is a note.
