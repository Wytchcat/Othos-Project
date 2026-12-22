# Verify a change before calling it done

"The tests pass" is not enough. Run the part you changed the way a user would, make something that should fail
fail, and show the output. This is the general method; a project may add its own steps in its own skill.

## Rules before you start
- **Use a throwaway clone, never the real run folder.** The program may write a queue, settings or logs next to its code;
  in a clone those land in the clone. Check where it writes before you run it.
- **Test data only.** No real keys, no models, no network calls from the steps. Anything that calls a model or sends
  something outward is not started.
- **Do not start the user's apps, and do not put anything on the user's screen.** Window checks run on a hidden desktop
  (`testing-rules.md`, section 7).
- Never touch live running code, and never restart a running app, without the user's word.

## Steps
1. **Fresh clone.** Clone the repo (and any repo it imports from) into an empty folder. Install the way a new user
   would: the real install command, a clean virtual environment.
2. **Run the real entry point** with made-up input: the command line, the script, the queue. Read what comes out.
3. **Make it fail on purpose.** Feed it something that must be refused or must fail, and see that it is. A check that
   cannot fail proves nothing.
4. **Run the whole suite** (`suite_rerun.py` where the repo has one) and triage failures by `rerun-triage.md`.
5. **Compare to the baseline** where the change must leave behaviour alone.
6. **Say what you did not cover.** A run on Linux cannot cover a Windows window: write "window untested" and do not
   claim it. A test that skipped is not a pass. Count skips.

## What to put in the report
What you ran (commands), on which clone and commit, the output that matters, what failed on purpose and how, how many
tests passed out of how many, what was skipped, what was not covered, and the time.
