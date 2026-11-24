"""The Smithy's strategic self-checks (the user, Nov 23 2026: "keep its eye on the long-term eventuality of the program
so that basically any self-correction steps it takes move it forward, not cause it to regress").

A yardstick per build, written when the plan is ready: the project's purpose (its first request, in the person's own
words), the ground the program already holds (the earlier version's passing tests, functions, classes and on/off
checks), the must-nots and The Smithy's bar. Checkpoints after the plan, after each fix round, before the Sandbox run
and before the result measure the work against it: code checks first (exact, free), and a short model check only after
the plan and before the result, which only ever adds a note. A round that loses ground is undone and the next round is
told why; a second drift in one task stops the fix rounds with a plain explanation. Each task's numbers go to the
benchmarks log, and `smithy.py scorecard` compares tasks so improvement overall can be seen.

No secrets, no network of its own; the model check goes through the task's own chat (its own provider chain).
"""
from __future__ import annotations

import ast
import json
import re
from pathlib import Path

BAR = ["the safety gate first", "correct code", "no weakened or removed tests", "no getting round an on/off setting",
       "only the files asked for", "the simplest version that does the job"]
DRIFT_STOP = 2                 # drifts in one task that stop the fix rounds
GROWTH_LINES, GROWTH_SHARE = 200, 0.40      # a fix round bigger than this is noted (never undone)
_VERBS = r"(?:remov|delet|drop|retir|renam|replac|merg|get rid of|take out|takes out|taken out)\w*"


def _sj():
    import smithy_jobs                    # lazily: smithy_jobs imports this module
    return smithy_jobs


def _is_test(rel: str) -> bool:
    return _sj()._is_test(rel)


def defs(text: str) -> set[str] | None:
    """The functions and classes a Python file defines (methods as Class.name); None when it doesn't parse."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None
    out: set[str] = set()
    for n in tree.body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out.add(n.name)
        elif isinstance(n, ast.ClassDef):
            out.add(n.name)
            out |= {f"{n.name}.{m.name}" for m in n.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))}
    return out


def flag_funcs(text: str) -> list[str]:
    """The functions that stop early when their on/off setting is off (`if not enabled: return`)."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return []
    sj = _sj()
    return sorted({n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                   and sj._flag_checks(n)})


def asked_away(name: str, change: str) -> bool:
    """The request plainly asks for this function or class to go or change its name ("remove explain()")."""
    short = re.escape(name.split(".")[-1])
    sent = _sj()._SENT
    return bool(re.search(rf"(?i)\b{_VERBS}\b{sent}\b{short}\b|\b{short}\b{sent}\b{_VERBS}\b", change or ""))


def _code_files(folder: Path) -> dict[str, str]:
    out = {}
    for f in sorted(Path(folder).rglob("*.py")):
        rel = f.relative_to(folder).as_posix()
        if "__pycache__" in rel:
            continue
        try:
            out[rel] = f.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
    return out


def yardstick(p: dict, plan: dict, first_request: str, earlier: Path | None,
              earlier_failing: set[str] | None) -> dict:
    """Where the program is heading, written once the plan is ready (code only, no model)."""
    sj = _sj()
    purpose = " ".join((first_request or p.get("request", "")).split())[:600]
    change = p.get("change") or p.get("request", "")
    items = sj.numbered_items(change)
    held_tests: list[str] = []
    features: dict[str, list[str]] = {}
    flags: dict[str, list[str]] = {}
    if earlier is not None and Path(earlier).is_dir():
        held_tests = sorted(sj.protected_tests(Path(earlier), earlier_failing))
        for rel, text in _code_files(Path(earlier)).items():
            if _is_test(rel):
                continue
            names = defs(text)
            if names:
                features[rel] = sorted(names)
            ff = flag_funcs(text)
            if ff:
                flags[rel] = ff
    files = plan.get("files") or []
    return {"purpose": purpose,
            "for": "someone who may be new to code, so the result must be plain, safe and as simple as it can be",
            "asked": [t.split("\n")[0][:200] for t in items.values()] or [" ".join(change.split())[:400]],
            "change": change[:20000],
            "new_build": earlier is None,
            "held_tests": held_tests,
            "earlier_failing": sorted(earlier_failing or []),
            "features": features,
            "flags": flags,
            "in_plan": [f["path"] for f in files],
            "keep": [f["path"] for f in files if f.get("change") == "same"],
            "retests": sorted(sj.request_retests(change)),
            "bar": BAR}


def path_of(results: Path, job_id: int) -> Path:
    return Path(results) / f"{job_id:05d}-yardstick.json"


def save(results: Path, job_id: int, yard: dict) -> None:
    try:
        path_of(results, job_id).write_text(json.dumps(yard, indent=2), encoding="utf-8")
    except OSError:
        pass


def load(results: Path, job_id: int) -> dict | None:
    try:
        return json.loads(path_of(results, job_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _test_asserts(text: str) -> dict[str, int]:
    """Each test's own assertions, not counting a test hidden inside it (it's a test of its own: moving it out is
    fix (b) of task 79's request, and counted here it read as "now checks less", a false drift; Nov 23)."""
    out = {}
    sj = _sj()
    for name, fn in sj._func_nodes(text).items():
        out[name] = sum(1 for n in ast.walk(sj._without_hidden_tests(fn)) if isinstance(n, ast.Assert) or (
            isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr.startswith("assert")))
    return out


def round_drift(yard: dict, before: dict[str, str], after: dict[str, str], free_tests: set[str] = frozenset()) -> list[str]:
    """Why a round of fixes pulled the program backward (none: []), from the code alone: a file changed that the plan
    doesn't list or that the request keeps as it is; a test removed, renamed, made to check less or to skip, that the
    request didn't ask about (`free_tests`: tests judged wrong may change, though never lose a check); a function's
    on/off check got round; a function or class the earlier version had is gone, not asked for and not moved."""
    sj = _sj()
    change = yard.get("change", "")
    keep = set(yard.get("keep", []))
    free = set(yard.get("retests", [])) | set(free_tests)
    held = {rel: set(v) for rel, v in (yard.get("features") or {}).items()}
    everywhere = set().union(*[defs(t) or set() for r, t in after.items() if r.endswith(".py")]) if after else set()
    why = []
    for rel in sorted(after):
        old, new = before.get(rel), after[rel]
        if old is None or old == new or rel.lower().endswith(".md"):
            continue
        # (a file the build holds that the plan doesn't list is The Smithy's own, like test_request.py: not drift)
        if rel in keep:
            why.append(f"it changed {rel}, which the request keeps as it is")
            continue
        if not rel.lower().endswith(".py"):
            continue
        if _is_test(rel):
            # "*": the request asks for its own tests (test_request.py) to be corrected, all of them
            asked = set(yard.get("retests", [])) | (set(_test_asserts(old)) if "*" in yard.get("retests", [])
                                                     and Path(rel).name == sj.REQUEST_TESTS else set())
            gone = [n for n in sj.removed_tests(old, new, change) if n not in free | asked]
            if gone:
                why.append(f"it renamed or took out {', '.join(gone[:4])} in {rel}, which nobody asked for")
            if sj.added_skips(old, new):
                why.append(f"it made a test in {rel} able to skip")
            a, b = _test_asserts(old), _test_asserts(new)
            fewer = [n for n in a if n in b and b[n] < a[n] and n not in asked]
            if fewer:
                why.append(f"{', '.join(fewer[:4])} in {rel} now check{'s' if len(fewer) == 1 else ''} less "
                           "(an assertion was taken out)")
            continue
        bypass = sj.bypasses_flag(rel, old, new)
        if bypass:
            why.append(f"in {rel}, {bypass.split(':')[0]}")
        had, has = defs(old), defs(new)
        if had is not None and has is not None:
            lost = sorted(n for n in (had - has) & held.get(rel, set())
                          if n not in everywhere and not asked_away(n, change))
            if lost:
                why.append(f"{', '.join(lost[:4])} in {rel} {'is' if len(lost) == 1 else 'are'} gone: the earlier "
                           "version had it and the request doesn't ask for it to go")
    return why


def lost_ground(yard: dict, failing_now: set[str], failing_before: set[str] | None) -> list[str]:
    """Tests the earlier version passed that fail now and didn't fail before this round (all of them on the first
    run). A test that failed in the earlier version too is never "lost"."""
    held = set(yard.get("held_tests", []))
    return sorted((set(failing_now) & held) - set(failing_before or set()))


def held_failing(yard: dict, failing_now: set[str]) -> int:
    return len(set(failing_now) & set(yard.get("held_tests", [])))


def rank(yard: dict | None, failing: set[str]) -> tuple[int, int]:
    """A round's place: the earlier version's tests it fails first (ground lost), then all its failures."""
    return (held_failing(yard or {}, failing), len(failing))


def growth_note(before: dict[str, str], after: dict[str, str]) -> str:
    """A note (never an undo) when a fix round grew the code a lot: more than 200 lines and 40%."""
    def lines(d):
        return sum(t.count("\n") + 1 for r, t in d.items() if not r.lower().endswith(".md") and not _is_test(r))
    a, b = lines(before), lines(after)
    if b - a > GROWTH_LINES and a and (b - a) / a > GROWTH_SHARE:
        return (f"the fix round grew the code from {a:,} to {b:,} lines; a fix is usually smaller, so look at whether "
                "this is the simplest version")
    return ""


def changes_summary(before: dict[str, str], after: dict[str, str], limit: int = 4000) -> str:
    """What changed, file by file, in names and line counts (no code: the model check stays small)."""
    out = []
    for rel in sorted(set(before) | set(after)):
        old, new = before.get(rel, ""), after.get(rel, "")
        if old == new:
            continue
        o, n = old.splitlines(), new.splitlines()
        line = f"- {rel}: {'new file, ' if not old else ''}{len(o)} -> {len(n)} lines"
        if rel.endswith(".py"):
            a, b = defs(old) or set(), defs(new) or set()
            fa, fb = _sj()._func_nodes(old) if old else {}, _sj()._func_nodes(new) if new else {}
            changed = sorted(k for k in fa if k in fb and ast.dump(fa[k]) != ast.dump(fb[k]))
            for label, names in (("added", sorted(b - a)), ("removed", sorted(a - b)), ("changed", changed)):
                if names:
                    line += f"; {label}: {', '.join(names[:10])}"
        out.append(line)
    text = "\n".join(out) or "- nothing changed"
    return text[:limit]


_ANSWER = re.compile(r"(?i)\b(ON COURSE|DRIFT)\b[\s:.\-–—]*(.*)", re.S)


def course_messages(yard: dict, stage: str, summary: str) -> list[dict]:
    return [{"role": "system", "content": (
                "You check that a coding change stays on course for the program's long-term purpose, not just this "
                "task. Answer with ON COURSE or DRIFT, then one plain sentence why. DRIFT means: it moves away from "
                "the purpose, does more than was asked, is more complicated than it needs to be, or loses something "
                "the program could already do.")},
            {"role": "user", "content": (
                f"The program's purpose (the person's own words):\n{yard.get('purpose', '')}\n\n"
                f"Who it's for: {yard.get('for', '')}\n\n"
                "Asked for now:\n- " + "\n- ".join(yard.get("asked", [])[:12]) + "\n\n"
                "The bar: " + "; ".join(yard.get("bar", BAR)) + ".\n\n"
                f"{stage}:\n{summary}\n\nStill what they asked, and as simple as it should be?")}]


def model_check(ctx, yard: dict, stage: str, summary: str) -> tuple[str, str]:
    """('on course' | 'drift' | 'unanswered', one sentence). It only ever adds a note, so it never ends a task: at the
    task's token limit it's just not answered (the build's own next step meets the limit as before). A cancel stops."""
    import worker_shared
    cfg = getattr(ctx, "cfg", None) or {}
    try:
        # like the build's own steps: past the task's token limit, never on with this PC's model (Nov 20, task 68)
        with worker_shared.no_local_after_limit(bool(cfg.get("stop_at_cloud_limit", True))):
            reply = ctx.chat(course_messages(yard, stage, summary), 300) or ""
    except Exception as e:                # noqa: BLE001
        if type(e).__name__ == "Stopped":
            raise
        return "unanswered", ("the task's token limit was reached" if type(e).__name__ == "BudgetOut" else "")
    m = _ANSWER.search(reply)
    if not m:
        return "unanswered", ""
    why = " ".join(m.group(2).split())[:300]
    return ("drift" if m.group(1).upper() == "DRIFT" else "on course"), why


class Course:
    """One task's checkpoints: plain lines for the person, the drift count, and the note told to the next round."""

    def __init__(self, yard: dict | None):
        self.yard = yard or {}
        self.drifts = 0
        self.undone = 0
        self.checkpoints = 0
        self.ground_lost: set[str] = set()
        self.lines: list[str] = []
        self.told = ""

    def on_course(self, stage: str, extra: str = "") -> str:
        self.checkpoints += 1
        held = len(self.yard.get("held_tests", []))
        line = (f"Self-check {stage}: on course"
                + (f"; nothing the earlier version could do was lost ({held} of its tests held)" if held and not extra
                   else "") + (f"; {extra}" if extra else "") + ".")
        self.lines.append(line)
        return line

    def drift(self, stage: str, reasons: list[str], undone: bool) -> str:
        self.checkpoints += 1
        self.drifts += 1
        self.undone += int(undone)
        line = (f"Self-check {stage}: DRIFT, " + "; ".join(reasons[:4])
                + (". The round was undone." if undone else "."))
        self.lines.append(line)
        self.told = ("The last round was undone, because " + "; ".join(reasons[:4]) + ". Don't do that again: fix "
                     "what is asked without losing anything the program already does." if undone else
                     "A self-check found: " + "; ".join(reasons[:4]) + ". Put that right as part of these fixes.")
        return line

    def note(self, line: str) -> None:
        self.lines.append(line)

    def stop_now(self) -> bool:
        return self.drifts >= DRIFT_STOP

    def stop_text(self) -> str:
        return (f"the self-checks found the fixes pulling the program backward {self.drifts} times, so the fix "
                "rounds stopped here instead of trying more of the same (" + " / ".join(
                    x.split(": DRIFT, ", 1)[-1] for x in self.lines if ": DRIFT, " in x)[:500] + ")")

    def row(self, failing: set[str]) -> dict:
        y = self.yard
        old = set(y.get("held_tests", [])) | set(y.get("earlier_failing", []))
        return {"checkpoints": self.checkpoints, "drifts": self.drifts, "undone": self.undone,
                "ground_lost": held_failing(y, failing), "old_failing": len(set(failing) & old),
                "new_failing": len(set(failing) - old)}


# -- the scorecard across tasks --------------------------------------------------------------------------------------

def _trend(values: list[float]) -> str:
    if len(values) < 4:
        return "not enough tasks with self-checks yet to show a trend"
    half = len(values) // 2
    early, late = sum(values[:half]) / half, sum(values[-half:]) / half
    if late < early * 0.8:
        return "getting better"
    if late > early * 1.2:
        return "getting worse"
    return "about the same"


def scorecard(rows: list[dict], project_of, last: int = 6) -> str:
    """Plain text: the last tasks of each project, their numbers, and a trend from the tasks that had self-checks
    (older rows have no drift numbers and are shown with '-', not guessed)."""
    by: dict[str, list[dict]] = {}
    for r in rows:
        if r.get("task"):
            by.setdefault(project_of(int(r["task"])), []).append(r)
    if not by:
        return "No tasks in the benchmarks log yet."
    out = []
    for proj, rs in by.items():
        latest: dict[int, dict] = {}
        for r in rs:
            latest[int(r["task"])] = r                     # a task carried on: its last row
        rs = [latest[k] for k in sorted(latest)][-last:]
        out.append(f"{proj}:")
        for r in rs:
            def v(k):
                return "-" if r.get(k) is None else f"{r[k]:,}" if isinstance(r[k], int) else str(r[k])
            out.append(f"  task {r['task']}: drifts {v('drifts')}, undone {v('undone')}, ground lost "
                       f"{v('ground_lost')}, old failing {v('old_failing')}, new failing {v('new_failing')}, "
                       f"fix rounds {v('checks_this_run')}, guards fired {v('guards')}, tokens {v('task_tokens')}, "
                       f"{'clean' if r.get('clean') else 'not clean'}")
        scored = [r for r in rs if r.get("drifts") is not None]
        trend = _trend([r["drifts"] + r.get("ground_lost", 0) + r.get("new_failing", 0) for r in scored])
        out.append(f"  Overall: {trend}.")
    return "\n".join(out)
