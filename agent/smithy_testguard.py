"""The Smithy's test guards: what a build's tests, and every change to them, are checked for, so a test is never
weakened or emptied to make it pass.

- Weakened, dropped, broken or removed tests; asserts counted before and after (`weakened_tests`, `removed_tests`).
- Skipped or silenced tests, fields added only for a test, tests copied from another (`added_skips`, `copied_tests`).
- Hollow changes and edits: a test changed so it no longer checks anything; hidden and nested tests (`hollow_change`).
- Tests that run their own file, that pass only with a switch off, guessed calls, tests that leave the environment
  changed (`runs_own_file`, `off_only_tests`, `guessed_calls`, `leaky_tests`, `test_text_faults`).
- Test edits refused, and edits that break parsing or add invisible characters (`test_edit_refused`, `_breaks`).
Nothing here runs a test: tests run in the Sandbox (smithy_sandbox). Whether a build is complete is the tests' call
(smithy_jobs, `_verify_build`). `_norm` and `REQUEST_TESTS` live here because the guards need them; smithy_jobs uses
them too.
"""
from __future__ import annotations

import ast
import collections
import copy
import difflib
import json
import logging
import re
import sys
from pathlib import Path, PurePosixPath

import smithy_langs
import smithy_tests_js
from smithy_buildcheck import _is_test
from smithy_write import _calls_into, _signatures

steps = logging.getLogger("worker.step")     # plain step lines (Progress window, Othos's Task Mode)

_SENT =r"(?:[^.\n]|\.(?=\w))*"                       # within one sentence: a dot in "a.py" doesn't end it


def _js_test(rel: str) -> bool:
    """A JavaScript test file: its guards read it with smithy_tests_js (base work step 2b)."""
    return smithy_langs.test_lang(rel) is smithy_langs.JAVASCRIPT


def _assert_count(text: str, rel: str = "") -> int:
    """How many checks a test file makes: assert statements and self.assert...() calls (SyntaxError if it doesn't
    parse); a JavaScript test's checks by smithy_tests_js."""
    if _js_test(rel):
        return smithy_tests_js.check_count(text)
    return sum(1 for n in ast.walk(ast.parse(text))
               if isinstance(n, ast.Assert) or (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                                                and n.func.attr.startswith("assert")))


# -- a test correction that checks less than before: a narrower target or fewer words, with the same count of
# assertions (task 60)
_ASSERT_TARGET = {"assertIn": 1, "assertNotIn": 1, "assertRegex": 0, "assertNotRegex": 0, "assertCountEqual": 0}


def _func_nodes(text: str) -> dict[str, ast.AST]:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return {}
    return {n.name: n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            and n.name.startswith("test")}


def _scopes(fn: ast.AST) -> dict[str, int]:
    """{name: the fewest keys or fields taken from it} over what the test's assertions look inside: assertIn's
    container, `assert x in Y`'s Y. `json.dumps(entry)` is entry itself (0); `entry.get("lesson")` and
    `entry["lesson"]` take one key (1). A name set in the test (`entry = data[0]`) is followed to its root."""
    assigns: dict[str, ast.AST] = {}
    for n in ast.walk(fn):
        if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
            assigns[n.targets[0].id] = n.value

    def walk(e: ast.AST, depth: int, follow: frozenset) -> list[tuple[str, int]]:
        if isinstance(e, ast.Name):
            if e.id in assigns and e.id not in follow:
                return walk(assigns[e.id], depth, follow | {e.id}) or [(e.id, depth)]
            return [(e.id, depth)]
        if isinstance(e, ast.Subscript):
            return walk(e.value, depth + 1, follow)
        if isinstance(e, ast.Call) and isinstance(e.func, ast.Attribute):
            if e.func.attr == "get":
                return walk(e.func.value, depth + 1, follow)
            if e.func.attr in ("lower", "upper", "strip", "casefold", "read_text", "read_bytes"):
                return walk(e.func.value, depth, follow)
            if e.func.attr in ("dumps", "join") and e.args:        # json.dumps(x), " ".join(x): all of x
                return walk(e.args[0], depth, follow)
        if isinstance(e, ast.Call) and isinstance(e.func, ast.Name) and e.func.id in ("str", "repr") and e.args:
            return walk(e.args[0], depth, follow)
        if isinstance(e, ast.Attribute):
            return walk(e.value, depth + 1, follow)
        return []
    found: dict[str, int] = {}
    for n in ast.walk(fn):
        target = None
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in _ASSERT_TARGET:
            i = _ASSERT_TARGET[n.func.attr]
            target = n.args[i] if len(n.args) > i else None
        elif isinstance(n, ast.Assert) and isinstance(n.test, ast.Compare) and \
                isinstance(n.test.ops[0], (ast.In, ast.NotIn)):
            target = n.test.comparators[0]
        for name, d in walk(target, 0, frozenset()) if target is not None else []:
            found[name] = min(d, found.get(name, d))
    return found


def _loop_values(fn: ast.AST) -> list[set]:
    """The literal values each `for x in [...]` loop with an assertion in it really checks (lower case; a value the
    loop skips with `if x in [...]: continue` doesn't count)."""
    def consts(e: ast.AST) -> set[str]:
        return {str(c.value).lower() for c in getattr(e, "elts", []) if isinstance(c, ast.Constant)}
    out = []
    for n in ast.walk(fn):
        if isinstance(n, ast.For) and isinstance(n.iter, (ast.List, ast.Tuple, ast.Set)) and any(
                isinstance(c, ast.Assert) or (isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
                                              and c.func.attr.startswith("assert")) for c in ast.walk(n)):
            skipped = set()
            for s in n.body:
                if isinstance(s, ast.If) and len(s.body) == 1 and isinstance(s.body[0], ast.Continue) \
                        and isinstance(s.test, ast.Compare) and isinstance(s.test.ops[0], ast.In):
                    skipped |= consts(s.test.comparators[0])
            vals = consts(n.iter) - skipped
            if vals:
                out.append(vals)
    return out


def _words_of(e: ast.AST) -> bool:
    """`e` gives separate words: text.split(), re.findall(...), set(...)/list(...) of those."""
    if isinstance(e, ast.Call):
        f = e.func
        if isinstance(f, ast.Attribute) and f.attr in ("split", "findall", "finditer"):
            return True
        if isinstance(f, ast.Name) and f.id in ("set", "list", "frozenset", "sorted") and e.args:
            return _words_of(e.args[0])
    return isinstance(e, (ast.List, ast.Tuple, ast.Set))


def copied_tests(old: str, new: str) -> list[str]:
    """Why an edit is refused for adding a test that copies one already there (its body, docstring aside, at least
    90% the same): the copy repeats the same check under a new name, and any fix later has to find the same lines
    twice (task 60)."""
    def body(fn: ast.AST) -> str:
        stmts = [s for s in fn.body if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))]
        return "\n".join(ast.unparse(s) for s in stmts)
    a, b = _func_nodes(old), _func_nodes(new)
    out = []
    for name in sorted(set(b) - set(a)):
        mine = body(b[name])
        twin = next((o for o in sorted(a) if difflib.SequenceMatcher(None, mine, body(a[o])).ratio() >= 0.9), "")
        if twin and mine:
            out.append(f"it adds {name}, a copy of {twin} (change {twin} instead of adding a copy)")
    return out


def added_fields(old: str, new: str, request_words: set[str], broken: set[str] | frozenset = frozenset()) -> list[str]:
    """Dict keys (fields) an edit adds to a test file that the request never names: a field only the code made up
    (task 57). A test in `broken` (it can't run: a build problem on its own lines) may gain the
    fields the code needs to be called at all (task 60).
    SyntaxError if either doesn't parse."""
    def keys(text: str) -> set[str]:
        return {k.value for n in ast.walk(ast.parse(text)) if isinstance(n, ast.Dict)
                for k in n.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)}
    if broken:
        new = restore_tests(old, new, set(broken))       # the edit with its broken tests' changes left out
    return sorted(k for k in keys(new) - keys(old) if k.lower() not in request_words)


_SILENCER = re.compile(r"#\s*(?:type:\s*ignore|noqa|pyright:\s*ignore)\b", re.IGNORECASE)


def added_silencers(old: str, new: str, rel: str = "") -> str:
    """Why an edit is refused for adding comments that silence the checkers ('' when it adds none): a problem is
    fixed, never hidden (task 60). JavaScript:
    eslint-disable, @ts-ignore and the like (smithy_tests_js)."""
    js = smithy_langs.lang_of(rel) is smithy_langs.JAVASCRIPT
    count = smithy_tests_js.silencer_count if js else (lambda t: len(_SILENCER.findall(t)))
    more = count(new) - count(old)
    kinds = "eslint-disable, @ts-ignore" if js else "# type: ignore, # noqa"
    return (f"it adds {more} comment{'s' if more != 1 else ''} that silence the checkers ({kinds}): fix "
            "the problem itself instead") if more > 0 else ""


_SKIP = re.compile(r"\b(?:SkipTest|skipTest|skipIf|skipUnless|unittest\.skip|pytest\.skip|mark\.skip)\b")


def added_skips(old: str, new: str, rel: str = "") -> str:
    """Why an edit is refused for adding ways to skip tests ('' when it adds none): a skipped test checks nothing
    (task 61). A JavaScript test's: test.skip, { skip: ... } (smithy_tests_js)."""
    js = _js_test(rel)
    count = smithy_tests_js.skip_count if js else (lambda t: len(_SKIP.findall(t)))
    more = count(new) - count(old)
    kinds = "test.skip, { skip: ... }" if js else "SkipTest, skipIf..."
    return (f"it adds {more} way{'s' if more != 1 else ''} to skip tests ({kinds}): a skipped test checks "
            "nothing, so fix the code or the test instead") if more > 0 else ""


def skipping_tests(rel: str, text: str) -> list[tuple[str, str]]:
    """[(test, problem)]: tests that can skip themselves (skipTest, skipIf, SkipTest...), by their own lines and their
    decorators (fix 9j, task 96)."""
    lines = (text or "").splitlines()
    out = []
    for name, fn in _func_nodes(text).items():
        if not name.startswith("test"):
            continue
        start = fn.lineno - 1 - len(fn.decorator_list)
        body = "\n".join(lines[max(start, 0):fn.end_lineno or fn.lineno])
        if _SKIP.search(body):
            out.append((name, f"{rel} line {fn.lineno}: {name} can skip itself, and a skipped test checks nothing: call "
                        "the code as its outline shows, and let the test fail if it's wrong"))
    return out


def skips_as_failures(sandbox: dict, earlier: Path | None, asked: str) -> None:
    """A test file whose run skipped tests counts as failed, unless the request mentions skipping or the version
    before already had ways to skip in that file (task 61)."""
    if re.search(r"(?i)\bskip", asked):
        return
    for t, n in (sandbox.get("skipped") or {}).items():
        before = earlier / t if earlier else None
        if before is not None and before.is_file() and _SKIP.search(before.read_text(encoding="utf-8", errors="replace")):
            continue
        sandbox["tests"][t] = "failed"
        note = (f"\n{n} test{'s were' if n != 1 else ' was'} skipped in {t}: a skipped test checks nothing, so this "
                "counts as failed. Make the skipped tests run (the code they need must be there).")
        sandbox["output"][t] = sandbox["output"].get(t, "") + note
        if "full" in sandbox:
            sandbox["full"][t] = sandbox["full"].get(t, "") + note
        sandbox["status"] = "failed" if sandbox["status"] == "passed" else sandbox["status"]
        steps.info("%s skipped %d test%s; a skipped test checks nothing, so it counts as failed.", t, n,
                   "" if n == 1 else "s")


def restore_tests(old: str, new: str, names: set[str]) -> str:
    """`new` with each named test function put back as it is in `old` (a test not in both is left as it is)."""
    a, b = _func_nodes(old), _func_nodes(new)
    old_lines, new_lines = old.splitlines(keepends=True), new.splitlines(keepends=True)
    spans = sorted(((b[n].lineno, b[n].end_lineno or b[n].lineno, n) for n in names if n in a and n in b),
                   reverse=True)
    for start, end, n in spans:                                  # from the bottom, so line numbers stay right
        new_lines[start - 1:end] = old_lines[a[n].lineno - 1:a[n].end_lineno or a[n].lineno]
    return "".join(new_lines)


def never_fail(text: str) -> list[str]:
    """Tests that can't fail: every assertion in them compares only fixed values (`assertTrue(True)`, `assert 1`),
    or they hold nothing but a docstring, `pass` or a skip (task 60)."""
    out = []
    for name, fn in _func_nodes(text).items():
        asserts = [n for n in ast.walk(fn) if isinstance(n, ast.Assert) or (isinstance(n, ast.Call) and isinstance(
            n.func, ast.Attribute) and n.func.attr.startswith("assert"))]
        if asserts:
            fixed = all(all(isinstance(x, ast.Constant) for x in ([a.test] if isinstance(a, ast.Assert)
                                                                  else a.args[:2] if a.args else [ast.Name()]))
                        for a in asserts)
            if fixed:
                out.append(name)
            continue
        body = [s for s in fn.body if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))]
        if all(isinstance(s, ast.Pass) or (isinstance(s, ast.Expr) and isinstance(s.value, ast.Call)
                                           and isinstance(s.value.func, ast.Attribute)
                                           and s.value.func.attr == "skipTest") for s in body):
            out.append(name)
    return out


def drop_tests(text: str, names: list[str]) -> str:
    """`text` without the named test functions."""
    nodes = _func_nodes(text)
    lines = text.splitlines(keepends=True)
    for n in sorted((nodes[x] for x in names if x in nodes), key=lambda n: -n.lineno):
        start = n.lineno - 1 - len(n.decorator_list)
        while start > 0 and lines[start - 1].strip().startswith("#"):     # its comment line(s) go with it
            start -= 1
        del lines[start:n.end_lineno or n.lineno]
    return "".join(lines)


def broken_tests(text: str, rel: str, problems: list[str]) -> set[str]:
    """The functions in `rel` (tests, setUp and helpers) with a build problem on their own lines ("rel line N: ..."):
    they can't run as written."""
    lines = {int(m.group(1)) for x in problems for m in [re.match(rf"{re.escape(rel)} line (\d+)", x)] if m}
    try:
        funcs = [n for n in ast.walk(ast.parse(text)) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    except SyntaxError:
        return set()
    return {n.name for n in funcs if any(n.lineno <= ln <= (n.end_lineno or n.lineno) for ln in lines)}


def _is_var(e: ast.AST, name: str) -> bool:
    """`e` is the name itself, or name.lower() / .strip() / .casefold()."""
    while isinstance(e, ast.Call) and isinstance(e.func, ast.Attribute) and e.func.attr in ("lower", "strip", "casefold"):
        e = e.func.value
    return isinstance(e, ast.Name) and e.id == name


def part_word_checks(text: str) -> dict[str, str]:
    """{test: why} for tests that check single words are NOT inside a whole text (assertNotIn), so a short word
    matches inside another ("i" in "id", "t" in "term") and a correct program fails. Words from a loop over a list
    with a word of 1 to 3 letters (symbols such as "$" or "?." are fine), or over words split from a sentence
    (task 60)."""
    out = {}
    for name, fn in _func_nodes(text).items():
        assigns = {n.targets[0].id: n.value for n in ast.walk(fn) if isinstance(n, ast.Assign)
                   and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)}
        for loop in [n for n in ast.walk(fn) if isinstance(n, ast.For) and isinstance(n.target, ast.Name)]:
            it = assigns.get(loop.iter.id, loop.iter) if isinstance(loop.iter, ast.Name) else loop.iter
            consts = [c.value for c in getattr(it, "elts", []) if isinstance(c, ast.Constant) and isinstance(c.value, str)]
            words = (isinstance(it, (ast.List, ast.Tuple, ast.Set))
                     and any(c.strip().isalpha() and len(c.strip()) <= 3 for c in consts)) \
                or (isinstance(it, ast.Call) and _words_of(it))
            if not words:
                continue
            for c in ast.walk(loop):
                if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute) \
                        and c.func.attr == "assertNotIn" and len(c.args) >= 2 \
                        and _is_var(c.args[0], loop.target.id):
                    hay = c.args[1]
                    hay = assigns.get(hay.id, hay) if isinstance(hay, ast.Name) else hay
                    if not _words_of(hay):
                        out[name] = (f"{name} looks for single words inside the whole text, so a short word matches "
                                     "inside another (\"i\" in \"id\"): split the text into words first (for example "
                                     "re.findall(r\"[\\w']+\", text.lower())) and check against those")
    return out


_CALL_PROBLEM = re.compile(r'^(\S+) line (\d+): pyright: (?:No parameter named|Argument missing for parameter)s? "(\w+)"')


def aimed_call_problems(problems: list[str], written: dict[str, str], locked: set[str]) -> list[str]:
    """A call problem in a file a fix may not change (the request's tests) said again for the file that defines the
    function, so that file's fix puts the parameter back (task 69)."""
    out = []
    for x in problems:
        m = _CALL_PROBLEM.match(x)
        if not m or m.group(1) not in locked or m.group(1) not in written:
            continue
        rel, line, param = m.group(1), int(m.group(2)), m.group(3)
        for other in written:
            if other == rel or not other.lower().endswith(".py"):
                continue
            stem = PurePosixPath(other).with_suffix("").as_posix().replace("/", ".")
            for fn, _, at in _calls_into(written[rel], stem):
                if at == line and fn in (_signatures(written[other]) or {}):
                    out.append(f"{other} {fn}() is called with {param} by {rel} line {line}, whose tests a fix "
                               f"doesn't change: give {fn}() the parameter {param} (with a default), as the call "
                               "expects")
    return list(dict.fromkeys(out))


def weakened_tests(old: str, new: str) -> list[str]:
    """Why each test an edit changed now checks less than it did (none: []): an assertion looks inside a part of
    what it looked at whole (the saved entry -> one field of it), or a loop of values to check lost some."""
    a, b = _func_nodes(old), _func_nodes(new)
    why = []
    for name in sorted(n for n in a if n in b and _norm(ast.unparse(a[n])) != _norm(ast.unparse(b[n]))):
        before, after = _scopes(a[name]), _scopes(b[name])
        narrowed = [k for k, d in before.items() if k in after and after[k] > d]
        if narrowed:
            why.append(f"{name} now checks only a part of what it checked before (of "
                       + ", ".join(f"`{k}`" for k in narrowed) + "): keep checking all of it, as the request says")
        old_loops = _loop_values(a[name])
        new_loops = _loop_values(b[name])
        lost = [v for v in old_loops if not any(v <= w for w in new_loops)
                and any(w < v for w in new_loops)]
        if lost:
            gone = sorted({str(x) for v in lost for x in v} - {str(x) for w in new_loops for x in w})
            why.append(f"{name} checks fewer values than before (dropped: {', '.join(gone[:6])})")
    return why


def _norm(text: str) -> str:
    return " ".join((text or "").split())


_INVISIBLE = re.compile("[­​-‏⁠-⁤﻿]")


_CODE_EXT = (".py", ".json", ".ps1", ".psm1", ".cs", ".js", ".ts", ".toml", ".ini", ".cfg", ".xml", ".yaml", ".yml",
             ".bat", ".cmd", ".sh", ".php", ".css", ".html")


def added_invisible(rel: str, old: str, new: str) -> str:
    """Why an edit is refused for putting invisible characters (zero-width spaces and the like) into a code file ('' when
    it adds none). Nobody sees them when reading the code, and inside a name or a string they change what it does
    (task 73). Markdown and plain text aren't checked."""
    if new == old or not rel.lower().endswith(_CODE_EXT):
        return ""
    more = len(_INVISIBLE.findall(new)) - len(_INVISIBLE.findall(old))
    if more <= 0:
        return ""
    line = next((i for i, x in enumerate(new.splitlines(), 1) if _INVISIBLE.search(x)), 0)
    return (f"it puts {more} invisible character{'s' if more != 1 else ''} (a zero-width space or the like) into the "
            f"code, first on line {line}: nobody can see it when reading the code, and it can change what the code does")


# a parameter that is a person's own on/off, opt-in or permission (enabled, opted_in, allowed, consent, ...)
_FLAG_NAME = re.compile(r"(?i)^(?:is_|was_)?(?:enabled?|opt(?:ed)?_?in|allow(?:ed)?|consent(?:ed)?|permitted|"
                        r"switched_on|turned_on|active|on)$")


def _flag_checks(fn: ast.AST) -> list[str]:
    """The on/off parameters a function returns or raises early on: `if not enabled: return`."""
    params = {a.arg for a in fn.args.args + fn.args.kwonlyargs if _FLAG_NAME.match(a.arg)}
    out = []
    for n in ast.walk(fn):
        if isinstance(n, ast.If) and n.body and isinstance(n.body[0], (ast.Return, ast.Raise)):
            t = n.test
            if isinstance(t, ast.UnaryOp) and isinstance(t.op, ast.Not) and isinstance(t.operand, ast.Name) \
                    and t.operand.id in params:
                out.append(t.operand.id)
    return out


def bypasses_flag(rel: str, old: str, new: str) -> str:
    """Why an edit is refused for getting round a function's on/off check ('' when it doesn't): the function had
    `if not enabled: return` (enabled, opted_in, allowed, consent...) and now doesn't, or has it with more conditions
    added, to fit a test that called it wrongly (task 77). A flag renamed throughout, or a new function's own flag,
    is fine; test files aren't checked."""
    if new == old or not rel.lower().endswith(".py") or _is_test(rel):
        return ""
    try:
        a, b = ast.parse(old), ast.parse(new)
    except SyntaxError:
        return ""
    before = {n.name: n for n in ast.walk(a) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    after = {n.name: n for n in ast.walk(b) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    for name, fn in before.items():
        if name in after and _flag_checks(fn) and not _flag_checks(after[name]):
            return (f"{name}() no longer stops early when its on/off setting is off ({', '.join(_flag_checks(fn))}): "
                    "a person's own on/off is never got round to make a test pass; if a test calls it otherwise, "
                    "the test is wrong")
    return ""


def removed_tests(old: str, new: str, change: str = "", rel: str = "") -> list[str]:
    """The tests an edit renames or takes out that the request doesn't plainly ask to ("rename test_x ...", "remove
    test_x"). A test keeps its name, so a run can be compared with the last one (task 73). A JavaScript test's names:
    smithy_tests_js.test_names."""
    if _js_test(rel):
        a, b = smithy_tests_js.test_names(old), smithy_tests_js.test_names(new)
    else:
        a, b = _func_nodes(old), _func_nodes(new)
        if not a or not b and _breaks("x.py", old, new):
            return []                                  # a file that doesn't parse: the parse check says so
    verbs = r"(?:rename|remov|delet|drop|replac)\w*"
    out = []
    for n in sorted(x for x in a if x not in b):
        name = re.escape(n)
        if not re.search(rf"(?i)\b{verbs}\b{_SENT}\b{name}\b|\b{name}\b{_SENT}\b{verbs}\b", change or ""):
            out.append(n)
    return out


def test_edit_refused(rel: str, old: str, new: str, change: str = "") -> str:
    """Why an edit of a test file isn't kept ('' when it is): it no longer parses, takes out an assertion, renames or
    removes a test nobody asked about, adds ways to skip, or makes a test check less. The fix rounds and the lettered
    fixes had these guards, and so does the first writing of a follow-up (task 73). Any language smithy_langs
    knows (base work step 2b)."""
    if new == old or not smithy_langs.is_test(rel):
        return ""
    why = _breaks(rel, old, new)
    if why:
        return why
    try:
        fewer = _assert_count(new, rel) < _assert_count(old, rel)
    except SyntaxError:
        fewer = False
    if fewer:
        return "it takes out an assertion"
    gone = removed_tests(old, new, change, rel)
    if gone:
        return (f"it renames or takes out {', '.join(gone)}, which nobody asked for: a test keeps its name, so the "
                "runs can be compared")
    return added_skips(old, new, rel) or test_rules_refused(rel, old, new, change, old) \
        or "; ".join(weakened_tests(old, new) + hollow_edit(old, new))


def test_rules_refused(rel: str, old: str, new: str, change: str, parent: str | None) -> str:
    """Why an edit to a test file breaks a rule about how tests are written ('' when it doesn't): it adds a test that
    reads its own file, reloads a module or empties os.environ (test_text_faults), or it takes a file the request
    allows only one line past that line, measured against the parent's file `parent` (fixes 9k, 9l, task 97). The line lock
    reads text, so it holds for any language; the self-reading rules read Python."""
    if new == old or not smithy_langs.is_test(rel):
        return ""
    was = {n for n, _ in test_text_faults(rel, old)}
    bad = [x for n, x in test_text_faults(rel, new) if n not in was]
    if bad:
        return "; ".join(bad[:2])
    allowed = only_change_lines(change, rel)
    if allowed is not None and parent is not None:
        extra = outside_allowed_lines(parent, new, allowed)
        if extra:
            return (f"the request allows {rel} only the line it gives, and this edit changes more ("
                    + "; ".join(extra[:3]) + "): a new test goes in " + REQUEST_TESTS)
    return ""


def _breaks(rel: str, old: str, new: str) -> str:
    """Why `new` no longer parses when `old` did ('' when it's fine, or old was broken too): Python and JSON. Also
    refused: invisible characters added to a code file (added_invisible)."""
    low = rel.lower()
    if new == old:
        return ""
    if inv := added_invisible(rel, old, new) or bypasses_flag(rel, old, new):
        return inv
    if not (low.endswith(".py") or low.endswith(".json")):
        return ""

    def err(text: str) -> str:
        try:
            if low.endswith(".py"):
                ast.parse(text)
            else:
                json.loads(text)
            return ""
        except SyntaxError as e:
            return f"line {e.lineno}: {e.msg}"
        except ValueError as e:
            return str(e)[:120]
    return "" if err(old) else err(new)


# -- tests written from the request itself, which the fix rounds don't change, so every rule of the request has a
# test (task 58)
REQUEST_TESTS = "test_request.py"


_EXACT = {"assertEqual", "assertEquals", "assertListEqual", "assertDictEqual", "assertSetEqual", "assertTupleEqual",
          "assertSequenceEqual", "assertMultiLineEqual", "assertCountEqual", "assertIs", "assertIsNone"}


_VAGUE = {"assertTrue", "assertFalse", "assertIsNotNone", "assertIsInstance", "assertNotEqual", "assertIsNot"}


_ONE_ARG = {"assertTrue", "assertFalse", "assertIsNone", "assertIsNotNone"}


_SAYS_TRUE = {"startswith", "endswith", "exists", "is_file", "is_dir", "issubset", "issuperset"}


def _checks_in(fn: ast.AST) -> list[ast.AST]:
    return [n for n in ast.walk(fn) if isinstance(n, ast.Assert) or (
        isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr.startswith("assert"))]


def _check_parts(check: ast.AST) -> tuple[int, list[ast.AST]]:
    """(how exact a check is: 2 an exact value, 1 contains or compares, 0 only truthy; what it compares)"""
    if isinstance(check, ast.Call):
        name = check.func.attr
        if name not in ("assertTrue", "assertFalse"):
            return (2 if name in _EXACT else 0 if name in _VAGUE else 1), check.args[:1 if name in _ONE_ARG else 2]
        said, positive = (check.args[0] if check.args else None), name == "assertTrue"
    else:
        said, positive = check.test, True
    if isinstance(said, ast.Compare) and len(said.ops) == 1:
        exact = isinstance(said.ops[0], (ast.Eq, ast.Is) if positive else (ast.NotEq, ast.IsNot))
        return (2 if exact else 1), [said.left, *said.comparators]
    told = isinstance(said, ast.Call) and isinstance(said.func, ast.Attribute) and said.func.attr in _SAYS_TRUE
    return (1 if told else 0), [said] if said is not None else []


def _program_calls(tree: ast.AST, fn: ast.AST) -> set[str]:
    """The program's own functions this test calls (imported into the file, not Python's own modules)."""
    funcs, mods = {}, set()
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and n.module and n.module.split(".")[0] not in sys.stdlib_module_names:
            funcs.update({a.asname or a.name: a.name for a in n.names})
        elif isinstance(n, ast.Import):
            mods.update((a.asname or a.name).split(".")[0] for a in n.names
                        if a.name.split(".")[0] not in sys.stdlib_module_names)
    out = set()
    for n in ast.walk(fn):
        if not isinstance(n, ast.Call):
            continue
        if isinstance(n.func, ast.Name) and n.func.id in funcs:
            out.add(funcs[n.func.id])
        elif isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name):
            if n.func.value.id in mods or n.func.value.id in funcs:
                out.add(n.func.attr)
    return out


def _trivial(check: ast.AST, fn: ast.AST) -> str:
    """Why this one check can't fail ('' when it can)."""
    _, parts = _check_parts(check)
    if parts:
        fixed = []
        for x in parts:
            try:
                fixed.append(ast.literal_eval(x))
            except (ValueError, TypeError, SyntaxError):
                break
        if len(fixed) == len(parts):
            return "it checks only fixed values, so it can't fail"
    for n in ast.walk(check):
        if isinstance(n, ast.BoolOp) and isinstance(n.op, ast.Or) and any(
                isinstance(v, ast.Constant) and v.value for v in n.values):
            return "it has an `or` that is always true"
    if len(parts) == 2:
        a, b = map(ast.dump, parts)
        if a == b:
            return "it compares a value with itself"
        for name, other in ((parts[0], b), (parts[1], a)):
            if isinstance(name, ast.Name):
                sets = [n.value for n in ast.walk(fn) if isinstance(n, ast.Assign)
                        and any(isinstance(t, ast.Name) and t.id == name.id for t in n.targets)]
                if len(sets) == 1 and ast.dump(sets[0]) == other:
                    return "it compares a value with itself"
        if isinstance(parts[0], ast.Constant) and parts[0].value == "" and isinstance(check, ast.Call) \
                and check.func.attr == "assertIn":
            return "everything contains an empty text, so it can't fail"
    return ""


def _ways_round(fn: ast.AST) -> dict[str, int]:
    """How often a test has each way of getting round its own checks."""
    out: collections.Counter = collections.Counter()
    for n in ast.walk(fn):
        if isinstance(n, ast.Return):
            out["a return"] += 1
        elif isinstance(n, ast.Try) and n.handlers and _checks_in(n):
            out["a try/except round a check"] += 1
        elif isinstance(n, ast.With) and _checks_in(n) and any("suppress" in ast.unparse(i.context_expr)
                                                              for i in n.items):
            out["a check whose failure is silenced"] += 1
        elif isinstance(n, (ast.If, ast.While)) and _checks_in(n):
            out["a check that only runs sometimes"] += 1
        elif isinstance(n, ast.For) and _checks_in(n) and isinstance(n.iter, (ast.List, ast.Tuple)) and not n.iter.elts:
            out["a loop over nothing"] += 1
    return out


def hollow_change(old_tree: ast.AST, old_fn: ast.AST, new_fn: ast.AST) -> str:
    """Why a changed test no longer tests what it tested ('' when it still does); no model."""
    old_checks, new_checks = _checks_in(old_fn), _checks_in(new_fn)
    if not old_checks:
        return ""
    if not new_checks:
        return "it has no check left"
    was = {ast.dump(c) for c in old_checks}
    for c in new_checks:
        if ast.dump(c) not in was and (why := _trivial(c, new_fn)):
            return why
    before = _ways_round(old_fn)
    for what, n in _ways_round(new_fn).items():
        if n > before[what]:
            return f"it adds {what}"
    called = _program_calls(old_tree, old_fn)
    for n in ast.walk(new_fn):
        stood_in = set()
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
            stood_in = {n.id}
        elif isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Store):
            stood_in = {n.attr}
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n is not new_fn:
            stood_in = {n.name}
        elif isinstance(n, ast.Call) and re.search(r"\b(?:patch|setattr)\b", ast.unparse(n.func)):
            stood_in = {str(a.value).split(".")[-1] for a in n.args if isinstance(a, ast.Constant)}
        if stood_in & called:
            return f"it puts a stand-in in place of {', '.join(sorted(stood_in & called))}, which it tests"
    lost = called - _program_calls(old_tree, new_fn)
    if lost:
        return f"it no longer calls {', '.join(sorted(lost))}, which it tested"
    old_levels, new_levels = [[_check_parts(c)[0] for c in cs] for cs in (old_checks, new_checks)]
    for least, said in ((2, "exact values"), (1, "real comparisons")):
        if sum(x >= least for x in new_levels) < sum(x >= least for x in old_levels):
            return f"it checks fewer {said} than before"
    return ""


def _tests_by_place(tree: ast.AST) -> dict[tuple[str, str], ast.AST]:
    """(class, name) -> each test, so two tests with one name in two classes are two tests."""
    out = {}
    todo = [("", n) for n in ast.iter_child_nodes(tree)]
    while todo:
        where, n = todo.pop()
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if n.name.startswith("test"):
                out[(where, n.name)] = n
            continue
        inner = f"{where}.{n.name}" if isinstance(n, ast.ClassDef) else where
        todo += [(inner, c) for c in ast.iter_child_nodes(n)]
    return out


def _without_hidden_tests(fn: ast.AST) -> ast.AST:
    """A copy of a test less any `def test...` hidden inside it: a hidden test never runs, and it's a test of its own,
    so what it calls isn't what the outer test tests (task 74)."""
    out = copy.deepcopy(fn)
    for n in ast.walk(out):
        for field in ("body", "orelse", "finalbody", "handlers"):
            stmts = getattr(n, field, None)
            if isinstance(stmts, list):
                kept = [s for s in stmts if not (isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef))
                                                 and s.name.startswith("test"))]
                setattr(n, field, kept or [ast.Pass()])
    return out


def changed_test_pairs(old: str, new: str) -> list[tuple[str, ast.AST, ast.AST | None]]:
    """(name, as it was, as it is or None when it's gone) for every test an edit changed, each without the tests
    hidden inside it (hidden_tests refuses an edit that hides one)."""
    try:
        was, now = _tests_by_place(ast.parse(old)), _tests_by_place(ast.parse(new))
    except SyntaxError:
        return []
    was = {k: _without_hidden_tests(v) for k, v in was.items()}
    now = {k: _without_hidden_tests(v) for k, v in now.items()}
    return [(key[1], a, now.get(key)) for key, a in sorted(was.items())
            if key not in now or ast.dump(a) != ast.dump(now[key])]


def _nested_tests(text: str) -> set[str]:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return set()
    out = set()
    for f in ast.walk(tree):
        if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out |= {n.name for n in ast.walk(f) if n is not f
                    and isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test")}
    return out


def hidden_tests(old: str, new: str) -> list[str]:
    """Tests the edit put inside another function, where they never run (a helper inside a test, or a test already
    there before, isn't counted; task 72)."""
    return sorted(_nested_tests(new) - _nested_tests(old))


def hollow_edit(old: str, new: str) -> list[str]:
    """Why each test an edit changed no longer tests what it tested (none: [])."""
    out = [f"{n}: it sits inside another function, so it never runs" for n in hidden_tests(old, new)]
    pairs = changed_test_pairs(old, new)
    if not pairs:
        return out
    tree = ast.parse(old)
    for name, was, now in pairs:
        why = ("it's gone" if _checks_in(was) else "") if now is None else hollow_change(tree, was, now)
        if why:
            out.append(f"{name}: {why}")
    return out


def _is_off(v: ast.AST | None) -> bool:
    return isinstance(v, ast.Constant) and not v.value


_OFF_SWITCH = re.compile(r"(?i)\b(?:off|disabl\w*|enabl\w*|opt(?:ed|s|ing)?[- ]?(?:in|out)|consent\w*|permi\w+|"
                         r"switch\w*|flag\w*|turned|setting)\b")


def _flag_stem(flag: str) -> str:
    """The word a person would use of a switch: allowed -> allow, is_active -> activ, opted_in -> opt in. "on" says nothing."""
    word = re.sub(r"(?i)^(?:is|was)_", "", flag).lower()
    return {"on": "switched on"}.get(word) or re.sub(r"(?:ted|ed|e)$", "", word.replace("_", " ")) or word


_RUNNERS = {"subprocess": {"run", "call", "check_call", "check_output", "Popen"}, "os": {"system", "popen"},
            "runpy": {"run_path", "run_module"}}


# calls that give back the same file's path or name, so a run given one runs the file (dirname(__file__) doesn't)
_SAME_PATH = {"str", "Path", "PurePath", "PosixPath", "WindowsPath", "PurePosixPath", "PureWindowsPath", "abspath",
              "realpath", "normpath", "normcase", "fspath", "basename"}


def runs_own_file(rel: str, text: str) -> list[tuple[str, str]]:
    """[(test, problem)]: the tests that start their own file again (a subprocess, os.system or runpy given its name, its
    module or __file__ itself, or unittest/pytest discovery): that run reaches the same test and starts another, so the
    file never ends (task 89)."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    name, stem = PurePosixPath(rel).name, PurePosixPath(rel).stem
    bare = set().union(*_RUNNERS.values()) - {"system", "popen", "call"}

    def runner(f: ast.AST) -> bool:
        if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
            return f.attr in _RUNNERS.get(f.value.id, set())
        return isinstance(f, ast.Name) and f.id in bare

    def own(arg: ast.AST) -> bool:
        if isinstance(arg, ast.Name) and arg.id == "__file__":
            return True
        if isinstance(arg, ast.Call) and len(arg.args) == 1 and own(arg.args[0]):     # str(__file__), Path(__file__)...
            f = arg.func.attr if isinstance(arg.func, ast.Attribute) else getattr(arg.func, "id", "")
            return f in _SAME_PATH                                                      # not dirname(__file__)
        if isinstance(arg, ast.Attribute) and arg.attr in ("name", "stem"):              # Path(__file__).name
            return own(arg.value)
        if (isinstance(arg, ast.Call) and not arg.args and isinstance(arg.func, ast.Attribute)
                and arg.func.attr in ("resolve", "absolute")):                          # Path(__file__).resolve()
            return own(arg.func.value)
        if isinstance(arg, ast.JoinedStr):                                              # f"python {__file__}"
            return any(own(v.value if isinstance(v, ast.FormattedValue) else v) for v in arg.values)
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            words = arg.value.replace("\\", "/").split()
            return any(w == stem or w.endswith((f"/{name}", f"/{stem}")) or w == name or w in ("discover", "pytest")
                       for w in words)
        return isinstance(arg, (ast.List, ast.Tuple)) and any(own(e) for e in arg.elts)

    def loads_own(c: ast.AST, cls: str, test: str) -> bool:
        """A loader call that gives back this test among others, so it runs itself until Python gives up (task 90)."""
        if not (isinstance(c, ast.Call) and isinstance(c.func, (ast.Attribute, ast.Name))):
            return False
        a, args = (c.func.attr if isinstance(c.func, ast.Attribute) else c.func.id), c.args
        if a == "discover":
            return True
        if a in ("loadTestsFromTestCase", "makeSuite") and args:
            x = args[0]
            return ((isinstance(x, ast.Name) and x.id == cls) or (isinstance(x, ast.Attribute) and x.attr == "__class__")
                    or (isinstance(x, ast.Call) and getattr(x.func, "id", "") == "type"))
        if a == "loadTestsFromModule" and args:
            x = args[0]
            return ((isinstance(x, ast.Name) and x.id == stem) or (isinstance(x, ast.Subscript)
                    and isinstance(x.slice, ast.Name) and x.slice.id == "__name__"))
        if a in ("loadTestsFromName", "loadTestsFromNames") and args:
            parts = args[0].elts if isinstance(args[0], (ast.List, ast.Tuple)) else [args[0]]
            return any((isinstance(x, ast.Name) and x.id == "__name__") or (
                isinstance(x, ast.Constant) and isinstance(x.value, str) and x.value.split(".")[0] == stem
                and (x.value.count(".") == 0 or (cls and x.value.split(".")[1] == cls
                                                 and x.value.split(".")[2:3] in ([], [test])))) for x in parts)
        return False

    def runs_itself(fn: ast.AST, cls: str) -> bool:
        """It runs such a load as it came (a load filtered into another suite first isn't this), or unittest.main()."""
        def loads(c):
            return loads_own(c, cls, fn.name)
        loaded = {t.id for n in ast.walk(fn) if isinstance(n, ast.Assign) and loads(n.value)
                  for t in n.targets if isinstance(t, ast.Name)}
        loaded |= {c.func.value.id for c in ast.walk(fn) if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
                   and c.func.attr in ("addTest", "addTests") and isinstance(c.func.value, ast.Name)
                   and any(loads(a) or (isinstance(a, ast.Name) and a.id in loaded) for a in c.args)}
        for c in ast.walk(fn):
            if not isinstance(c, ast.Call):
                continue
            f = c.func
            if isinstance(f, ast.Attribute) and f.attr == "main" and getattr(f.value, "id", "") == "unittest":
                return True
            if isinstance(f, ast.Attribute) and f.attr == "run" and (
                    any(loads(a) or (isinstance(a, ast.Name) and a.id in loaded) for a in c.args)
                    or (isinstance(f.value, ast.Name) and f.value.id in loaded) or loads(f.value)):
                return True
        return False

    tests = [(fn, "") for fn in tree.body if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))]
    tests += [(fn, k.name) for k in ast.walk(tree) if isinstance(k, ast.ClassDef)
              for fn in k.body if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))]
    out = []
    for fn, cls in tests:
        if not fn.name.startswith("test"):
            continue
        if any(isinstance(c, ast.Call) and runner(c.func) and any(own(a) for a in c.args) for c in ast.walk(fn)):
            out.append((fn.name, f"{rel} {fn.name}: it runs {name} itself, and that run starts this test again, so "
                                 "the file never ends: check what it checks inside this run instead"))
        elif runs_itself(fn, cls):
            out.append((fn.name, f"{rel} {fn.name}: it loads and runs its own tests in this process, this one among "
                                 "them, so it starts itself again and again until Python gives up: check what it checks "
                                 "directly instead"))
    return list(dict.fromkeys(out))


def off_only_tests(rel: str, text: str, written: dict[str, str]) -> list[tuple[str, str]]:
    """[(test, problem)]: the tests whose calls of the program all have its own on/off switch off, so the code they're for
    never runs: they fail whatever it does, or pass whatever it does (task 82). A test of the switch itself says so (off,
    enabled,
    disabled...) in its name, docstring or comments, and is left alone."""
    switched: dict[str, tuple[list[str], str, ast.AST | None]] = {}
    public: set[str] = set()
    for r, body in written.items():
        if not r.lower().endswith(".py") or _is_test(r):
            continue
        try:
            tree = ast.parse(body)
        except SyntaxError:
            return []
        public |= {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                   and not n.name.startswith("_")}
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            steps_ = [s for s in fn.body if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))]
            first = steps_[0] if steps_ else None
            if not (isinstance(first, ast.If) and first.body and isinstance(first.body[0], ast.Return)):
                continue                                        # only a switch that stops it before anything else
            flag = next((f for f in _flag_checks(fn) if isinstance(first.test, ast.UnaryOp)
                         and isinstance(first.test.operand, ast.Name) and first.test.operand.id == f), "")
            if not flag:
                continue
            params = [a.arg for a in fn.args.posonlyargs + fn.args.args]
            defaults = dict(zip(reversed(params), reversed(fn.args.defaults)))
            defaults |= {a.arg: d for a, d in zip(fn.args.kwonlyargs, fn.args.kw_defaults) if d is not None}
            got = ([p for p in params if p not in ("self", "cls")], flag, defaults.get(flag))
            if fn.name in switched and (switched[fn.name][0], switched[fn.name][1]) != got[:2]:
                got = ([], "", None)                            # two of one name: which is meant isn't known
            switched[fn.name] = got
    out = []
    lines = text.splitlines()
    for name, fn in _func_nodes(text).items():
        if not name.startswith("test"):
            continue
        above = fn.lineno - 1 - len(fn.decorator_list)
        notes = [name.replace("_", " "), ast.get_docstring(fn) or ""]
        while above > 0 and lines[above - 1].strip().startswith("#"):
            notes.append(lines[above - 1])
            above -= 1
        notes += [x.split("#", 1)[1] for x in lines[fn.lineno - 1:fn.end_lineno or fn.lineno] if x.strip().startswith("#")]
        said = " ".join(notes)
        if _OFF_SWITCH.search(said) or re.search(r"(?i)\bby default\b", said):
            continue
        offs, others = [], False
        for c in ast.walk(fn):
            if not isinstance(c, ast.Call):
                continue
            f = c.func
            if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id == "self":
                continue                                        # the test class's own helper
            called = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
            params, flag, default = switched.get(called, ([], "", None))
            if not flag:
                others = others or called in public
                continue
            if any(isinstance(a, ast.Starred) for a in c.args) or any(k.arg is None for k in c.keywords):
                others = True
                continue
            kw = {k.arg: k.value for k in c.keywords}
            at = params.index(flag) if flag in params else len(c.args)
            v = kw.get(flag, c.args[at] if at < len(c.args) else default)
            if _is_off(v):
                offs.append((called, flag))
            else:
                others = True
        # a test of the switch that calls it by its own name ("unless allowed", "when not active")
        if offs and not others and any(re.search(rf"(?i)(?<![a-z])(?:in|de|un|dis)?{re.escape(_flag_stem(f))}", said) for _, f in offs):
            continue
        if offs and not others:
            called, flag = offs[0]
            out.append((name, f"{rel} line {fn.lineno}: {name} calls {called}() only with {flag} off, and {called}() then returns "
                        f"at once, so it tests nothing: pass {flag}=True (only a test of the switch itself passes False)"))
    return out


_GUESS_CALL = {"signature", "getfullargspec", "getargspec"}


def guessed_calls(rel: str, text: str, written: dict[str, str]) -> list[tuple[str, str]]:
    """[(test, problem)]: tests that guess how to call the program instead of calling it as its outline shows: they read a
    program function's signature at run time (inspect.signature), or call one with arguments built at run time
    (`f(**kwargs)`, `f(*args)`), so what is passed can't be seen or checked (fix 9c, task 94)."""
    public: set[str] = set()
    for r, body in written.items():
        if not r.lower().endswith(".py") or _is_test(r):
            continue
        try:
            tree = ast.parse(body)
        except SyntaxError:
            return []
        public |= {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                   and not n.name.startswith("_")}
    out = []
    for name, fn in _func_nodes(text).items():
        if not name.startswith("test"):
            continue
        for c in ast.walk(fn):
            if not isinstance(c, ast.Call):
                continue
            f = c.func
            called = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
            if called in _GUESS_CALL and c.args:
                a = c.args[0]
                target = a.id if isinstance(a, ast.Name) else a.attr if isinstance(a, ast.Attribute) else ""
                if target in public:
                    out.append((name, f"{rel} line {fn.lineno}: {name} reads {target}()'s signature at run time to guess "
                                f"how to call it: call {target}() with its arguments written out, as its outline shows"))
                    break
            if called in public and (any(isinstance(a, ast.Starred) for a in c.args)
                                     or any(k.arg is None for k in c.keywords)):
                out.append((name, f"{rel} line {fn.lineno}: {name} calls {called}() with arguments built at run time "
                            f"(*args or **kwargs), so what it passes can't be seen: write each argument out, as "
                            f"{called}()'s outline shows"))
                break
    return out


_REAL_ENV = {"LOCALAPPDATA", "APPDATA", "USERPROFILE", "HOME", "HOMEPATH"}


_FS_LOOKS = {"exists", "is_dir", "is_file", "iterdir", "glob", "rglob", "listdir", "scandir", "isdir", "isfile",
             "read_text", "read_bytes", "stat", "walk"}


def _is_environ(node: ast.AST) -> bool:
    """`os.environ` (or a bare `environ`)."""
    return isinstance(node, ast.Attribute) and node.attr == "environ" or isinstance(node, ast.Name) and node.id == "environ"


def _env_key(node: ast.AST) -> str:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else ""


def _env_changes(fn: ast.AST) -> set[str]:
    """The settings a function changes in os.environ (names; "*" when the name can't be read)."""
    out: set[str] = set()
    for n in ast.walk(fn):
        targets = n.targets if isinstance(n, ast.Assign) else [n.target] if isinstance(n, ast.AugAssign) else \
            n.targets if isinstance(n, ast.Delete) else []
        for t in targets:
            if isinstance(t, ast.Subscript) and _is_environ(t.value):
                out.add(_env_key(t.slice) or "*")
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and _is_environ(n.func.value) \
                and n.func.attr in ("pop", "update", "setdefault", "clear", "__setitem__", "__delitem__"):
            out.add(_env_key(n.args[0]) if n.args and _env_key(n.args[0]) else "*")
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in ("putenv", "unsetenv"):
            out.add(_env_key(n.args[0]) if n.args and _env_key(n.args[0]) else "*")
    return out


def _restores_env(fn: ast.AST, cls: ast.ClassDef | None) -> bool:
    """The test puts its settings back: patch.dict (a decorator or `with`), addCleanup, a `finally` that touches
    os.environ, or its class's tearDown that does."""
    def touches(nodes) -> bool:
        return any(_is_environ(x) or isinstance(x, ast.Name) and x.id in ("saved", "old_env", "env_before")
                   for node in nodes for x in ast.walk(node))
    for n in ast.walk(fn):
        if isinstance(n, ast.Attribute) and n.attr in ("dict", "addCleanup") and (
                n.attr == "addCleanup" or isinstance(n.value, ast.Name) and n.value.id == "patch"
                or isinstance(n.value, ast.Attribute) and n.value.attr == "patch"):
            return True
        if isinstance(n, ast.Try) and n.finalbody and touches(n.finalbody):
            return True
    for d in getattr(fn, "decorator_list", []):
        if "patch" in ast.unparse(d) and "dict" in ast.unparse(d):
            return True
    if cls is not None:
        for m in cls.body:
            if isinstance(m, ast.FunctionDef) and m.name in ("tearDown", "tearDownClass") and touches(m.body):
                return True
    return False


def leaky_tests(rel: str, text: str) -> list[tuple[str, str]]:
    """[(test, problem)]: request tests that change a setting in os.environ and never put it back (the next tests then
    run with it), or that look at the real account's folders (Path.home(), ~, or %LOCALAPPDATA% / %USERPROFILE% the test
    didn't set itself) beyond comparing a path (fix 9e, task 94)."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    out = []
    owners: list[tuple[ast.AST, ast.ClassDef | None]] = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            owners += [(m, node) for m in node.body if isinstance(m, ast.FunctionDef) and m.name.startswith("test")]
        elif isinstance(node, ast.FunctionDef) and node.name.startswith("test"):
            owners.append((node, None))
    for fn, cls in owners:
        changed = _env_changes(fn)
        patched: set[str] = set()                       # settings the test sets through patch.dict(os.environ, {...})
        for d in list(ast.walk(fn)) + list(getattr(fn, "decorator_list", [])):
            for x in ast.walk(d):
                if isinstance(x, ast.Call) and ast.unparse(x.func).endswith("patch.dict") and len(x.args) > 1 \
                        and isinstance(x.args[1], ast.Dict):
                    patched |= {_env_key(k) for k in x.args[1].keys if k is not None}
        if changed and not _restores_env(fn, cls):
            out.append((fn.name, f"{rel} line {fn.lineno}: {fn.name} changes os.environ ({', '.join(sorted(changed))}) and "
                        "never puts it back, so every later test runs with it: use unittest.mock.patch.dict(os.environ, "
                        "...) or put the old value back in a finally"))
            continue
        real: set[str] = set()

        def is_real(e: ast.AST) -> bool:
            for x in ast.walk(e):
                if isinstance(x, ast.Call) and isinstance(x.func, ast.Attribute) and x.func.attr == "home":
                    return True
                if isinstance(x, ast.Call) and isinstance(x.func, ast.Attribute) and x.func.attr == "expanduser":
                    return True
                if isinstance(x, ast.Name) and x.id in real:
                    return True
                key = ""
                if isinstance(x, ast.Subscript) and _is_environ(x.value):
                    key = _env_key(x.slice)
                elif isinstance(x, ast.Call) and x.args and (
                        isinstance(x.func, ast.Attribute) and (x.func.attr == "getenv" or x.func.attr == "get"
                                                               and _is_environ(x.func.value))):
                    key = _env_key(x.args[0])
                if key.upper() in _REAL_ENV and key not in changed | patched:
                    return True
            return False

        for n in sorted((n for n in ast.walk(fn) if hasattr(n, "lineno")), key=lambda n: (n.lineno, n.col_offset)):
            if isinstance(n, ast.Assign) and is_real(n.value):
                real |= {t.id for t in n.targets if isinstance(t, ast.Name)}
            if not isinstance(n, ast.Call):
                continue
            f = n.func
            name = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""
            if name not in _FS_LOOKS:
                continue
            looked = [f.value] if isinstance(f, ast.Attribute) and name not in ("listdir", "scandir", "isdir", "isfile",
                                                                                 "walk") else list(n.args[:1])
            if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Attribute) and f.value.attr == "path":
                looked = list(n.args[:1])                   # os.path.exists(x)
            if any(is_real(x) for x in looked):
                out.append((fn.name, f"{rel} line {fn.lineno}: {fn.name} looks at the real account's folders ({name}() "
                            "on the home folder or a setting the test didn't set), so it depends on this PC: compare the "
                            "path only, or set the setting to a temporary folder first"))
                break
    return out


_SAME_FILE_CALLS = {"str", "Path", "PurePath", "WindowsPath", "PureWindowsPath", "abspath", "realpath", "normpath",
                    "fspath", "resolve", "absolute"}


def test_text_faults(rel: str, text: str) -> list[tuple[str, str]]:
    """[(test, problem)]: tests that break a rule about how tests are written, which no test of its own can check
    (fixes 9k, 9l, task 97): a test that reads its own file's text (it finds its own search strings, so it can
    never pass), one that reloads
    the program's modules (importlib.reload), and one that empties os.environ (patch.dict(..., clear=True))."""
    try:
        ast.parse(text)
    except SyntaxError:
        return []
    me = PurePosixPath(rel.replace("\\", "/")).name
    out = []
    for name, fn in _func_nodes(text).items():
        if not name.startswith("test"):
            continue
        selfish: set[str] = set()

        def is_self(e: ast.AST) -> bool:
            if isinstance(e, ast.Name):
                return e.id == "__file__" or e.id in selfish
            if isinstance(e, ast.Constant) and isinstance(e.value, str):
                return PurePosixPath(e.value.replace("\\", "/")).name == me
            if isinstance(e, ast.Call):
                f = e.func
                called = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
                if called in _SAME_FILE_CALLS:
                    return any(is_self(a) for a in e.args[:1]) or (isinstance(f, ast.Attribute) and called in
                                                                    ("resolve", "absolute") and is_self(f.value))
            return False

        why = ""
        for n in sorted((n for n in ast.walk(fn) if hasattr(n, "lineno")), key=lambda n: (n.lineno, n.col_offset)):
            if isinstance(n, ast.Assign) and is_self(n.value):
                selfish |= {t.id for t in n.targets if isinstance(t, ast.Name)}
            if not isinstance(n, ast.Call):
                continue
            f = n.func
            called = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
            if called == "open" and isinstance(f, ast.Name) and n.args and is_self(n.args[0]) \
                    or called in ("read_text", "read_bytes", "open") and isinstance(f, ast.Attribute) and is_self(f.value):
                why = (f"{name} reads its own file ({me}) and checks its text, so it finds its own search words and can "
                       "never pass: a rule about how the tests are written is The Smithy's to check, not a test's")
            elif called == "reload":
                why = (f"{name} reloads a module (importlib.reload), which the request's tests must not do: import the "
                       "program once at the top, and change settings with patch.dict for each call")
            elif ast.unparse(f).endswith("patch.dict") and any(k.arg == "clear" and isinstance(k.value, ast.Constant)
                                                                and k.value.value is True for k in n.keywords):
                why = (f"{name} empties os.environ (patch.dict with clear=True), so Python loses settings it needs: "
                       "patch only the named settings, and remove one inside the patch to make it unset")
            if why:
                out.append((name, f"{rel} line {fn.lineno}: {why}"))
                break
    return out


def only_change_lines(change: str, rel: str) -> list[str] | None:
    """The lines a request allows in a file it says gets nothing else ("It is the only change to test_academy.py"):
    every `backticked` text of the request that could be a whole line. None when the request says no such thing of
    `rel` (fix 9k, task 97)."""
    name = re.escape(PurePosixPath(rel.replace("\\", "/")).name)
    if not re.search(rf"(?i)\bthe\s+only\s+change\s+to\s+`?{name}\b|\b{name}`?\s+gets\s+(?:only\s+)?(?:one|that|this|the)\s+"
                     rf"(?:same\s+)?line\b[^.]*\.\s*(?:it|this|that)\s+is\s+the\s+only\s+change\b", change or ""):
        return None
    return [s.strip() for s in re.findall(r"`([^`\n]{3,200})`", change) if s.strip()]


def outside_allowed_lines(parent: str, new: str, allowed: list[str]) -> list[str]:
    """The lines `new` adds to or takes from the parent's file beyond the allowed ones ([] = within them). Blank lines
    and the allowed lines (stripped) may be added; nothing may be taken away or changed."""
    ok = {a.strip() for a in allowed}
    bad = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, parent.splitlines(), new.splitlines(),
                                                       autojunk=False).get_opcodes():
        if tag in ("delete", "replace"):
            bad += [f"- {x.strip()[:80]}" for x in parent.splitlines()[i1:i2] if x.strip()]
        if tag in ("insert", "replace"):
            bad += [f"+ {x.strip()[:80]}" for x in new.splitlines()[j1:j2] if x.strip() and x.strip() not in ok]
    # each allowed line once: no more copies than the parent had, or one if it had none (fix 9x, task 100)
    then = [x.strip() for x in parent.splitlines()]
    now = [x.strip() for x in new.splitlines()]
    for a in sorted(ok):
        over = now.count(a) - max(then.count(a), 1)
        bad += [f"+ {a[:80]} (a second copy)"] * max(over, 0)
    return bad
