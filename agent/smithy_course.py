"""The Smithy's strategic self-checks: every self-correction step moves the program forward toward its long-term
purpose, never back (the user's aim for them).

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

import smithy_given
import smithy_langs
import smithy_testguard

BAR = ["the safety gate first", "correct code", "no weakened or removed tests", "no getting round an on/off setting",
       "only the files asked for", "the simplest version that does the job"]
DRIFT_STOP = 2                 # drifts in one task that stop the fix rounds
GROWTH_LINES, GROWTH_SHARE = 200, 0.40      # a fix round bigger than this is noted (never undone)
_VERBS = r"(?:remov|delet|drop|retir|renam|replac|merg|get rid of|take out|takes out|taken out)\w*"


def _sj():
    import smithy_jobs                    # lazily: smithy_jobs imports this module
    return smithy_jobs


def _sv():
    import smithy_verify                  # lazily: smithy_verify imports this module
    return smithy_verify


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
    return sorted({n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                   and smithy_testguard._flag_checks(n)})


def asked_away(name: str, change: str) -> bool:
    """The request plainly asks for this function or class to go or change its name ("remove explain()")."""
    short = re.escape(name.split(".")[-1])
    sent = _sj()._SENT
    return bool(re.search(rf"(?i)\b{_VERBS}\b{sent}\b{short}\b|\b{short}\b{sent}\b{_VERBS}\b", change or ""))


# a sentence that keeps what it names ("record() stays as it is") doesn't ask for it to change
_TOUCH = r"(?:touch|chang|edit|alter|modif|rewrit|rewrot)\w*"
_STAYS = re.compile(r"(?i)\bstays?\b|\bunchanged\b|\buntouched\b|\bintact\b|\bleave\b|\bas (?:it|they) (?:is|are|was|were)\b"
                    r"|\bremains? (?:the same|as\b|compatible|working)"
                    rf"|\b(?:do(?:es)?|must|should|shall|will|may|can|need)(?:n.t|['’]t| not|not) (?:to )?(?:be )?{_TOUCH}|\b(?:is|are) not to be {_TOUCH}"
                    rf"|\bnever (?:be )?{_TOUCH}|\bwithout (?:touching|changing|editing|altering|modifying|rewriting)\b|\bno changes? (?:to|in)\b"
                    r"|\bnothing (?:else )?(?:in|about|of)\b[^.;\n]{0,60}\bchanges?\b")


def _others_kept(name: str, sentence: str) -> str:
    """The sentence without what it says is kept of another function ("improve water() without touching rain()")."""
    short = re.escape(name.split(".")[-1])
    return re.sub(rf"(?i)\b(?:without|(?:do|does|must|should|may|can)(?:n.t|['’]t| not|not)|never|no changes? (?:to|in))\s+(?:{_TOUCH}\s+)?(?:the\s+)?"
                  rf"`?(?!{short}\b)\w+(?:\(\)`?|`)", " ", sentence)


def _only_mentioned(name: str, sentence: str) -> str:
    """The sentence without the places where this function is only mentioned: kept ("keep water() working"), called ("call
    water() from rain()"), or used to say where something else is ("next to water()", "the bug isn't in water()")."""
    short = re.escape(name.split(".")[-1])
    at = rf"`?(?:\w+\.)?(?<!\w){short}(?!\w)(?:\(\))?`?"
    sentence = re.sub(rf"(?i)\bkeep(?:ing)?\s+(?:the\s+)?{at}\s+(?:working|running|fast|simple|going|compatible|public|private|as\b)", " ", sentence)
    return re.sub(rf"(?i)\b(?:call(?:s|ed|ing)?|next to|beside|below|above|unlike|similar to|isn.t in|(?:is|are|was) not in|aren.t in)\s+(?:the\s+)?{at}", " ", sentence)


def named_as_code(name: str, text: str) -> list[str]:
    """The sentences that name a function or class as code: "record()", `record`, or a name nobody writes by chance
    (load_state, LoadState). "Record the change" names nothing."""
    short = re.escape(name.split(".")[-1])
    plain = rf"|(?<!\w){short}(?!\w)" if "_" in name.split(".")[-1].strip("_") or re.search(r"[a-z][A-Z]", name) else ""
    pat = re.compile(rf"(?<!\w){short}\(|`[^`\n]*(?<!\w){short}(?!\w)[^`\n]*`{plain}")
    return [s for s in re.split(r"\n+|(?<=[.!?;])\s+", text or "") if pat.search(s)]


def named_to_change(name: str, change: str) -> bool:
    """The request names this function or class as code in a sentence that doesn't keep it as it is or only mention it (Nov
    25: "must remain the same", "mustn't change", "call water() from rain()" read as asking for a change)."""
    return any(not _STAYS.search(_others_kept(name, s)) and named_as_code(name, _only_mentioned(name, s))
               for s in named_as_code(name, change))


def private_uses(texts: dict[str, str]) -> dict[str, dict[str, list[str]]]:
    """{file: {a private top-level name (_x): what uses it, as function or Class.method names, "" for code outside any}},
    from the whole project, tests too. Files that don't parse: nothing is known, so nothing is said ({})."""
    try:
        trees = {r: ast.parse(t) for r, t in texts.items()}
    except (SyntaxError, ValueError):
        return {}
    tops = {r: {n.name for n in t.body if isinstance(n, _DEFS)} for r, t in trees.items()}
    out: dict[str, dict[str, list[str]]] = {}
    for rel, names in tops.items():
        if smithy_langs.is_test(rel):
            continue
        for name in sorted(n for n in names if n.startswith("_") and not n.startswith("__")):
            users: set[str] = set()
            for r, tree in trees.items():
                if r != rel and name in tops[r]:
                    continue                                    # another file's own function of that name
                for top in tree.body:
                    parts = [(top.name, top)] if isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef)) else \
                        [(f"{top.name}.{m.name}" if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) else "", m)
                         for m in [*top.body, *top.bases, *top.decorator_list]] if isinstance(top, ast.ClassDef) else [("", top)]
                    for who, node in parts:
                        if who != name and not (isinstance(node, _DEFS) and node.name == name and r == rel) \
                                and _mentions(node, name, imports=False):
                            users.add(who)
                        if isinstance(node, ast.ImportFrom) and any(a.name == name and a.asname for a in node.names):
                            users.add("")                       # under another name: not followed
            out.setdefault(rel, {})[name] = sorted(users)
    return out


_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _mentions(node: ast.AST, name: str, imports: bool = True) -> bool:
    """The code names it: a name, an attribute, a text that is exactly it (getattr), or, with `imports`, an import."""
    return any((isinstance(n, ast.Name) and n.id == name) or (isinstance(n, ast.Attribute) and n.attr == name)
               or (isinstance(n, ast.Constant) and n.value == name)
               or (imports and isinstance(n, ast.alias) and n.name == name) for n in ast.walk(node))


def let_go(yard: dict, after: dict[str, str]) -> dict[str, set[str]]:
    """{file: private functions and classes that may go}: nothing in the files names one any more, and all that used it
    in the earlier version is a function the request names to change (or another that may go). The build check asks for
    unused code to be removed; without this the self-check undid the removal, and no version satisfied both
    (task 82)."""
    change = yard.get("change", "")
    free: dict[str, set[str]] = {}
    try:
        trees = {r: ast.parse(t) for r, t in after.items() if r.endswith(".py")}
    except (SyntaxError, ValueError):
        return {}
    for rel, names in (yard.get("uses") or {}).items():
        free[rel] = {n for n in names if not named_as_code(n, change) and not any(
            _mentions(d, n) for r, t in trees.items() for d in t.body
            if not (r == rel and isinstance(d, _DEFS) and d.name == n))}
    while True:                                         # one kept by a caller that may not go can't go either
        stuck = [(rel, n) for rel, names in free.items() for n in names
                 if not all(c and (named_to_change(c, change) or c in names) for c in (yard["uses"][rel][n]))]
        if not stuck:
            return {rel: names for rel, names in free.items() if names}
        for rel, n in stuck:
            free[rel].discard(n)


_UNUSED = re.compile(r"^(\S.*?) line \d+: (\w+) is never used, so its code never runs: remove it, or call it where it's needed$")


def one_answer(yard: dict, problems: list[str], texts: dict[str, str]) -> list[str]:
    """The build problems, with one answer for an unused private function the earlier version used: remove it when the
    request made it useless; otherwise what used it lost a call nobody asked to lose, and the call goes back."""
    free = let_go(yard, texts)
    out = []
    for x in problems:
        m = _UNUSED.match(x)
        users = ((yard.get("uses") or {}).get(m.group(1)) or {}).get(m.group(2)) if m else None
        if m and m.group(2) in free.get(m.group(1), ()):
            x = x.replace(": remove it, or call it where it's needed", ": remove it completely (the request changed what used it)")
        elif m and users and m.group(2) in set((yard.get("features") or {}).get(m.group(1), [])):
            x = x.replace(": remove it, or call it where it's needed", ": the earlier version used it in "
                          + ", ".join(f"{u}()" if u else "the file's own code" for u in users[:3])
                          + " and the request doesn't ask for that to go, so put its call back there")
        out.append(x)
    return out


def _hollow(fn: ast.AST) -> bool:
    """A function that does nothing of its own: pass, or one fixed answer (its docstring aside)."""
    def fixed(v):
        if isinstance(v, ast.UnaryOp):
            v = v.operand
        return v is None or isinstance(v, ast.Constant) or (
            isinstance(v, (ast.List, ast.Tuple, ast.Set)) and not v.elts) or (isinstance(v, ast.Dict) and not v.keys)
    return all(isinstance(s, (ast.Pass, ast.Raise)) or (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))
               or (isinstance(s, ast.Return) and fixed(s.value)) for s in fn.body)


def _bodies(text: str) -> dict[str, ast.AST]:
    out = {}
    for n in ast.parse(text).body:
        for m in (n.body if isinstance(n, ast.ClassDef) else [n]):
            if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)):
                out[f"{n.name}.{m.name}" if isinstance(n, ast.ClassDef) else m.name] = m
    return out


def emptied(old: str, new: str) -> list[str]:
    """The functions that did something and now hold only `pass` or one fixed answer: gone in all but name (task 82)."""
    try:
        a, b = _bodies(old), _bodies(new)
    except (SyntaxError, ValueError):
        return []
    return sorted(n for n in a if n in b and _hollow(b[n]) and not _hollow(a[n]))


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
    uses: dict[str, dict[str, list[str]]] = {}
    if earlier is not None and Path(earlier).is_dir():
        uses = private_uses(_code_files(Path(earlier)))
        held_tests = sorted(_sv().protected_tests(Path(earlier), earlier_failing))
        for rel, text in _code_files(Path(earlier)).items():
            if smithy_langs.is_test(rel):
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
            "uses": uses,
            "in_plan": [f["path"] for f in files],
            # what the request's own words keep, not what the plan happened to mark "same" (task 80)
            "keep": _sv().kept_by_request(plan, change),
            "given": sorted(smithy_given.given(p)),     # the request's own files: never "added by the change"
            "retests": sorted(_sv().request_retests(change)),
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
    """Each test's own assertions, not counting a test hidden inside it: it's a test of its own, and moving it out
    isn't "now checks less" (task 79)."""
    out = {}
    sj = _sj()
    for name, fn in sj._func_nodes(text).items():
        out[name] = sum(1 for n in ast.walk(smithy_testguard._without_hidden_tests(fn)) if isinstance(n, ast.Assert) or (
            isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr.startswith("assert")))
    return out


def altered_code(old: str, new: str, free: set[str] = frozenset()) -> list[str]:
    """What an added-to test file no longer has as it was: functions and tests changed or gone (not those in `free`),
    and other top-level lines that went. Added tests, imports and classes aren't a change."""
    try:
        a, b = ast.parse(old), ast.parse(new)
    except (SyntaxError, ValueError):
        return ["the file (it can't be read)"]

    def funcs(tree):
        out: dict[tuple, str] = {}

        def walk(node, into):
            for n in ast.iter_child_nodes(node):
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    out[into + (n.name,)] = ast.dump(n)
                elif isinstance(n, ast.ClassDef):
                    out[into + (n.name, "(class)")] = ast.dump(ast.Tuple([*n.bases, *n.decorator_list], ast.Load()))
                    for s in n.body:
                        if not isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                            out[into + (n.name, ast.dump(s))] = ""
                    walk(n, into + (n.name,))
        walk(tree, ())
        return out
    fa, fb = funcs(a), funcs(b)
    out = [k[-1] if not k[-1].startswith("Expr(") and "(" not in k[-1] else k[0] for k, v in fa.items()
           if fb.get(k) != v and k[-1] not in free]
    tops = {ast.dump(n) for n in b.body}
    if any(ast.dump(n) not in tops for n in a.body
           if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))):
        out.append("its other lines")
    # a class or function put there twice: the later one hides the earlier
    names = [n.name for n in b.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
    out += [n for n in dict.fromkeys(names) if names.count(n) > 1 and n in {x[0] for x in fa}]
    return list(dict.fromkeys(out))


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
    free_to_go = let_go(yard, after)                        # made useless by the change asked for
    why = []
    for rel in sorted(after):
        old, new = before.get(rel), after[rel]
        if old is None or old == new or rel.lower().endswith(".md"):
            continue
        # (a file the build holds that the plan doesn't list is The Smithy's own, like test_request.py: not drift)
        if rel in keep and Path(rel).name == sj.REQUEST_TESTS:
            # The Smithy adds its own tests here; only the tests and other lines that were there are kept
            altered = altered_code(old, new, set(yard.get("retests", [])) | free)
            if altered:
                why.append(f"it changed {', '.join(altered[:4])} in {rel}, which the request keeps as it is")
        elif rel in keep:
            why.append(f"it changed {rel}, which the request keeps as it is")
            continue
        if not rel.lower().endswith(".py"):
            continue
        if _is_test(rel):
            # "*": the request asks for its own tests (test_request.py) to be corrected, all of them
            asked = set(yard.get("retests", [])) | (set(_test_asserts(old)) if "*" in yard.get("retests", [])
                                                     and Path(rel).name == sj.REQUEST_TESTS else set())
            gone = [n for n in smithy_testguard.removed_tests(old, new, change) if n not in free | asked]
            if gone:
                why.append(f"it renamed or took out {', '.join(gone[:4])} in {rel}, which nobody asked for")
            if smithy_testguard.added_skips(old, new):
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
                          if n not in everywhere and not asked_away(n, change)
                          and n.split(".")[0] not in free_to_go.get(rel, ()))
            if lost:
                why.append(f"{', '.join(lost[:4])} in {rel} {'is' if len(lost) == 1 else 'are'} gone: the earlier "
                           "version had it and the request doesn't ask for it to go")
        hollow = [n for n in emptied(old, new) if n in held.get(rel, set()) and not asked_away(n, change)
                  and not named_to_change(n, change) and n not in free_to_go.get(rel, ())]
        if hollow:
            why.append(f"{', '.join(hollow[:4])} in {rel} {'was' if len(hollow) == 1 else 'were'} emptied (only a fixed answer "
                       "is left): it did something in the earlier version and the request doesn't ask for that to go")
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
        return sum(t.count("\n") + 1 for r, t in d.items() if not r.lower().endswith(".md") and not smithy_langs.is_test(r))
    a, b = lines(before), lines(after)
    if b - a > GROWTH_LINES and a and (b - a) / a > GROWTH_SHARE:
        return (f"the fix round grew the code from {a:,} to {b:,} lines; a fix is usually smaller, so look at whether "
                "this is the simplest version")
    return ""


def changes_summary(before: dict[str, str], after: dict[str, str], limit: int = 4000, given=()) -> str:
    """What changed, file by file, in names and line counts (no code: the model check stays small). `given`: the
    request's own files; with no earlier copy they are named as given, never as a new file the change added."""
    out = []
    for rel in sorted(set(before) | set(after)):
        old, new = before.get(rel, ""), after.get(rel, "")
        if old == new:
            continue
        o, n = old.splitlines(), new.splitlines()
        if not old and rel in given:
            out.append(f"- {rel}: given with the request ({len(n)} line{'' if len(n) == 1 else 's'}), not written "
                       "by this task")
            continue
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
        # like the build's own steps: past the task's token limit, never on with this PC's model (task 68)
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
        self.open: list[dict] = []                     # drifts a later round can mend: {"what": a set, "line": its line}
        self.mended: list[dict] = []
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

    def drift(self, stage: str, reasons: list[str], undone: bool, put_back: list[str] | tuple = (),
              lost: list[str] | tuple = ()) -> str:
        """`put_back`: the only wrong part was these files, kept by the request; they're as they were again, and the rest of
        the round stays. `lost`: the tests that fail now; a later run in which they pass mends the drift (task 83). The
        same drift a second time is never mended."""
        self.checkpoints += 1
        what = set(put_back) or set(lost)
        again = any(m["what"] & what for m in self.mended)
        if again:
            self.mended = [m for m in self.mended if not m["what"] & what]
        self.drifts += 1
        self.undone += int(undone)
        line = (f"Self-check {stage}: DRIFT, " + "; ".join(reasons[:4])
                + (". The round was undone." if undone else
                   f". {', '.join(put_back)} put back; the rest of the round stays." if put_back else "."))
        self.lines.append(line)
        if what and not undone and not again:
            (self.mended if put_back else self.open).append({"what": what, "line": line})
        if put_back:
            self.told = (f"The last round changed {', '.join(put_back)}, which the request keeps as it is, so that was put "
                         "back. Don't change it.")
            return line
        self.told = ("The last round was undone, because " + "; ".join(reasons[:4]) + ". Don't do that again: fix "
                     "what is asked without losing anything the program already does." if undone else
                     "A self-check found: " + "; ".join(reasons[:4]) + ". Put that right as part of these fixes.")
        return line

    def note(self, line: str) -> None:
        self.lines.append(line)

    def tests_now(self, failing: set[str]) -> None:
        """A test run: a drift whose tests all pass again is mended, and no longer counts towards stopping."""
        for d in [d for d in self.open if not d["what"] & set(failing)]:
            self.open.remove(d)
            self.mended.append(d)
            self.lines.append(f"Self-check: {', '.join(sorted(d['what'])[:4])} pass again, so that drift was put right and "
                              "doesn't count towards stopping.")

    def stop_now(self) -> bool:
        return self.drifts - len(self.mended) >= DRIFT_STOP

    def stop_text(self) -> str:
        mended = [m["line"] for m in self.mended]
        return (f"the self-checks found the fixes pulling the program backward {self.drifts - len(mended)} times, so the fix "
                "rounds stopped here instead of trying more of the same (" + " / ".join(
                    x.split(": DRIFT, ", 1)[-1] for x in self.lines if ": DRIFT, " in x and x not in mended)[:500] + ")")

    def row(self, failing: set[str], ran: bool = True) -> dict:
        y = self.yard
        if not ran:                                        # nothing is known of its tests: "-", never 0 (task 81)
            return {"checkpoints": self.checkpoints, "drifts": self.drifts, "undone": self.undone,
                    "ground_lost": None, "old_failing": None, "new_failing": None}
        old = set(y.get("held_tests", [])) | set(y.get("earlier_failing", []))
        return {"checkpoints": self.checkpoints, "drifts": self.drifts, "undone": self.undone,
                "ground_lost": held_failing(y, failing), "old_failing": len(set(failing) & old),
                "new_failing": len(set(failing) - old)}


def work_done(ticks: dict, subs: dict | None = None, unmet: dict | None = None, ran: bool = True) -> dict:
    """What was done of what was asked, for the scorecard: changes ({item: (state, note)}) and, where a check's letters
    are known ({item: how many}), checks. An item not done counts its checks as met only when its note says how many
    weren't shown. `unmet`: {item: how many of its checks about the test run the Sandbox didn't answer "passed"}, never
    counted as met (task 81). No list of changes: nothing to count (None, shown as "-", never 0). No test run
    (`ran` False): a check is shown by a test, so none is counted as met (task 82)."""
    if not ticks:
        return {"asked": None, "done": None, "checks_asked": None, "checks_met": None}
    done = [n for n, (state, _) in ticks.items() if state == "DONE"]
    total = met = 0
    for n, (state, note) in ticks.items():
        k = int((subs or {}).get(n, 0))
        total += k
        less = int((unmet or {}).get(n, 0))
        if state == "DONE":
            met += max(0, k - less)
        elif k and (m := re.search(r"\b(\d+) of (\d+) checks? not shown", str(note))):
            met += max(0, k - int(m.group(1)) - less)
    return {"asked": len(ticks), "done": len(done), "checks_asked": total or None, "checks_met": met if total and ran else None}


def done_from_left(left: list[str]) -> tuple[int, int] | None:
    """(done, asked) for a task from before the numbers were kept, from what its history says was left; None when that
    doesn't say (never guessed)."""
    for x in left or []:
        if m := re.search(r"\b(\d+) of (\d+) changes not done", str(x)):
            return int(m.group(2)) - int(m.group(1)), int(m.group(2))
    return None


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


def scorecard(rows: list[dict], project_of, last: int = 6, false_drifts: dict | None = None) -> str:
    """Plain text: the last tasks of each project, what was done of what was asked first, then their other numbers, and
    two trends: work done, and faults (only tasks that did some work: one that did nothing has no faults to show and
    would look better; task 80). Numbers a task doesn't have are '-', not guessed. `false_drifts`:
    {task: why} for drifts The Smithy raised wrongly; kept and marked, not counted."""
    wrong = {int(k): v for k, v in (false_drifts or {}).items()}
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
            n_done, n_asked = r.get("done"), r.get("asked")
            per = "-" if n_done is None or not r.get("task_tokens") else \
                f"{r['task_tokens'] // n_done:,} tokens each" if n_done else "no change done"
            work = (f"changes done {n_done} of {n_asked}" if n_asked is not None else "changes done -") + (
                "" if not r.get("checks_asked") else f", {r['checks_asked']} checks not counted (no test ran)"
                if r.get("checks_met") is None or ("new_failing" in r and r["new_failing"] is None)
                else f", checks met {r['checks_met']} of {r['checks_asked']}") + f" ({per}); "
            falsely = " (false alarm)" if int(r["task"]) in wrong and r.get("drifts") else ""
            out.append(f"  task {r['task']}: {work}drifts {v('drifts')}{falsely}, undone {v('undone')}, ground lost "
                       f"{v('ground_lost')}, old failing {v('old_failing')}, new failing {v('new_failing')}, "
                       + ("tests not run, " if "new_failing" in r and r["new_failing"] is None else "") +
                       f"fix rounds {v('checks_this_run')}, guards fired {v('guards')}, tokens {v('task_tokens')}, "
                       f"{'clean' if r.get('clean') else 'not clean'}")
        counted = [r for r in rs if r.get("asked")]
        out.append("  Work done: " + _trend([1 - r["done"] / r["asked"] for r in counted]) + ".")
        # one whose tests never ran has no faults to show either, only none known
        scored = [r for r in rs if r.get("drifts") is not None and r.get("done") != 0 and r.get("new_failing", 0) is not None]
        out.append("  Faults: " + _trend([(0 if int(r["task"]) in wrong else r["drifts"]) + r.get("ground_lost", 0)
                                          + r.get("new_failing", 0) for r in scored]) + ".")
    return "\n".join(out)
