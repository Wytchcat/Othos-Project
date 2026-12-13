"""The Smithy: what a JavaScript test file checks, for the guards that keep a test from being weakened (base work step
2b; the Python guards read the syntax tree in smithy_jobs). Read with smithy_answers_js.lex, so text in
strings, templates, regular expressions and comments is never taken for code.

- check_count: the checks a file makes: calls of assert (and assert.x), expect, names imported from node:assert, and
  the file's own check helpers (a function whose body calls one of those, throws, exits, or prints a "FAIL").
- test_names: the names of test('...'), it('...'), describe('...') and of the own helpers' checks: check('...').
- skip_count: ways to skip: .skip( .todo( xit( xtest( xdescribe( and { skip: ... } / { todo: ... }.
- silencer_count: comments that silence the checkers: eslint-disable, @ts-ignore, @ts-nocheck, @ts-expect-error.
"""
from __future__ import annotations

import re

from smithy_answers_js import _match as _close, lex     # _match: the bracket that closes toks[i]

_ROOTS = {"assert", "expect"}
_ASSERT_MODULES = {"assert", "node:assert", "assert/strict", "node:assert/strict"}
_TEST_CALLS = {"test", "it", "describe", "suite"}
_SKIP_CALLS = {"xit", "xtest", "xdescribe"}
_FAIL = re.compile(r"(?i)\bfail")
_SILENCER = re.compile(r"(?i)eslint-disable|@ts-(?:ignore|nocheck|expect-error)\b")


def _imported(toks: list) -> set[str]:
    """Local names imported from node:assert: `import { equal, ok as yes } from 'node:assert'`."""
    out = set()
    for i, t in enumerate(toks):
        if t[:2] == ("id", "import") and i + 1 < len(toks) and toks[i + 1][1] == "{":
            end = _close(toks, i + 1)
            if end + 2 < len(toks) and toks[end + 1][1] == "from" and toks[end + 2][1] in _ASSERT_MODULES:
                names, k = [x[1] for x in toks[i + 2:end] if x[0] == "id"], 0
                while k < len(names):                  # `a as b` brings in b
                    as_ = k + 2 < len(names) and names[k + 1] == "as"
                    out.add(names[k + 2] if as_ else names[k])
                    k += 3 if as_ else 1
    return out


def _helpers(toks: list) -> dict[str, tuple[int, int]]:
    """{name: (body start, body end)} for each function declared with a block body: `function f(...) {`,
    `const f = (...) => {`, `const f = function (...) {`."""
    out = {}
    for i, t in enumerate(toks):
        if t[0] != "id":
            continue
        if t[1] == "function" and i + 2 < len(toks) and toks[i + 1][0] == "id" and toks[i + 2][1] == "(":
            name, k = toks[i + 1][1], _close(toks, i + 2) + 1
        elif i + 1 < len(toks) and toks[i + 1][1] == "=" and (i == 0 or toks[i - 1][1] != "."):
            k = i + 2
            if k < len(toks) and toks[k][1] == "async":
                k += 1
            if k < len(toks) and toks[k][1] == "function":
                k += 1
            if k < len(toks) and toks[k][1] == "(":
                k = _close(toks, k) + 1
            elif k < len(toks) and toks[k][0] == "id":
                k += 1
            else:
                continue
            if k < len(toks) and toks[k][1] == "=>":
                k += 1
            name = t[1]
        else:
            continue
        if k < len(toks) and toks[k][1] == "{":
            out[name] = (k, _close(toks, k))
    return out


def _checkers(toks: list) -> set[str]:
    """The names whose calls are checks: assert, expect, names from node:assert, and the file's own helpers that call
    one of those, throw, exit, or print or keep a "FAIL"."""
    roots = _ROOTS | _imported(toks)
    helpers = _helpers(toks)
    found = set(roots)
    while True:
        more = set()
        for name, (a, b) in helpers.items():
            if name in found:
                continue
            body = toks[a:b]
            if any(x[0] == "id" and (x[1] in found or x[1] in ("throw", "exitCode") or
                                     x[1] == "exit" and k and body[k - 1][1] == ".")
                   or x[0] in ("str", "tpl") and _FAIL.search(x[1]) for k, x in enumerate(body)):
                more.add(name)
        if not more:
            return found
        found |= more


def _calls(toks: list, names: set[str]) -> list[int]:
    """The token index of each call of one of `names` (also `assert.equal(...)`, `expect(x).toBe(y)` once), never a
    declaration or a property of something else."""
    out = []
    for i, t in enumerate(toks):
        if t[0] != "id" or t[1] not in names:
            continue
        if i and (toks[i - 1][1] == "function" or toks[i - 1][1] in (".", "?.") and t[1] not in _ROOTS):
            continue                                    # node:test's t.assert.ok(...) is a check too
        k = i + 1
        while k + 1 < len(toks) and toks[k][1] in (".", "?.") and toks[k + 1][0] == "id":
            k += 2
        if k < len(toks) and toks[k][1] == "(":
            out.append(i)
    return out


def check_count(text: str) -> int:
    """How many checks a JavaScript test file makes (a call in a loop counts once, as in the Python count). What a
    check helper does inside itself isn't counted: each call of the helper is."""
    toks = lex(text or "")
    found = _checkers(toks)
    own = [(a, b) for name, (a, b) in _helpers(toks).items() if name in found]
    return sum(1 for i in _calls(toks, found) if not any(a <= i < b for a, b in own))


def test_names(text: str) -> set[str]:
    """The names of the file's tests: test('name', ...), it(...), describe(...), and its own checks: check('name', ...)."""
    toks = lex(text or "")
    found = _checkers(toks) - _ROOTS
    out = set()
    for i, t in enumerate(toks):
        if t[0] != "id" or t[1] not in _TEST_CALLS | _SKIP_CALLS | found or (i and toks[i - 1][1] in (".", "?.")):
            continue
        k = i + 1
        while k + 1 < len(toks) and toks[k][1] == "." and toks[k + 1][0] == "id":
            k += 2
        if k < len(toks) and toks[k][1] == "(":
            # the first argument that is a string on its own: check('name', ok) and verify(ok, 'name') alike
            end, depth = _close(toks, k), 0
            for j in range(k + 1, end):
                x = toks[j]
                if x[0] == "op" and x[1] in "([{":
                    depth += 1
                elif x[0] == "op" and x[1] in ")]}":
                    depth -= 1
                elif depth == 0 and x[0] in ("str", "tpl") and toks[j - 1][1] in ("(", ",") \
                        and toks[j + 1][1] in (",", ")") and x[1].strip():
                    out.add(x[1])
                    break
    return out


def skip_count(text: str) -> int:
    """Ways the file's tests can skip: test.skip(, t.skip(, .todo(, xit(, and a { skip: ... } or { todo: ... } option."""
    toks = lex(text or "")
    n = 0
    for i, t in enumerate(toks):
        if t[0] != "id":
            continue
        nxt = toks[i + 1][1] if i + 1 < len(toks) else ""
        prev = toks[i - 1][1] if i else ""
        if t[1] in ("skip", "todo") and (prev == "." and nxt == "(" or prev in ("{", ",") and nxt == ":"):
            n += 1
        elif t[1] in _SKIP_CALLS and nxt == "(" and prev != ".":
            n += 1
    return n


def silencer_count(text: str) -> int:
    """Comments that silence the checkers (eslint-disable, @ts-ignore, @ts-nocheck, @ts-expect-error)."""
    return sum(len(_SILENCER.findall(x[1])) for x in lex(text or "", comments=True) if x[0] in ("lc", "bc"))
