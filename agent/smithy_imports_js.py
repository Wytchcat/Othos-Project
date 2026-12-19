"""Every named import from a local JavaScript file is really exported (tasks 124 and 126: `KIT_CHARTS` imported from the
file that doesn't have it, so the built file couldn't load and the Sandbox run was spent finding that out). No model,
nothing run. Only what is read for certain is flagged: a target whose exports can't all be listed (`export * from`,
CommonJS, brackets that don't balance) is left alone, and the list of a target's exports errs on the large side.
"""
from __future__ import annotations

import posixpath
from collections import Counter
from pathlib import Path

import smithy_langs
from smithy_answers_js import lex

_EXT = (".js", ".mjs")
_OPEN, _CLOSE = ("{", "(", "["), ("}", ")", "]")


def _tokens(text: str) -> list[tuple[str, str, int]]:
    return lex(text) + [("end", "", 0)] * 3          # three spare ones, so looking ahead never runs off the end


def _declared(toks: list, i: int) -> set[str]:
    """The names a `const` / `let` / `var` starting at toks[i] declares (destructured ones too), and no fewer."""
    names: set[str] = set()
    depth, want, pattern = 0, True, False
    for k in range(i, len(toks)):
        kind, v, _ = toks[k]
        if kind == "end":
            break
        if kind == "op" and v in _OPEN:
            pattern = pattern or (want and depth == 0 and v != "(")
            depth += 1
        elif kind == "op" and v in _CLOSE:
            depth -= 1
            if depth < 0:
                break
            if depth == 0 and pattern:
                pattern, want = False, False
        elif depth == 0 and kind == "op" and v == ";":
            break
        elif depth == 0 and kind == "id" and v in ("export", "import") and toks[k + 1][1] not in ("(", "."):
            break
        elif depth == 0 and kind == "op" and v == ",":
            want = True
        elif kind == "id" and (pattern or want):
            names.add(v)
            want = want and pattern
    return names


def _listed(toks: list, i: int) -> list[list[tuple[str, str, int]]]:
    """The items of the `{ a, b as c }` that opens at toks[i], each as its tokens."""
    items, one = [], []
    for tok in toks[i + 1:]:
        if tok[0] == "end" or tok[1] == "}" and tok[0] == "op":
            break
        if tok[0] == "op" and tok[1] == ",":
            items, one = items + [one], []
        else:
            one = one + [tok]
    return [x for x in items + [one] if x]


def exports(text: str) -> set[str] | None:
    """The names a module exports, or None when they can't all be listed (then nothing is said about it)."""
    toks = _tokens(text)
    names: set[str] = set()
    depth, found = 0, False
    for i, (kind, v, _) in enumerate(toks):
        before = toks[i - 1][1] if i else ""
        after = toks[i + 1][1] if i + 1 < len(toks) else ""
        if kind == "op" and v in _OPEN:
            depth += 1
        elif kind == "op" and v in _CLOSE:
            depth -= 1
        elif kind == "id" and v in ("exports", "module") and before != "." and (
                v == "exports" and after in (".", "[") or v == "module" and after == "."):
            return None                                             # CommonJS
        elif kind == "id" and v == "export" and depth == 0 and before != "." and after != ":":
            found = True
            j = i + 1
            word = toks[j][1]
            if word == "default":
                names.add("default")
            elif word in ("const", "let", "var"):
                names |= _declared(toks, j + 1)
            elif word in ("function", "class", "async"):
                while toks[j][1] in ("function", "class", "async", "*"):
                    j += 1
                names.add(toks[j][1])
            elif word == "{":
                names |= {item[-1][1] for item in _listed(toks, j)}
            elif word == "*" and toks[j + 1][1] == "as":
                names.add(toks[j + 2][1])
            else:
                return None                                         # `export * from`, or something not known here
    return names if found and depth == 0 else None


def named_imports(text: str) -> list[tuple[str, str, int]]:
    """(name, module, line) for each name in a top-level `import { ... } from '...'`."""
    toks = _tokens(text)
    out, depth = [], 0
    for i, (kind, v, line) in enumerate(toks):
        if kind == "op" and v in _OPEN:
            depth += 1
        elif kind == "op" and v in _CLOSE:
            depth -= 1
        elif kind == "id" and v == "import" and depth == 0:
            j = i + 1
            if toks[j][0] == "id" and toks[j + 1][1] == ",":        # import main, { a } from
                j += 2
            if toks[j][1] != "{":
                continue
            end = next((k for k in range(j, len(toks)) if toks[k][1] == "}" and toks[k][0] == "op"), None)
            if end is None or toks[end + 1][1] != "from" or toks[end + 2][0] != "str":
                continue
            out += [(item[0][1], toks[end + 2][1], item[0][2]) for item in _listed(toks, j)]
    return out


def problems(folder: Path, rels: list[str]) -> tuple[list[str], int]:
    """(problems, imports looked up). Test files are left out: a name a test wants is the code's to export, and the
    test run says so."""
    out, looked, known = [], 0, {}

    def of(rel: str) -> set[str] | None:
        if rel not in known:
            path = folder / rel
            known[rel] = exports(path.read_text(encoding="utf-8-sig", errors="replace")) if path.is_file() else None
        return known[rel]

    ours = [r for r in rels if r.lower().endswith(_EXT) and (folder / r).is_file()]
    for rel in [r for r in ours if not smithy_langs.is_test(r)]:
        for name, spec, line in named_imports((folder / rel).read_text(encoding="utf-8-sig", errors="replace")):
            if not spec.startswith(("./", "../")) or not spec.lower().endswith(_EXT):
                continue
            target = posixpath.normpath(posixpath.join(posixpath.dirname(rel), spec))
            if target.startswith("..") or (have := of(target)) is None:
                continue
            looked += 1
            if name in have:
                continue
            other = next((r for r in ours if r != target and name in (of(r) or ())), "")
            hint = f"{other} exports it" if other else f"it exports {', '.join(sorted(have)[:8]) or 'nothing'}"
            out.append(f"{rel} line {line}: it imports {name} from '{spec}', but {target} doesn't export {name}, "
                       f"so {rel} can't load ({hint})")
    for rel in [r for r in ours if not smithy_langs.is_test(r)]:
        code = (folder / rel).read_text(encoding="utf-8-sig", errors="replace")
        out += misspelt_names(rel, code) + missing_names(rel, code)
    return out, looked


# the names a runtime gives without an import, so one of them is never taken for a misspelt name of the file's own
_GIVEN = frozenset("""Array ArrayBuffer BigInt Boolean Buffer DataView Error Float64Array Function Infinity Int32Array Intl
JSON Math Number Object Promise RangeError Reflect RegExp String Symbol SyntaxError TextDecoder TextEncoder TypeError
Uint16Array Uint32Array Uint8Array WeakMap WeakSet clearInterval clearTimeout console decodeURIComponent document
encodeURIComponent exports fetch globalThis isFinite localStorage module parseFloat parseInt process require
sessionStorage setInterval setTimeout structuredClone undefined window""".split())
_DECLARES = ("const", "let", "var", "function", "class", "as", "export", "import", "async")


def _one_off(a: str, b: str) -> bool:
    """One letter wrong, missing, extra or swapped. A plural, a numbered name or a change of capitals isn't."""
    if a.lower() == b.lower() or a.rstrip("s0123456789") == b.rstrip("s0123456789") or abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        d = [i for i in range(len(a)) if a[i] != b[i]]
        return len(d) == 1 or len(d) == 2 and d[1] == d[0] + 1 and a[d[0]] == b[d[1]] and a[d[1]] == b[d[0]]
    short, long = sorted((a, b), key=len)
    return any(long[:i] + long[i + 1:] == short for i in range(len(long)))


def _own_names(toks: list) -> set[str]:
    """Every name the file declares or imports: const / let / var (destructured too), function, class, import."""
    own: set[str] = set()
    for i, (kind, v, _) in enumerate(toks):
        if kind != "id":
            continue
        if v in ("const", "let", "var"):
            own |= _declared(toks, i + 1)
        elif v in ("function", "class") and toks[i + 1][0] == "id":
            own.add(toks[i + 1][1])
        elif v == "import":
            for k, w, _ in toks[i + 1:]:
                if k in ("str", "end") or w in ("from", "(", "."):
                    break
                if k == "id":
                    own.add(w)
    return own


def _params(toks: list) -> set[str]:
    """The names a function, a method, an arrow function or a `catch` takes in: every name inside a bracket pair that
    is followed by `=>` or `{`, and the one before a lone `=>`. An `if` / `while` / `switch` / `for` condition isn't one."""
    out: set[str] = set()
    for i, (kind, v, _) in enumerate(toks):
        if kind == "op" and v == "=>" and i and toks[i - 1][0] == "id":
            out.add(toks[i - 1][1])
        if not (kind == "op" and v == "("):
            continue
        depth, j = 0, i
        while j < len(toks) and toks[j][0] != "end":
            if toks[j][0] == "op" and toks[j][1] in _OPEN:
                depth += 1
            elif toks[j][0] == "op" and toks[j][1] in _CLOSE:
                depth -= 1
                if depth == 0:
                    break
            j += 1
        if toks[j + 1][1] in ("=>", "{") and not (i and toks[i - 1][1] in ("if", "while", "switch", "for", "with")):
            out |= {w for k, w, _ in toks[i + 1:j] if k == "id"}
    return out


# what a call may name without the file declaring it: keywords that take a bracket, and what browsers and Node give
_KEYWORDS = frozenset("""if for while switch catch function return typeof new delete void await yield super import do else
case throw in of with async class constructor get set static""".split())
_RUNTIME = frozenset("""Date Map Set Proxy Symbol Int8Array Int16Array Uint8ClampedArray Float32Array BigInt64Array
BigUint64Array URL URLSearchParams AbortController Event EventTarget Image FormData Blob File FileReader Worker
WebSocket Headers Request Response Intl isNaN eval encodeURI decodeURI escape unescape atob btoa alert confirm prompt
requestAnimationFrame cancelAnimationFrame queueMicrotask setImmediate clearImmediate getComputedStyle matchMedia
postMessage addEventListener removeEventListener open close importScripts define""".split())


def missing_names(rel: str, text: str) -> list[str]:
    """A function the file calls that nothing in it declares, imports or takes in as a parameter (task 133: an edit
    deleted the one `function addColumnHeadings` and left its calls, so every chart crashed and the round was lost).
    Only module files (they import or export), where every name must come from the file itself; a script file's calls
    may be to another file the page loads. Only a plain call `name(...)`: a method, a property, a method's own
    definition (`name(...) {`), a keyword, and the names the runtime gives are never named."""
    toks = _tokens(text)
    if not any(k == "id" and v in ("import", "export") and toks[i + 1][1] not in ("(", ".")
               for i, (k, v, _) in enumerate(toks)):
        return []
    known = _own_names(toks) | _params(toks) | _GIVEN | _RUNTIME | _KEYWORDS
    out, said = [], set()
    for i, (kind, v, line) in enumerate(toks):
        if kind != "id" or v in known or v in said or toks[i + 1][1] != "(" or toks[i + 1][0] != "op":
            continue
        before = toks[i - 1][1] if i else ""
        if before in (".", "?.", "#", "function", "class", "new", "get", "set", "static", "async", "*"):
            continue
        depth, j = 0, i + 1
        while j < len(toks) and toks[j][0] != "end":
            if toks[j][0] == "op" and toks[j][1] in _OPEN:
                depth += 1
            elif toks[j][0] == "op" and toks[j][1] in _CLOSE:
                depth -= 1
                if depth == 0:
                    break
            j += 1
        if toks[j + 1][1] == "{" or depth:             # a method's own definition, or brackets that don't balance
            continue
        said.add(v)
        out.append(f"{rel} line {line}: it calls {v}(), which nothing in the file declares, imports or takes in, "
                   f"so it stops with an error when run: define {v} (an edit may have deleted it) or import it")
    return out


def misspelt_names(rel: str, text: str) -> list[str]:
    """A name used once that nothing in the file declares or imports and that is one letter off a name it does (task
    129: `DMC_TO_ANCHER`, two charts crashed and the round's good work was thrown away). Narrow on purpose: a name of
    6 letters or more, used as a value (not a property, a key or a declaration)."""
    toks = _tokens(text)
    own = _own_names(toks)
    seen = Counter(v for kind, v, _ in toks if kind == "id")
    out = []
    for i, (kind, v, line) in enumerate(toks):
        if kind != "id" or len(v) < 6 or seen[v] != 1 or v in own or v in _GIVEN:
            continue
        before, after = toks[i - 1][1] if i else "", toks[i + 1][1]
        spread = before == "." and i > 2 and toks[i - 2][1] == "."          # ...name
        if not spread and before in (".", "?.", "#") + _DECLARES or after in (":", "=>"):
            continue
        if after == "(" and before in ("{", ",", "}", ";"):         # may be a method's own name
            continue
        like = sorted(n for n in own if len(n) >= 6 and _one_off(v, n))
        if like:
            out.append(f"{rel} line {line}: it uses {v}, which nothing in the file declares or imports, so it "
                       f"stops with an error when run: write {like[0]}")
    return out
