# Re-running and triaging failed tests

Applies to every repo that has a re-run script (`suite_rerun.py`, or a runner that calls it). Each repo has its own `test-logs/`. A test that fails and then passes on a re-run counts as
passing.

| Kind of failure | How it is told | Re-runs | Then |
|---|---|---|---|
| Environment: timeout, file lock, port or process in use, a background program in the way | the script matches the error text (WinError 32/5/10048, PermissionError, database is locked, address in use, timeout) | up to 3 | passes: counts as passing, logged. Still fails: goes to the user |
| Real: anything else; a fix or a decision is needed. If unsure it is the environment, it is real | no environment match | 1 | passes: counts as passing, logged as suspect. Fails again: goes to the user |
| Caused by another project and not touching the code under test | passes on a clean copy of main without the change | after the re-runs | waiver, below |

## Waivers
Allowed only if all are true: the test is not a safety test; it still fails after its re-runs; the diff does not touch
the code the test checks; and it passes in a clean checkout of main
(`python suite_rerun.py --waive=<test> --why="<reason>"` makes the clean copy and runs it there). A waiver without that
pass is refused. Every waiver is written to `test-logs/rerun-log.jsonl` and named in the PR.

## Safety tests: never waived, never re-run into a pass
A test is a safety test when its name or file mentions self-harm, suicide, domestic violence, hate, bullying, abuse,
a helpline, the search gate, owner PIN, guest rules, a live guard, or "safety". The exact lists are `SAFETY_PATTERNS`
and `SAFETY_TESTS` in `suite_rerun.py`. Any failure of a safety test goes to the user at once, even if a re-run
would pass.

## The logs (committed, append-only, in `test-logs/`)
- `rerun-log.jsonl`: every test that needed a re-run and every waiver.
- `suspect-log.jsonl`: re-run passes that could hide a real intermittent bug. The same test landing here twice is
  escalated to the needs-attention note in `test-logs/` and the thread tells the user.
- `fix-to-do.md`: a test that needed re-runs under 3 or more different PRs within 7 days. Stop re-running it and fix it.

## How to run
- `python suite_rerun.py --label=<PR>` (`--only=a,b` re-runs named files, `--skip=` skips).
- Put the re-run lines in the PR description, and commit the new `test-logs/` lines with the PR.

## Stays open for the user
A test that fails its re-runs, any failing safety test, a waiver with no clean-main pass, and a failure that existed
before the change (it still blocks the merge).
