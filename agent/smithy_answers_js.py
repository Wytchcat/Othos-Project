"""The Smithy: no answers in JavaScript code (change C-js of `Smithy plan 2026-12-03 - changes F, C-js and C2 for rung
1b.md`; the same two checks as `smithy_answers.py`, which looks at Python only).

1. **Data copied into code:** one array or object literal holding 10 or more of the given data's own codes, or one
   string or template holding 10 or more of them.
2. **A special case for a test's value:** `if (x === "V") return "W"`, `case "V": return "W"`, and an object map of 3 or
   more entries whose keys are values a test uses.

A small token scanner, not a parser: it skips comments and regular expressions, reads strings and templates, and
matches brackets. It finds the usual shapes; obfuscated or computed copies get past it, as in the Python check. The
rules for what counts (length, request names, a state the file sets itself) are `smithy_answers`'s own.
"""
from __future__ import annotations

import re

import smithy_answers as sa

JS_EXT = (".js", ".mjs", ".cjs")
_TOK = re.compile(r"""(?P<ws>\s+)|(?P<lc>//[^\n]*)|(?P<bc>/\*.*?\*/)|(?P<str>"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*')
    |(?P<tpl>`)|(?P<num>\d[\w.]*)|(?P<id>[A-Za-z_$][\w$]*)|(?P<op>[=!]==?|=>|[<>]=|\?\.|.)""", re.X | re.S)
_REGEX_AFTER = {"return", "typeof", "case", "in", "of", "delete", "void", "throw", "new", "else", "do", "yield"}
_VALUE_BEFORE = {"return", "default"}                    # `return {` and `export default [` start a literal
_LITERAL_OPEN_AFTER = set("=(,:[?|&")


def _template_end(src: str, i: int) -> int:
    """The index after the template that starts at src[i] == "`" (its ${...} parts skipped, however nested)."""
    depth, i = 0, i + 1
    while i < len(src):
        c = src[i]
        if c == "\\":
            i += 1
        elif depth == 0 and c == "`":
            return i + 1
        elif c == "$" and src[i + 1:i + 2] == "{":
            depth, i = depth + 1, i + 1
        elif depth and c == "{":
            depth += 1
        elif depth and c == "}":
            depth -= 1
        i += 1
    return len(src)


def _regex_end(src: str, i: int) -> int:
    """The index after the regular expression that starts at src[i] == "/", or -1 if it is not one (no end on the line)."""
    j, in_class = i + 1, False
    while j < len(src) and src[j] != "\n":
        c = src[j]
        if c == "\\":
            j += 1
        elif c == "[":
            in_class = True
        elif c == "]":
            in_class = False
        elif c == "/" and not in_class:
            j += 1
            while j < len(src) and src[j].isalpha():
                j += 1
            return j
        j += 1
    return -1


def lex(src: str, comments: bool = False) -> list[tuple[str, str, int]]:
    """(kind, text, line) for each token but comments: kind is str, tpl, num, id, op or re (a regular expression, its
    text left out). A string's text has no quotes; a template's text has its ${...} parts cut out. With `comments`,
    the comments follow the code's tokens, as lc (// ...) and bc (/* ... */)."""
    out, notes, i, line = [], [], 0, 1
    while i < len(src):
        m = _TOK.match(src, i)
        kind, text, end = m.lastgroup, m.group(), m.end()
        start = line
        if kind == "tpl":
            end = _template_end(src, i)
            body = src[i + 1:end - 1]
            out.append(("tpl", re.sub(r"\$\{(?:[^{}]|\{[^{}]*\})*\}", "", body), start))
        elif kind == "op" and text == "/" and (not out or (out[-1][0] == "op" and out[-1][1] not in ")]}")
                                               or (out[-1][0] == "id" and out[-1][1] in _REGEX_AFTER)):
            stop = _regex_end(src, i)
            if stop > 0:
                end = stop
                out.append(("re", "", start))
            else:
                out.append(("op", text, start))
        elif kind == "str":
            out.append(("str", text[1:-1], start))
        elif kind in ("lc", "bc"):
            notes.append((kind, text, start))
        elif kind != "ws":
            out.append((kind, text, start))
        line += src.count("\n", i, end)
        i = end
    return out + notes if comments else out


def _opens_literal(toks: list, i: int) -> bool:
    """Is the bracket at toks[i] an array or object literal (not an index, a block, or a function's body)?"""
    prev = toks[i - 1] if i else None
    if toks[i][1] == "[":
        return prev is None or prev[0] == "op" and prev[1] not in ")]" or prev[0] == "id" and prev[1] in _REGEX_AFTER | _VALUE_BEFORE
    return prev is not None and (prev[0] == "op" and prev[1] in _LITERAL_OPEN_AFTER
                                 or prev[0] == "id" and prev[1] in _VALUE_BEFORE)


def _literals(toks: list) -> list[dict]:
    """Each array/object literal: its first line, every string or number in it (nested literals too, a call or function
    body not), and its `"key": value` entries."""
    stack, out, switch_end = [], [], -1
    for i, (kind, text, line) in enumerate(toks):
        if kind == "op" and text in "([{":
            opens = text != "(" and (_opens_literal(toks, i) or i == switch_end + 1)      # a switch's cases count too
            stack.append({"line": line, "lits": [], "keys": [], "open": opens,
                          "switch": i > 0 and toks[i - 1][:2] == ("id", "switch")})
        elif kind == "op" and text in ")]}" and stack:
            frame = stack.pop()
            if text == ")" and frame["switch"]:
                switch_end = i
            if frame["open"]:
                out.append(frame)
        elif kind in ("str", "num"):
            for frame in reversed(stack):
                if not frame["open"]:
                    break
                frame["lits"].append(text)
            if kind == "str" and stack and stack[-1]["open"] and toks[i + 1:i + 2] and toks[i + 1][1] == ":" \
                    and i + 3 < len(toks) and toks[i + 2][0] in ("str", "num") and toks[i + 3][1] in (",", "}"):
                stack[-1]["keys"].append(text)
    return out


def copied_data(rel: str, toks: list, tokens: set[str]) -> list[str]:
    """Literals in one JavaScript file that hold DATA_RUN or more of the given data's codes."""
    if not tokens:
        return []
    hits, seen = [], set()
    found = [(f["line"], {t for t in f["lits"] if t in tokens}) for f in _literals(toks)]
    found += [(line, {w for w in sa._TOKEN.findall(text) if w in tokens}) for kind, text, line in toks
              if kind in ("str", "tpl")]
    for line, got in found:
        if len(got) >= sa.DATA_RUN and line not in seen:
            seen.add(line)
            hits.append(f"{rel} line {line}: {len(got)} of the given data's codes are written into the code "
                        f"({', '.join(sorted(got)[:5])}, ...). The program must read them from the data files, not "
                        "hold a copy")
    return hits


def _match(toks: list, i: int) -> int:
    """The index of the bracket that closes the one at toks[i] (len(toks) when it never closes)."""
    depth = 0
    for j in range(i, len(toks)):
        if toks[j][0] == "op" and toks[j][1] in "([{":
            depth += 1
        elif toks[j][0] == "op" and toks[j][1] in ")]}":
            depth -= 1
            if depth == 0:
                return j
    return len(toks)


def _ends(toks: list, k: int) -> bool:
    """Does a statement end before toks[k]: a `;`, a `}`, the file's end, or a new line?"""
    return k >= len(toks) or toks[k][1] in (";", "}") or toks[k][2] > toks[k - 1][2]


def _answer_at(toks: list, k: int) -> tuple[str | None, int]:
    """(the constant, the index after the statement) for `return C` or `name = C` at toks[k]; else (None, k)."""
    if toks[k][:2] == ("id", "return") and k + 1 < len(toks) and toks[k + 1][0] in ("str", "num") \
            and _ends(toks, k + 2):
        return toks[k + 1][1], k + 2
    j = k
    if toks[j][0] == "id":
        while j + 2 < len(toks) and toks[j + 1][1] == "." and toks[j + 2][0] == "id":
            j += 2
        if j + 2 < len(toks) and toks[j + 1][:2] == ("op", "=") and toks[j + 2][0] in ("str", "num") \
                and _ends(toks, j + 3):
            return toks[j + 2][1], j + 3
    return None, k


def _answers(toks: list, k: int, count: int = 2) -> tuple[list[str], int]:
    """The constants the first `count` statements from toks[k] set or return, and the index where they end."""
    out = []
    for _ in range(count):
        if k >= len(toks) or toks[k][1] == "}":
            break
        value, after = _answer_at(toks, k)
        if value is not None:
            out.append(value)
            k = after + (1 if after < len(toks) and toks[after][1] == ";" else 0)
        else:
            j = k                                       # not one: skip to the end of that statement
            while j < len(toks) and toks[j][1] not in (";", "}"):
                j = _match(toks, j) + 1 if toks[j][1] in ("(", "[", "{") else j + 1
            k = j + (1 if j < len(toks) and toks[j][1] == ";" else 0)
    return out, k


def _compared(cond: list) -> list[str]:
    """The constants an if's condition compares with: `x === C`, `C == x`, `[C, D].includes(x)`."""
    found = []
    for k, (kind, text, _) in enumerate(cond):
        if kind == "op" and text in ("==", "==="):
            found += [t[1] for t in (cond[k - 1] if k else None, cond[k + 1] if k + 1 < len(cond) else None)
                      if t and t[0] in ("str", "num")]
        elif kind == "id" and text == "includes" and k >= 2 and cond[k - 1][1] == "." and cond[k - 2][1] == "]":
            j = k - 2
            while j > 0 and cond[j][1] != "[":
                j -= 1
            found += [t[1] for t in cond[j:k] if t[0] in ("str", "num")]
    return found


def _own_states(toks: list) -> list[tuple[int, str]]:
    """(index, constant) wherever the file sets a constant (`x = C`) or returns one: its own states, never a test's input."""
    return [(k, v) for k in range(len(toks)) for v, _ in [_answer_at(toks, k)] if v is not None]


def special_cases(rel: str, toks: list, values: set, request: str) -> list[str]:
    """The `if` and `case` statements in one JavaScript file that special-case a test's value, and object maps of them."""
    cases, states = [], _own_states(toks)
    for i, (kind, text, line) in enumerate(toks):
        if kind == "id" and text == "if" and i + 1 < len(toks) and toks[i + 1][1] == "(":
            close = _match(toks, i + 1)
            compared = _compared(toks[i + 2:close])
            braced = close + 1 < len(toks) and toks[close + 1][1] == "{"      # a bare body is one statement
            answers, end = _answers(toks, close + 1 + braced, 2 if braced else 1)
            cases.append((line, compared, answers, i, end))
        elif kind == "id" and text == "case" and i + 2 < len(toks) and toks[i + 1][0] in ("str", "num") \
                and toks[i + 2][1] == ":":
            answers, end = _answers(toks, i + 3)
            cases.append((line, [toks[i + 1][1]], answers, i, end))
    hits = []
    for line, compared, answers, begin, end in cases:
        if not compared or not answers:
            continue
        own = {v for k, v in states if not begin <= k < end}
        if all(c in own for c in compared):
            continue                                    # a state the file sets itself, not an input
        theirs = [c for c in compared + answers if c in values and sa._counts(c, request)]
        if theirs:
            hits.append(f"{rel} line {line}: a special case for a test's value: it compares with "
                        f"{', '.join(repr(c) for c in compared[:3])} and then gives {answers[0]!r}, and the tests use "
                        f"{', '.join(repr(c) for c in theirs[:3])}. The code must work for any input, not one test's "
                        "value: take the special case out and fix the general rule")
    for f in _literals(toks):
        theirs = [k for k in f["keys"] if k in values and sa._counts(k, request)]
        if len(theirs) >= 3:
            hits.append(f"{rel} line {f['line']}: a map of the test's own values ({', '.join(repr(k) for k in theirs[:3])}, "
                        "...) to fixed answers. The code must work for any input, not one test's values: take the map "
                        "out and fix the general rule")
    return hits


def problems(written: dict[str, str], is_test, request: str, given_data: dict[str, str] | None = None,
             given=()) -> list[str]:
    """Both checks over a build's JavaScript program files (tests, given files and given data aside)."""
    lexed = {r: lex(s) for r, s in written.items() if r.lower().endswith(JS_EXT)}
    if not lexed:
        return []
    values = {str(v) for v in sa.test_values({r: s for r, s in written.items() if r.endswith(".py") and is_test(r)})}
    for r, toks in lexed.items():
        if is_test(r):
            values |= {text for kind, text, _ in toks if kind in ("str", "num")}
    tokens, out = sa.data_tokens(given_data or {}), []
    for rel, toks in sorted(lexed.items()):
        if is_test(rel) or rel in given or (given_data and rel in given_data):
            continue
        out += special_cases(rel, toks, values, request)
        out += copied_data(rel, toks, tokens)
    return out
