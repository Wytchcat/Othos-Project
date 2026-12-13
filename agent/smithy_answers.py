"""The Smithy: no answers in the code (change C of `Smithy plan 2026-11-29 - customer request folders and the chart
rung.md`; known problem 22).

Two ways code can pass its tests without doing the work, each found with ast, no model:
1. **A special case for a test's value** (problem 22; task 91's academy_mine.py lines 160-162 and 295-297:
   `if term == "MyVar": term = "MyClass"`, with "MyClass" a value the tests expect). An `if` that compares something
   with a constant (`==`, `is`, `in` a literal list) and then sets or returns a constant, where one of those constants
   is a value a test file uses and the request doesn't name.
2. **Data copied into the code** (a request folder's given data, change A): one list, tuple, set or dict literal in a
   program file holding 10 or more of the given data's own codes, or a string holding 10 or more of them.

Each hit is a build problem, written "FILE line N: ...", so the fix rounds see it like any other. Constants shorter than
3 characters, booleans and None, and constants the request itself names never count.
"""
from __future__ import annotations

import ast
import re

MIN_LEN = 3
DATA_RUN = 10
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9.\-]*")


def _consts(tree: ast.AST) -> set:
    out = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Constant) and isinstance(n.value, (str, int, float)) and not isinstance(n.value, bool):
            out.add(n.value)
    return out


def _counts(value, request: str) -> bool:
    """A constant that can be a test's answer: long enough, and not named by the request."""
    text = str(value)
    if len(text) < MIN_LEN or not text.strip() or re.fullmatch(r"__\w+__", text):     # `if __name__ == "__main__"`
        return False
    return text not in request


def test_values(tests: dict[str, str]) -> set:
    """Every str/number constant in the test files (the values a test may expect)."""
    out = set()
    for src in tests.values():
        try:
            out |= _consts(ast.parse(src))
        except SyntaxError:
            continue
    return out


def _compared(test: ast.AST) -> list:
    """The constants an if-test compares something with: `x == C`, `C == x`, `x is C`, `x in (C, D)`."""
    found = []
    for n in ast.walk(test):
        if isinstance(n, ast.Compare):
            for op, right in zip(n.ops, n.comparators):
                sides = [n.left, right]
                if isinstance(op, (ast.Eq, ast.Is)):
                    found += [s.value for s in sides if isinstance(s, ast.Constant)
                              and not isinstance(s.value, bool) and s.value is not None]
                if isinstance(op, ast.In) and isinstance(right, (ast.Tuple, ast.List, ast.Set)) \
                        and not isinstance(n.left, ast.Constant):
                    found += [e.value for e in right.elts if isinstance(e, ast.Constant)]
    return found


def _answers(body: list[ast.stmt]) -> list:
    """The constants the first statements of an if's body set or return (`x = C`, `return C`)."""
    out = []
    for st in body[:2]:
        if isinstance(st, (ast.Assign, ast.AnnAssign, ast.Return)) and isinstance(st.value, ast.Constant) \
                and st.value.value is not None and not isinstance(st.value.value, bool):
            out.append(st.value.value)
    return out


def _own_states(tree: ast.AST) -> dict[int, set]:
    """For each `if`, the constants the file itself assigns or returns outside that if's own body: values the code
    sets as its own states (task 98's academy_confusion.py sets tone = "worried", then compares it), which are never a
    test's input. Keyed by id() of the if node."""
    def sets(node: ast.AST) -> list:
        out = []
        for st in ast.walk(node):
            if isinstance(st, (ast.Assign, ast.AnnAssign, ast.Return)) and isinstance(st.value, ast.Constant):
                out.append((st, st.value.value))
        return out
    every = sets(tree)
    out: dict[int, set] = {}
    for n in ast.walk(tree):
        if isinstance(n, ast.If):
            inside = {id(st) for st, _ in sets(ast.Module(body=n.body, type_ignores=[]))}
            out[id(n)] = {v for st, v in every if id(st) not in inside}
    return out


def special_cases(rel: str, src: str, values: set, request: str) -> list[str]:
    """The `if` statements in one program file that special-case a test's value."""
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return []
    hits = []
    states = _own_states(tree)
    for n in ast.walk(tree):
        if not isinstance(n, ast.If):
            continue
        compared, answers = _compared(n.test), _answers(n.body)
        if not compared or not answers:
            continue
        if any(isinstance(x, ast.Name) and x.id == "__name__" for x in ast.walk(n.test)):
            continue      # `if __name__ == "__main__":` and its example values
        if all(c in states.get(id(n), set()) for c in compared):
            continue      # a state the file sets itself (`tone = "worried"` ... `if tone == "worried"`), not an input
        theirs = [c for c in compared + answers if c in values and _counts(c, request)]
        if theirs:
            hits.append(f"{rel} line {n.lineno}: a special case for a test's value: it compares with "
                        f"{', '.join(repr(c) for c in compared[:3])} and then gives {repr(answers[0])}, and the tests use "
                        f"{', '.join(repr(c) for c in theirs[:3])}. The code must work for any input, not one test's "
                        "value: take the special case out and fix the general rule")
    return hits


def data_tokens(texts: dict[str, str]) -> set[str]:
    """The codes in given data files: tokens with a digit in them, 3+ characters (`0224`, `6214.0`, `16243`)."""
    out = set()
    for t in texts.values():
        out |= {w for w in _TOKEN.findall(t) if len(w) >= MIN_LEN and any(c.isdigit() for c in w)}
    return out


def copied_data(rel: str, src: str, tokens: set[str]) -> list[str]:
    """Literals in one program file that hold DATA_RUN or more of the given data's codes."""
    if not tokens:
        return []
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return []
    hits, seen = [], set()
    for n in ast.walk(tree):
        if isinstance(n, (ast.List, ast.Tuple, ast.Set, ast.Dict)):
            elts = list(n.keys) + list(n.values) if isinstance(n, ast.Dict) else list(n.elts)
            got = {str(e.value) for e in elts if isinstance(e, ast.Constant) and str(e.value) in tokens}
        elif isinstance(n, ast.Constant) and isinstance(n.value, str):
            got = {w for w in _TOKEN.findall(n.value) if w in tokens}
        else:
            continue
        line = getattr(n, "lineno", 0)
        if len(got) >= DATA_RUN and line not in seen:
            seen.add(line)
            hits.append(f"{rel} line {line}: {len(got)} of the given data's codes are written into the code "
                        f"({', '.join(sorted(got)[:5])}, ...). The program must read them from the data files, not "
                        "hold a copy")
    return hits


def problems(written: dict[str, str], is_test, request: str, given_data: dict[str, str] | None = None) -> list[str]:
    """Both checks over a build's Python program files (tests and given files aside)."""
    tests = {r: s for r, s in written.items() if r.endswith(".py") and is_test(r)}
    values = test_values(tests)
    tokens = data_tokens(given_data or {})
    out = []
    for rel, src in sorted(written.items()):
        if not rel.endswith(".py") or is_test(rel) or (given_data and rel in given_data):
            continue
        out += special_cases(rel, src, values, request)
        out += copied_data(rel, src, tokens)
    return out
