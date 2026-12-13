"""What was already failing before a task (code only, no model, nothing sent).

Tests that fail task after task, which no request asks about, would take every fix round and leave every run NOT
COMPLETE, unless something looks across tasks (tasks 68-72).

- known(): tests that failed in the version a task is built on, that its request doesn't ask about, failing in the same
  way and not changed by this task. They get no fix round and don't alone make a task NOT COMPLETE. They're always listed.
- repeats(): tests failing at the end of the last tasks of a project, one after another: somebody has to say whether the
  test or the code is wrong. Asked of whoever runs The Smithy (`smithy.py repeats`), never of the person in a build.
- unproven(): tests The Smithy wrote from a request that have never passed at the end of a task. A mark only: what may
  change a test stays exactly as it was.
"""
from __future__ import annotations

import ast
import builtins
import json
import re
import time
from pathlib import Path

REPEAT_TASKS = 3
_QUOTE = re.compile(r"(?<![A-Za-z0-9])(['\"])(.*?)(?:\1(?![A-Za-z0-9])|$)")
# an order that nothing fails at all. "No test that passed before fails now" and "no new failures" aren't one
_MUST = r"(?:must\s+|should\s+|may\s+|can\s+|has\s+to\s+|have\s+to\s+|(?:is|are)\s+allowed\s+to\s+)?"
_ZERO = re.compile(r"(?i)\b(?:0|zero|no)\s+(?:(?:test\s+)?failures|(?:test\s+)?errors?\s+(?:or|and|nor)\s+failures|"
                   rf"failing\s+tests?|failed\s+tests?|tests?\s+{_MUST}fail(?:s|ing)?)\b|"
                   rf"\bnone\s+of\s+(?:the|its|these|those|our)\s+(?:\w+\s+)?tests\s+{_MUST}fails?\b|"
                   r"\bnothing\s+(?:in\s+(?:the\s+)?(?:\w+\s+)?(?:suite|run|tests)\s+fails\b|fails(?=\s*(?:[.;,)]|$)))|"
                   r"\b(?:whole|full|entire)\s+(?:test\s+)?(?:suite|run)\s+(?:is|runs|stays|must\s+be|should\s+be)\s+"
                   r"(?:all\s+)?(?:green|clean)\b|"
                   r"(?<!not )\b(?:all|every|each)\s+(?:of\s+)?(?:the\s+)?(?:\d+\s+)?tests?\s+"
                   rf"(?:in\s+`?[\w./\\-]+\.py`?\s+)?{_MUST}pass(?:es)?\b(?!\s+(?:in|to|into|on|through)\b)")
# about the tests that passed before, not about every test. "Still pass" is too: a failing test can't still pass
_OLD_ONLY = re.compile(r"(?i)\b(?:that|which)\s+(?:used\s+to\s+|had\s+|were\s+)?pass(?:ed|es|ing)?\b")


def wants_zero(change: str) -> bool:
    """Does the request ask that no test fails at all? (Then nothing that fails is set aside.)"""
    return any(_ZERO.search(s) and not _OLD_ONLY.search(s) for s in re.split(r"(?<=[.;])\s+|\n", change or ""))


def asked_about(name: str, change: str, retests: set[str] = frozenset(), file: str = "") -> bool:
    """Is this test the request's business: named anywhere in it, or one of its own tests it asks to be corrected?"""
    return bool(re.search(rf"(?<!\w){re.escape(name)}(?!\w)", change or "")) or name in retests \
        or ("*" in retests and Path(file).name == "test_request.py")


def calls_named(structures: list[str], change: str) -> set[str]:
    """The functions a test calls that the request names ("record() loses a term" is about test_missing_term, which
    calls record(), though it doesn't name the test: tasks 73 to 79)."""
    called = set(re.findall(r"Call\(func=Name\(id='(\w+)'", " ".join(structures))) - set(dir(builtins))
    return {c for c in called if re.search(rf"(?<![\w.]){re.escape(c)}(?!\w)", change or "")}


def how(assertion: str) -> str:
    """The way a test fails, without what varies from run to run: long quoted text, numbers, addresses."""
    text = _QUOTE.sub(lambda m: m.group(0) if len(m.group(2)) <= 20 and m.group(0).endswith(m.group(1)) else "'..'",
                      str(assertion or ""))
    return " ".join(re.sub(r"0x[0-9a-fA-F]+|\d+", "#", text).split())[:80]


def _funcs(text: str) -> dict[str, list[str]]:
    """Every test function by name, as its structure (comments and layout don't count); a name can be there twice."""
    out: dict[str, list[str]] = {}
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return out
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test"):
            out.setdefault(n.name, []).append(ast.dump(n))
    return out


def tests_in(folder: Path | None, is_test) -> dict[str, dict[str, list[str]]]:
    """{test file: {test name: its structure}} for a draft folder."""
    out = {}
    if folder is not None and Path(folder).is_dir():
        for f in sorted(Path(folder).rglob("*.py")):
            if is_test(f.name):
                try:
                    out[f.relative_to(folder).as_posix()] = _funcs(f.read_text(encoding="utf-8-sig", errors="replace"))
                except OSError:
                    continue
    return out


def last_failures(events: list[dict]) -> dict[str, str] | None:
    """{test: how it failed} at a task's last Sandbox run; None when it had none. A run written down without the
    assertions (the run again after files were put back) takes each from the latest run that has it."""
    runs = [e for e in events if e.get("kind") == "sandbox" and e.get("status") in ("failed", "passed")]
    if not runs:
        return None
    out = {}
    for name in runs[-1].get("failing") or []:
        said = next((e["asserts"][name] for e in reversed(runs) if name in (e.get("asserts") or {})), "")
        out[name] = said
    return out


def fail_lines(output: str, funcs: dict[str, tuple[int, int]]) -> dict[str, int]:
    """{test: which of its own lines failed, counted from its `def`}, from a run's report (or a result that quotes one).
    `funcs`: {test: (its first line, its last)} in that version. A test with two reports, or a line outside it, isn't there."""
    seen: dict[str, set[int]] = {}
    for m in re.finditer(r'File "[^"\n]*?([\w.-]+\.py)", line (\d+), in (test\w*)', output or ""):
        name, line = m.group(3), int(m.group(2))
        if name in funcs and funcs[name][0] <= line <= funcs[name][1]:
            seen.setdefault(name, set()).add(line - funcs[name][0])
    return {n: next(iter(at)) for n, at in seen.items() if len(at) == 1}


def test_lines(folder: Path | None, is_test) -> dict[str, tuple[int, int]]:
    """{test: (its first line, its last)} for a draft folder; a name in two places isn't there."""
    out: dict[str, tuple[int, int]] = {}
    twice: set[str] = set()
    if folder is not None and Path(folder).is_dir():
        for f in sorted(Path(folder).rglob("*.py")):
            if not is_test(f.name):
                continue
            try:
                tree = ast.parse(f.read_text(encoding="utf-8-sig", errors="replace"))
            except (OSError, SyntaxError, ValueError):
                continue
            for n in ast.walk(tree):
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test"):
                    if n.name in out:
                        twice.add(n.name)
                    out[n.name] = (n.lineno, n.end_lineno or n.lineno)
    return {n: at for n, at in out.items() if n not in twice}


def further(name: str, before: str, said: str, at_then: dict[str, int] | None, at_now: dict[str, int] | None) -> bool:
    """A test that failed an assertion before and now fails one further on: it gets past the old place, so it isn't a
    new failure (task 83)."""
    if not (at_then and at_now and name in at_then and name in at_now):
        return False
    return all(str(x).startswith("AssertionError") for x in (before, said)) and at_now[name] > at_then[name]


def known(now: dict[str, str], then: dict[str, str] | None, change: str, retests: set[str],
          tests_now: dict, tests_then: dict, at_then: dict[str, int] | None = None,
          at_now: dict[str, int] | None = None) -> set[str]:
    """Of the tests failing `now` ({name: assertion}), the ones that were failing before this task in the same way (or
    further on: `at_then` and `at_now` say where), that the request doesn't ask about, and that this task didn't change.
    Anything not certain stays a failure of this task."""
    if not then or wants_zero(change):
        return set()
    out = set()
    for name, said in now.items():
        before = then.get(name)
        if not before or not said or how(before) != how(said) and not further(name, before, said, at_then, at_now):
            continue                                               # new, or failing in a new way, or not known how
        here = {f: t[name] for f, t in tests_now.items() if name in t}
        there = {f: t[name] for f, t in tests_then.items() if name in t}
        # changed here, moved, not a test's name at all, or a name in two files (which one failed isn't certain)
        if len(here) != 1 or here != there:
            continue
        if any(asked_about(name, change, retests, f) or calls_named(body, change) for f, body in here.items()):
            continue
        out.add(name)
    return out


_BLOCK = re.compile(r"(?m)^={20,}[ \t]*$")


def without(output: str, names: set[str]) -> str:
    """A unittest run's output with these tests' failure reports left out, so a fix isn't shown them."""
    if not names:
        return output
    parts = _BLOCK.split(output or "")
    kept = [parts[0]]
    for part in parts[1:]:
        m = re.match(r"\s*(?:FAIL|ERROR): (\w+)", part)
        if m and m.group(1) in names:
            tail = re.search(r"(?m)^-{20,}[ \t]*\nRan \d+ tests?", part)     # the totals after the last report stay
            if tail:
                kept.append("\n" + part[tail.start():])
            continue
        kept.append(part)
    return ("=" * 70).join(kept)


_SIDE = {"test": "the test is wrong", "code": "the code is wrong", "later": "left for later"}


def note(names: set[str], never: set[str], onward: set[str] = frozenset(), decided: dict[str, dict] | None = None) -> str:
    """The line the result always carries when tests were set aside. `onward`: those that get further than before.
    `decided`: the project's decisions (`smithy.py repeats ... decide`); a decided test is said as decided, and only the
    others are asked about (task 90)."""
    ruled = {n: (decided or {}).get(n, {}) for n in names}
    ruled = {n: d for n, d in ruled.items() if d.get("side") in _SIDE}
    open_ = sorted(set(names) - set(ruled))
    end = ("Each was decided by the owner, so nothing is asked." if not open_ else
           "Someone has to say whether the test or the code is wrong" + (
               f" for the {len(open_)} not decided yet." if ruled else "."))
    return (f"**Failing before this task, and not asked about ({len(names)}):** "
            + ", ".join(f"`{n}`" + (" (unproven: The Smithy wrote it and it has never passed)" if n in never else "")
                        + (" (gets further than before, and fails at a later line now)" if n in onward else "")
                        + (f" (decided {ruled[n].get('when', '')}: {_SIDE[ruled[n]['side']]})".replace("decided :", "decided:")
                           if n in ruled else "")
                        for n in sorted(names))
            + ". They still fail. No fix round was spent on them, and they don't by themselves make this task not "
            "complete. " + end)


def repeats(tasks: list[dict], decided: dict[str, dict] | None = None, least: int = REPEAT_TASKS) -> list[str]:
    """Tests failing at the end of each of the last `least` tasks that ran tests, oldest first in `tasks`
    ([{"id", "failing": set | None}]; None = it ran none and doesn't count). A decided one isn't asked again unless it
    has passed at the end of a task since."""
    ran = [t for t in tasks if t.get("failing") is not None]
    if len(ran) < least:
        return []
    again = set.intersection(*[set(t["failing"]) for t in ran[-least:]])
    out = []
    for name in sorted(again):
        d = (decided or {}).get(name)
        if d and not any(name not in t["failing"] for t in ran if int(t["id"]) > int(d.get("task", 0))):
            continue
        out.append(name)
    return out


def unproven(tasks: list[dict], names: set[str], wrote: str = "test_request.py") -> set[str]:
    """Of these tests, the ones The Smithy wrote from a request that never passed at the end of a task of the project:
    in a task whose draft holds the test and whose last run could be read, it always failed."""
    out = set()
    for name in names:
        seen = passed = False
        for t in tasks:
            if t.get("failing") is None or wrote in t["failing"]:
                continue                                           # ran none, or its tests couldn't be read
            if name in t.get("tests", {}).get(wrote, {}):
                seen = True
                passed = passed or name not in t["failing"]
        if seen and not passed:
            out.add(name)
    return out


# -- decisions on tests that keep failing ----------------------------------------------------------------------------

def load_decisions(path: Path) -> dict[str, dict]:
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def decide(path: Path, project: str, test: str, side: str, why: str, task: int) -> None:
    """Write down whether a test that keeps failing is wrong, its code is, or it's left for later."""
    if side not in ("test", "code", "later"):
        raise ValueError("say test (the test is wrong), code (the code is wrong) or later (leave it for now)")
    if not why.strip():
        raise ValueError("say why, in a few words")
    all_ = load_decisions(path)
    all_.setdefault(project, {})[test] = {"side": side, "why": " ".join(why.split())[:300], "task": int(task),
                                          "when": time.strftime("%Y-%m-%d %H:%M")}
    Path(path).write_text(json.dumps(all_, indent=2), encoding="utf-8")


def repeats_text(project: str, names: list[str], never: set[str], decided: dict[str, dict]) -> str:
    """`smithy.py repeats`, in plain words."""
    out = []
    if names:
        out.append(f"{project}: {len(names)} test{'s' if len(names) != 1 else ''} failed at the end of the last "
                   f"{REPEAT_TASKS} tasks that ran tests. Decide each before the next run: is the test wrong or the code?")
        out += [f"  {n}" + ("  (unproven: The Smithy wrote it and it has never passed)" if n in never else "") for n in names]
        out.append("  smithy.py repeats TASK decide TEST test|code|later WHY")
    for n, d in sorted(decided.items()):
        out.append(f"  decided {d.get('when', '')}: {n}: {d.get('side')} ({d.get('why', '')})")
    return "\n".join(out) or f"{project}: no test has failed {REPEAT_TASKS} tasks in a row."
