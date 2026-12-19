"""The Smithy's self-diagnosis, step 1. Plain code: no model, no tokens.

- A history per task (drafts\\smithy\\NNNNN-history.jsonl), one JSON line per event, kept across runs and restarts
  (the log rotates). Only file and test names, rule codes, counts and short assertion lines go in, through
  redact(): never file contents, prompts or keys.
- Detectors over it, for the result's "Self-check" section:
  stuck tests (the same test failing run after run; task 56), no progress (check
  rounds that leave the same things missing and the same problems), and unchecked rules (a request sentence with
  "only if", "never", "not"... that no lettered check covers).
"""
from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path

_RULE_WORDS = re.compile(r"(?i)\b(only if|only when|never|not|no|must|exactly|at most|at least|without|unless)\b")
_STOP = set("the a an and or of to in is it its it's be for on as by with that this these those from at are was "
            "one each any all into than then when only if never not no must exactly most least without unless "
            "file files says say".split())
_CHECKS = re.compile(r"(?is)\bchecks?\s*:")


def _redact(text: str) -> str:
    try:
        from smithy_jobs import redact          # the same hiding as everything sent out
        return redact(text)
    except Exception:
        return text


_TESTS: set[str] = set()


def know_tests(names) -> None:
    """The names of this build's own tests: written in the history as they are, never hidden as a key, so the next task
    can match a failure with its earlier one (task 83). Only whole texts that are exactly such a name, in plain small
    letters and no run that could be a key."""
    _TESTS.clear()
    _TESTS.update(n for n in names if re.fullmatch(r"test(?:_[a-z0-9]+)+", n)
                  and all(len(x) <= 20 and not re.search(r"[0-9][a-z]+[0-9]+[a-z]", x) for x in n.split("_")))


def _clean(value):
    """Every text in an event hidden (redacted) on its own, and anything UTF-8 can't hold (a lone surrogate from a
    test's output) replaced, so neither can break the line."""
    if isinstance(value, str) and value in _TESTS:
        return value
    if isinstance(value, str):
        return _redact(value).encode("utf-8", "replace").decode("utf-8")
    if isinstance(value, dict):
        return {(_clean(k) if isinstance(k, str) else str(k)): _clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_clean(v) for v in value]
    return value if value is None or isinstance(value, (bool, int, float)) else _clean(str(value))


def record(path: Path | None, kind: str, **fields) -> None:
    """One event to the task's history; never fails the task, and never loses the event without a trace: each text is
    hidden on its own, then the whole line once more; a line that still can't be written goes in short (kind, status,
    failing tests). The judging and the test locks read these, so no Sandbox run may go unwritten (task 74)."""
    if path is None:
        return
    event = {"ts": round(time.time(), 1), "kind": kind, **fields}
    try:
        clean = _clean(event)
        text = json.dumps(clean, ensure_ascii=False)
        try:
            names = sorted({n for n in _TESTS if f'"{n}"' in text})           # this build's own test names stay
            for i, n in enumerate(names):
                text = text.replace(f'"{n}"', f'"~t{i}~"')
            text = _redact(text)
            for i, n in enumerate(names):
                text = text.replace(f'"~t{i}~"', f'"{n}"')
            text = json.dumps(json.loads(text), ensure_ascii=False)            # a secret split across fields too
        except ValueError:                                                    # hiding broke the line: fields are hidden
            text = json.dumps(clean, ensure_ascii=False)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text + "\n")
    except Exception as e:
        try:
            short = {k: _clean(event[k]) for k in ("ts", "kind", "status", "failing") if k in event}
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({**short, "record_error": type(e).__name__}) + "\n")
        except Exception:
            pass


def read(path: Path | None) -> list[dict]:
    out = []
    try:
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    except (OSError, TypeError):
        pass
    return out


def commit(folder: Path) -> str:
    """The Smithy's own code version (git), so a run can be told apart from one on older code."""
    try:
        r = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=folder, capture_output=True, text=True,
                           timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return r.stdout.strip()
    except Exception:
        return ""


def problem_codes(problems: list[str]) -> list[str]:
    """"test_a.py line 49: F821 Undefined name `List`" -> "test_a.py F821"; others -> file and their first words."""
    out = []
    for p in problems:
        m = re.match(r"(\S+) line \d+: (?:pyright: )?([A-Z]+\d+)?", p)
        if m:
            rest = p.split(": ", 1)[-1].removeprefix("pyright: ")
            out.append(f"{m.group(1)} {m.group(2) or ' '.join(rest.split()[:5])}")
        else:
            out.append(" ".join(p.split()[:5]))
    return sorted(set(out))


def assertions(output: str) -> dict[str, str]:
    """{failing test name: its assertion line} from unittest or pytest output ("AssertionError: 2 != 3")."""
    found, current = {}, ""
    for line in (output or "").splitlines():
        m = re.match(r"^(?:FAIL|ERROR): (\w+)", line)
        if m:
            current = m.group(1)
            continue
        m = re.match(r"^\s*(\w*(?:Error|Exception)\b.*)$", line)
        if current and m and current not in found:
            found[current] = m.group(1)[:120]
    return found


# ---------------------------------------------------------------- detectors
def stuck_tests(events: list[dict], at_least: int = 2) -> list[dict]:
    """Tests that failed in the last `at_least` or more Sandbox runs in a row: [{"test", "runs", "asserts"}]."""
    runs = [e for e in events if e.get("kind") == "sandbox" and e.get("status") in ("failed", "passed", "timeout")]
    names = {t for e in runs for t in (e.get("failing") or [])}
    out = []
    for name in sorted(names):
        streak, said = 0, []
        for e in reversed(runs):
            if name not in (e.get("failing") or []):
                break
            streak += 1
            said.append((e.get("asserts") or {}).get(name, ""))
        if streak >= at_least:
            out.append({"test": name, "runs": streak, "asserts": [s for s in reversed(said) if s]})
    return out


def _signature(e: dict) -> tuple:
    return tuple(sorted(e.get("missing") or [])), tuple(e.get("problems") or [])


def progressed(events: list[dict]) -> bool:
    """Whether this run's last check round put right something the one before found (a missing item or a build
    problem gone), while something is still left to fix (task 59)."""
    run = []
    for e in events:
        if e.get("kind") == "run":
            run = []
        elif e.get("kind") == "check":
            run.append(e)
    if len(run) < 2:
        return False
    before = set(run[-2].get("missing") or []) | set(run[-2].get("problems") or [])
    now = set(run[-1].get("missing") or []) | set(run[-1].get("problems") or [])
    return bool(now) and bool(before - now)


NO_GAIN_LIMIT = 25      # kept fixes, over the whole task, with no better check or test result


STALL_ROUNDS = 4         # Sandbox runs in a row that don't beat the best one (stall_rounds in smithy.json)


def rank_of(unloaded: int, failing: int, passed: int) -> tuple[int, bool, int, int]:
    """A Sandbox run's place; lower is better: test files that couldn't load, then anything failing at all, then the
    MORE checks passing, then the fewer failing. A run that stops early has few failures and few passes, so failures
    alone rank it too high (task 125). Where nothing names its passes, `passed` is 0 and the failures decide."""
    return int(unloaded), failing > 0, -int(passed), int(failing)


def run_score(e: dict) -> tuple[int, bool, int, int]:
    """`rank_of` for a Sandbox run's history line. Lines from before these were kept count their failing names."""
    return rank_of(e.get("unloaded") or 0, int(e.get("checks", len(e.get("failing") or []))), e.get("passed") or 0)


def rounds_without_gain(events: list[dict]) -> int:
    """How many Sandbox runs in a row haven't beaten the best one, over every run of the task since the last
    "continue --force" (a "forced" line), so runs that spend tokens on the same tests are seen (task 68)."""
    start = max((i for i, e in enumerate(events) if e.get("kind") == "forced"), default=-1) + 1
    best, since = None, 0
    for e in events[start:]:
        if e.get("kind") == "sandbox" and e.get("status") in ("passed", "failed"):
            n = run_score(e)
            if best is None or n < best:
                best, since = n, 0
            else:
                since += 1
    return since


def kept_without_gain(events: list[dict]) -> int:
    """How many fixes were kept since the task last got better: fewer failing tests in a Sandbox run, or fewer
    missing items plus build problems in a check round. Over the whole task, every run of it (task 67)."""
    best_tests = best_check = None
    since = 0
    for e in events:
        kind = e.get("kind")
        if kind == "sandbox" and e.get("status") in ("passed", "failed"):
            n = run_score(e)
            if best_tests is None or n < best_tests:
                best_tests, since = n, 0
        elif kind == "check":
            n = len(e.get("missing") or []) + len(e.get("problems") or [])
            if best_check is None or n < best_check:
                best_check, since = n, 0
        elif kind == "fix" and e.get("kept"):
            since += 1
    return since


def no_progress(events: list[dict]) -> int:
    """How many check rounds in a row, at the end of this run, found exactly what the one before found (missing
    items and build problems), while there was something to fix. 0 = progress (or nothing left)."""
    run = []
    for e in events:
        if e.get("kind") == "run":
            run = []
        elif e.get("kind") == "check":
            run.append(e)
    n = 0
    for a, b in zip(reversed(run[:-1]), reversed(run[1:])):
        if _signature(a) != _signature(b) or b.get("files") == a.get("files") or not any(_signature(b)):
            break
        n += 1
    return n


def _words(text: str) -> set[str]:
    """The words that count, a plural read as its singular ("checks" = "check", "lines" = "line"; task 91). "class",
    "this", "is" stay as they are."""
    return {w[:-1] if len(w) >= 4 and w.endswith("s") and not w.endswith(("ss", "us", "is")) else w
            for w in re.findall(r"[a-z][a-z0-9_]+", text.lower()) if w not in _STOP and len(w) > 2}


def unchecked_rules(items: dict[int, str], limit: int = 8) -> list[str]:
    """Request sentences that set a rule ("only if", "never", "not", "must"...) and that no lettered check of the
    same item shares two or more words with: rules nothing tests. Items with no "Checks:" line are left out (they
    have no lettered checks to compare)."""
    out = [f"{n}: {s}" for n, text in items.items() for s in rules_of(text)]
    return out[:limit]


# "Two tests that never run": what's wrong with the test run, not a rule of the program a test could check (task 81)
_RUN_FAULT = re.compile(r"(?i)\btests?\b[^.;]*\b(?:never|don't|doesn't|do not|does not) runs?\s*(?:$|[.;:(,])"
                        r"|\brunner\b[^.;]*\b(?:never|doesn't|does not) (?:sees?|finds?|runs?) (?:them|it|those|these)\b")


# A rule about how the tests themselves are written ("New tests don't reload the program's modules", "It is the only
# change to test_academy.py, with no commented copy"): no honest test can check it, so it's checked by code (the
# writer's guard, the one-line lock) and never asked for as a test: such a test searches its own file and can never
# pass (fix 9k, task 97)
# (a bare "Tests never run code outside the folder." stays a rule: what tests may do, which a test can show; only the
# request's new tests, named so, are about how this task's tests are written)
_TEST_RULE = re.compile(
    r"(?i)^(?:\*\*)?(?:the\s+|all\s+|every\s+|any\s+)?(?:new|request)\s+tests?\s+"
    r"(?:don'?t|do\s+not|never|must\s+not|may\s+not|should\s+not|change\s+settings|only)\b"
    r"|^(?:\*\*)?no\s+(?:new\s+)?test\s+(?:reads?|lists?|writes?|changes?|uses?|calls?|touches?)\b"
    r"|\b(?:it|this|that)\s+is\s+the\s+only\s+change\s+to\s+`?test_\w+\.py\b"
    r"|\bno\s+commented\s+copy\b")


def is_test_rule(sentence: str) -> bool:
    """A request rule about how the tests themselves are written (fix 9k), not about the program."""
    return bool(_TEST_RULE.search(" ".join((sentence or "").split()).strip(" -")))


def test_rules_of(text: str, limit: int = 6) -> list[str]:
    """The rules of one item that are about the tests themselves (fix 9k): the same sentences rules_of reads, kept
    apart. The report names them; The Smithy's own guards check what they can."""
    return rules_of(text, limit, tests_only=True)


def rules_of(text: str, limit: int = 6, tests_only: bool = False) -> list[str]:
    """One item's rules that none of its lettered checks covers (at most `limit`, 160 characters each); [] when the
    item has no "Checks:" line. The checklist asks for each to be shown in the code (task 56).
    A rule about the tests themselves (fix 9k) is left out; `tests_only` gives only those instead."""
    try:
        from smithy_jobs import sub_points
    except Exception:
        return []
    subs = sub_points(text)
    if not subs:
        return []
    body = _CHECKS.split(text)[0]
    checks = [_words(v) for v in subs.values()]
    out = []
    # an item's own Markdown heading names the change, it isn't a rule (task 60)
    body = re.sub(r"(?m)^[ \t]*#{1,6}[^\n]*$", "", body)
    quoted = [set(_QUOTED.findall(v)) for v in subs.values()]
    for s in re.split(r"(?<=[.;])\s+|\n+", body):
        s = " ".join(s.split()).strip(" -")
        if len(s) < 20 or not _RULE_WORDS.search(s) or _RUN_FAULT.search(s):
            continue
        # not rules (task 90): a lead-in to the rules under it ("The rule ... now held to exactly:") and a
        # verdict on the tests ("The test is wrong, not the code."), which no test can check
        if s.endswith(":") or _VERDICT.search(s):
            continue
        # a rule whose quoted values a lettered check quotes too is that check's (task 90: "one capital word ("Help")
        # is not one" is check (a)'s "Help")
        mine = set(_QUOTED.findall(s))
        if mine and any(mine <= q for q in quoted):
            continue
        if is_test_rule(s) != tests_only:
            continue
        if not any(len(_words(s) & c) >= 2 for c in checks):
            out.append(s[:160])
    return out[:limit]


_QUOTED = re.compile(r'["“]([^"“”\n]{1,80})["”]')
_VERDICT = re.compile(r"(?i)^(?:so\s+)?(?:the|this|that|these|those|its|their)\s+(?:tests?|code)\s+(?:is|are)\s+(?:wrong|right|correct)"
                      r"(?:,?\s+(?:and\s+)?not\s+the\s+(?:tests?|code))?\s*[.;]?$")


def self_check(events: list[dict], items: dict[int, str]) -> list[str]:
    """Plain lines for the result's "Self-check" section; [] when nothing was found."""
    lines = []
    # tests set aside in the last run are left alone, so nothing is judged or fixed for them (task 83)
    left, sandboxes = set(), [i for i, e in enumerate(events) if e.get("kind") == "sandbox"]
    for e in events[sandboxes[-1]:] if sandboxes else []:
        left |= set(e.get("tests") or []) if e.get("kind") == "set_aside" else set()
    for s in stuck_tests(events):
        lines.append(f"{s['test']} has failed in {s['runs']} test runs in a row"
                     + (f" ({', then '.join(s['asserts'][-4:])})" if s["asserts"] else "")
                     + (": it failed before this task, which isn't about it, so it was left as it is." if s["test"] in left else
                        ": The Smithy judges it against the request (the test or the code is wrong) and fixes that side."))
    n = no_progress(events)
    if n:
        lines.append(f"the last {n + 1} checks found the same changes missing and the same build problems, though "
                     f"the files changed: the fixes aren't reaching the cause.")
    rules = unchecked_rules(items)
    if rules:
        lines.append("these rules in the request aren't covered by any lettered check, so the checklist asks for a "
                     "test that checks each: " + "; ".join(rules))
    about_tests = [f"{n}: {s}" for n, text in items.items() for s in test_rules_of(text)][:8]
    if about_tests:
        lines.append("these rules are about how the tests themselves are written, so no test is asked for them; The "
                     "Smithy's own guards check what they can (no folder change, no module reload, no clear=True, a "
                     "setting put back, no test reading its own file, a file held to the one line the request gives): "
                     + "; ".join(about_tests))
    return lines
