# Testing rules (all Othos projects)

## 1. Done comes from the user
The user writes "done" in the prompt that starts each piece of work. Your job is to turn it into tests, not to replace it.
- Before building, write a short table: each done line, and the test that will prove it. Anything you cannot test, say so.
- If a done line is vague ("looks good"), test the measurable part and name what the test cannot judge.
- If the user asks you to write the prompt up as a proposal, put the done steps in the proposal and wait for approval.
- A feature counts as tested live only when the user has watched it run on the PC. Code tests alone are "tested, not
  tried on screen".

## 2. Outside-in
Test the way the user meets the program: the buttons and words on screen, the command line, the file that comes out.
- Press controls by the words printed on them, so any layout passes if it uses those words.
- Check the real result: the file exists, the task is queued with exactly the typed words, the link opens something.
- Inner-function tests are welcome as extra, never as the only proof.

## 3. Must match and must not match
Every rule, guard or filter gets cases that must trigger it and cases that must not. A guard that catches everything
is as broken as one that catches nothing.

## 4. Saved baselines
When a change must leave behaviour alone, save today's outputs before editing (sentences, commands, results) in a
`baseline.json`, and compare after. A diff is a finding, not noise.

## 5. See it fail first
A new test must fail on the old code (or on a deliberately broken copy) before it counts. A test that has never
failed has not been shown to test anything.

## 6. Safety tests
Tests that guard self-harm, domestic violence, hate, bullying or similar protective behaviour, the search gate, owner
checks, guest rules and anything protecting the live Othos are safety tests. They are never waived and never re-run
into a pass. If in doubt, it is a safety test. Details: `rerun-triage.md`.

## 7. Never flash the screen (safety)
Fast flashing can trigger seizures.
- A test that shows a window runs on a hidden Windows desktop (CreateDesktop, then CreateProcess with lpDesktop),
  never on the user's own. "Off screen" is not enough: a program can move its window back, take focus or show on the
  taskbar. Never loop a window test on the user's desktop. If a test needs the real screen, ask the user first.
- Console programs a test starts run with no window (CREATE_NO_WINDOW).
- Prove it: a watcher looks for new windows of that program on the user's desktop and sees none. Say what it watched.
- Nothing shipped flashes or strobes.

## 8. Reporting a test result
- Say what you ran, on which copy and commit, the result, and the time.
- "All pass" only after every test ran; otherwise "N of M".
- Separate yes/no facts: built, tested (which copy), tried on screen (by whom), committed, pushed. An automatic test is
  never "tried on screen".
- A failure called "old" or "known" needs a cause or a decision.

## 9. Do not touch what is live
Tests use throwaway copies and made-up data. Never close or restart the user's running apps, touch live Othos code,
call a real model or use real keys in a test without the user's word.

## 10. Where the tests live
Each repo keeps its own tests in `tests/` and its own re-run log in `test-logs/`. The test of a piece of work goes in
the same PR as the piece.
