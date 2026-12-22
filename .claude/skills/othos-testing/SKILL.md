---
name: othos-testing
description: The testing rules shared by every project in the Othos family: turn the user's "done" into tests before building, test from the outside, keep saved baselines, triage and re-run failures, verify from a fresh clone, never flash the screen. Use before building anything and again before calling it done.
---

# Othos testing (one skill, the same text in every repo)

The same text is kept in every repo of the Othos family and in the PC's `.claude/skills/othos-testing/`. **Load it from the repo you are working in, or from the PC copy. Do not use a
copy from a project-files folder:** each account that works on this project (several accounts share one PC and the same repos) has its own
project files and cannot see the others', but all of them can read the repos and the PC. If you change this skill, change
it in every repo and on the PC in the same step; the repos are the source, the PC copy follows.

## What is shared and what is not
- **Shared (this skill):** how we test, how failures are triaged, how a change is verified.
- **Not shared:** what "done" means. The user writes the done criteria, in the prompt that starts each piece of
  work (work is built in pieces, so each piece has its own). Each project writes its own when a piece starts.

## Two rules for every project
- **Run `bash scripts/check.sh` before a pull request** (from the repo root; it must end "All checks passed"). What it leaves out still needs its usual run on the PC.
- **Tests are read-only.** Never edit, delete, skip or weaken a test file or test folder to make a check pass. Fix the code; if a test looks wrong, ask the user before touching it. New work still gets new tests. `scripts/check-skip.txt` may list only tests that need Windows or take over 2 minutes, never a failing one, and a PR that adds to it says so.

## The rules
Read `references/testing-rules.md` first. In short:

1. **The user's "done" comes first.** The start prompt says what done is. Turn each line into a test before you build,
   and say which test covers which line. Do not invent your own done steps. If the user asks for the prompt to be
   written up as a proposal, draft the done steps in that proposal and wait for the user's approval.
2. **Test from the outside.** Press the buttons, run the command, read what the user would read. A test that only
   calls an inner function does not prove the feature works.
3. **Every rule gets a "must not match" case** as well as a "must match" case.
4. **Saved baselines.** Before changing behaviour that must stay the same, save today's output (a `baseline.json`) and
   compare after.
5. **Tests fail before they pass.** Show the new test failing on the old code, or on a deliberately broken copy.
6. **Failures are triaged, not shrugged off.** `references/rerun-triage.md`.
7. **Verify from a fresh clone** before saying done: `references/verify.md`.
8. **Never flash the screen.** Window tests run on a hidden desktop, never on the user's own.
9. **Report only what you checked**, with what you ran, the result and the time.

Order of work stays: proposal, the user's approval, build, tests. If every test passes, merge. If any fails, leave the
PR open and report it.
