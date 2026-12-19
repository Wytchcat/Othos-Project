"""The Smithy's verify stage: a written build checked, fixed and reported on (`_verify_build`, called by run_build).

- The one gate: the build's tests in the Sandbox, the given files unchanged, the build check. Nothing else decides
  COMPLETE; the checklist and the README reading are notes.
- The fix rounds: failing tests and missing changes sent back as edits, with the guards that keep a test from being
  bent or weakened (`_vb_*` are `_verify_build`'s helpers, lifted out of it in round 6a; each takes what it reads).
- Judging a test that keeps failing (`judge_test`, `judge_tests`), the request's own tests corrected once, and the
  notes and truth lines the report is written from.
"""
from __future__ import annotations

import logging
import ast
import collections
import difflib
import functools
import hashlib
import io
import json
import os
import re
import shutil
import textwrap
import time
import tokenize
from pathlib import (Path, PurePosixPath)

import smithy_write
import smithy_answers
import smithy_answers_js
import smithy_baseline
import smithy_checkers
import smithy_course
import smithy_diagnose
import smithy_given
import smithy_langs
import smithy_notes
import smithy_sandbox
import worker_backend
import worker_cloud
import worker_shared
from smithy_buildcheck import (_DEAD_CODE, _WORD, _is_test, blocks_tests, build_problems, drop_repeated_imports,
                               net_ok_for, py_import_problems, stdlib_patch_problems)
from smithy_notes import (_CORRECTED, _RUN_CHECK, _json_reply, _readme_item, is_run_check, late_item, named_tests,
                          numbered_items, readme_items, sub_points)
from smithy_plan import (_STDLIB_ONLY, _WANTS_TESTS, _names, _retest_orders, _test_parts, request_lock,
                         retest_sentences, safe_rel)
from smithy_prompts import SYSTEM
from smithy_testguard import (REQUEST_TESTS, _assert_count, _breaks, _flag_checks, _func_nodes, _is_off, _nested_tests,
                              _norm, added_fields, added_silencers, added_skips, aimed_call_problems, broken_tests,
                              copied_tests, drop_tests, guessed_calls, hidden_tests, hollow_change, hollow_edit,
                              leaky_tests, never_fail, off_only_tests, only_change_lines, outside_allowed_lines,
                              part_word_checks, restore_tests, runs_own_file, skipping_tests, skips_as_failures,
                              test_rules_refused, test_text_faults, weakened_tests)
from smithy_write import (EXTRA_FIX_ROUNDS, _BRACES, _F841, _NO_UNUSED, _edit_messages, _file_messages,
                          apply_edits, fence_note, lost_use, misspelt_since, new_unused, paths_off_base, stable_start,
                          stray_fence)
from worker_cloud import (BudgetOut, TooLongForLocal)
from worker_queue import SMITHY
from worker_shared import (RULES, redact)

log = logging.getLogger("worker")
steps = logging.getLogger("worker.step")     # plain step lines (Progress window, Othos's Task Mode)


def inside(folder: Path, rel: str) -> Path:
    """The file's real path, checked again after resolving: it must stay in the folder."""
    root = folder.resolve()
    target = (root / safe_rel(rel)).resolve()
    if not target.is_relative_to(root) or target == root:
        raise ValueError(f"outside the build folder: {rel!r}")
    return target


def _failing_files(out: str, test: str, code: list[str], same: set[str]) -> list[str]:
    """The build files a failed test run points at, in order: the ones its tracebacks name (`File "...\\x.py"`),
    then the ones whose name matches a failing test (FAIL: test_complex_confusion_detected ... TestConfusion ->
    academy_confusion.py), the test file last if it's named. Files the plan keeps the same are left out, and the most
    imported files don't come first for that alone (task 55). Never another test file: a test's failure is in the code
    it tests or in itself (task 58)."""
    pick = [r for r in code if r not in same and (r == test or not smithy_langs.is_test(r))]
    found: list[str] = []
    for m in re.finditer(r'File "([^"]+)"', out):
        name = re.split(r"[\\/]", m.group(1))[-1].lower()
        found += [r for r in pick if Path(r).name.lower() == name and r not in found]
    heads = " ".join(re.findall(r"(?m)^(?:FAIL|ERROR): (.*)$", out))
    words = set(re.findall(r"[a-z]+", re.sub(r"([a-z])([A-Z])", r"\1 \2", heads).lower().replace("_", " ")))
    for r in pick:
        parts = [w for w in Path(r).stem.lower().split("_") if len(w) >= 4 and w != "test"]
        if r not in found and parts and parts[-1] in words:
            found.append(r)
    return [r for r in found if r != test] + ([test] if test in found else [])


def outline(path: str, body: str) -> str:
    """A short view of a file for this PC's model: a Python file's imports, constants, and each function and class
    with its signature and the first line of its docstring; another file's first lines."""
    if path.lower().endswith(".py"):
        try:
            tree = ast.parse(body)
        except SyntaxError:
            tree = None
        if tree is not None:
            out = []

            def doc1(n):
                d = ast.get_docstring(n) or ""
                return f'    """{d.splitlines()[0][:120]}"""' if d.strip() else ""

            def sig(n, pad=""):
                line = (ast.get_source_segment(body, n) or "").split("\n")[0].rstrip()
                return pad + line + (" ..." if not line.endswith(":") else "")

            for n in tree.body:
                if isinstance(n, (ast.Import, ast.ImportFrom)):
                    out.append(ast.get_source_segment(body, n) or "")
                elif isinstance(n, (ast.Assign, ast.AnnAssign)):
                    seg = (ast.get_source_segment(body, n) or "").split("\n")[0]
                    out.append(seg[:120] + (" ..." if len(seg) > 120 or "\n" in (ast.get_source_segment(body, n) or "") else ""))
                elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    out += [sig(n)] + ([doc1(n)] if doc1(n) else [])
                elif isinstance(n, ast.ClassDef):
                    out += [sig(n)] + ([doc1(n)] if doc1(n) else [])
                    for m in n.body:
                        if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            out.append(sig(m, "    "))
            return "\n".join(x for x in out if x)
    lines = body.splitlines()
    return "\n".join(lines[:30]) + (f"\n(... {len(lines) - 30} more lines)" if len(lines) > 30 else "")


_SECTION = re.compile(r"(?ms)^--- (?P<path>[^\n]+?) ---(?P<rest>[^\n]*)\n(?P<body>.*?)(?=^--- [^\n]+? ---|\Z)")


def shrink_for_local(messages: list[dict], tokens: int) -> list[dict]:
    """The same step, smaller, for this PC's model, so it can make progress until the free tokens are back (task 55).
    The files the step's last
    message names stay whole; every other file shown as `--- path ---` becomes its outline, the largest first, until
    the step fits. Nothing is changed when it already fits."""
    if worker_cloud.prompt_tokens(messages) <= tokens:
        return messages
    last = next((m["content"] for m in reversed(messages) if m.get("role") == "user"), "")
    out = [dict(m) for m in messages]
    found = []                                         # (size, message index, path)
    for i, m in enumerate(out):
        for s in _SECTION.finditer(str(m.get("content", ""))):
            name = PurePosixPath(s.group("path").strip()).name
            if name and name not in last and len(s.group("body")) > 400:
                found.append((len(s.group("body")), i, s.group("path")))
    # still too big: the files the last message names become outlines too, all but the one being edited (task 56)
    # the file being edited is shown whole in its own message, so its copy among the files is an outline first
    editing = {PurePosixPath(m.group(1)).name for m in (_EDITING.search(str(x.get("content", ""))) for x in out) if m}
    twice, named = [], []
    if editing:
        for i, m in enumerate(out):
            for s in _SECTION.finditer(str(m.get("content", ""))):
                name = PurePosixPath(s.group("path").strip()).name
                if name and name in last and len(s.group("body")) > 400:
                    (twice if name in editing else named).append((len(s.group("body")), i, s.group("path")))
    for _, i, path in twice + sorted(found, reverse=True) + sorted(named, reverse=True):
        def swap(s, path=path):
            if s.group("path") != path:
                return s.group(0)
            return (f"--- {path} --- (outline only: its names and signatures; the whole file is in the build)\n"
                    + outline(path, s.group("body")) + "\n\n")
        out[i]["content"] = _SECTION.sub(swap, str(out[i]["content"]))
        if worker_cloud.prompt_tokens(out) <= tokens:
            return out
    # still too big with every other file as an outline: the outlines of files this step doesn't name are left out,
    # the largest first, until it fits, and only when that makes it fit (a provider refuses a step over its tokens a
    # minute; task 78). The step is told which were left out, by name.
    unnamed, outlined = [], out
    out = [dict(m) for m in outlined]
    for i, m in enumerate(out):
        for s in _SECTION.finditer(str(m.get("content", ""))):
            name = PurePosixPath(s.group("path").strip()).name
            if name and name not in last and name not in editing and s.group("body").strip():
                unnamed.append((len(s.group("body")), i, s.group("path")))
    for _, i, path in sorted(unnamed, reverse=True):
        def drop(s, path=path):
            if s.group("path") != path:
                return s.group(0)
            return f"--- {path} --- (left out of this step to fit; not part of it)\n\n"
        out[i]["content"] = _SECTION.sub(drop, str(out[i]["content"]))
        if worker_cloud.prompt_tokens(out) <= tokens:
            return out
    return outlined                                    # leaving files out can't make it fit: they stay outlines


_EDITING = re.compile(r"^The current (\S+) \(the whole file\)", re.M)


def _failing_test_code(test_path: Path, out: str, limit: int = 6000) -> str:
    """The source of each test function the output says FAIL or ERROR, so a fix sees what was asked, not only
    "AssertionError: False is not true" (task 55)."""
    names = re.findall(r"(?m)^(?:FAIL|ERROR): (\w+)", out)
    try:
        src = test_path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(src)
    except (OSError, SyntaxError):
        return ""
    parts = [ast.get_source_segment(src, n) or "" for n in ast.walk(tree)
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
    text = "\n\n".join(p for p in parts if p)
    return text[:limit]


def _test_funcs(test_path: Path, names: list[str]) -> dict[str, str]:
    """{test function name: its source} for the named tests ('' when the file doesn't parse)."""
    try:
        src = test_path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(src)
    except (OSError, SyntaxError):
        return {}
    return {n.name: ast.get_source_segment(src, n) or "" for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names}


def _backed_by_request(src: str, request: str) -> bool:
    """A test that uses the request's own words: a string in it of 20 or more characters that is in the request
    word for word: its failure is the code's fault, never "the test may disagree" (task 57)."""
    req = _norm(request).lower()
    found = [a or b for a, b in re.findall(r"\"([^\"\n]{20,})\"|'([^'\n]{20,})'", src)]
    return any(_norm(s).lower() in req for s in found)


def _changed_tests(old: str, new: str, names: set[str]) -> list[str]:
    """Which of these test functions an edit changed (or removed)."""
    if not names:
        return []

    def funcs(text: str) -> dict[str, str]:
        try:
            tree = ast.parse(text)
        except SyntaxError:
            return {}
        return {n.name: _norm(ast.get_source_segment(text, n) or "") for n in ast.walk(tree)
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names}
    a, b = funcs(old), funcs(new)
    return sorted(n for n in a if a[n] != b.get(n))


def _source_with_decorators(text: str, fn: ast.AST) -> str:
    start = min([d.lineno for d in fn.decorator_list] + [fn.lineno])
    return "\n".join(text.splitlines()[start - 1:fn.end_lineno])


def request_retests(request: str) -> set[str]:
    """The request's own tests (test_request.py) the request itself asks to be changed: the test names a sentence
    asking that names, or {"*"} (all of them) when such a sentence names none; set() when the request doesn't ask.
    They're corrected once, in the guarded and reviewed step before the fix rounds, and the judge is told. The fix
    rounds don't get to change them freely. Without this, a miswritten request test could never pass (task 69)."""
    out: set[str] = set()
    for sentence in _retest_orders(request):
        out |= set(re.findall(r"\b(test_\w+)\b", sentence)) - {"test_request"} or {"*"}
    for _, names in _test_parts(request):
        out |= names
    return out


def _test_fix_missed(test: str, said: str, before: str, after: str) -> bool:
    """A Sandbox fix of a failing test that was tried (edits were sent) but left its failing tests as they were.
    "No edits sent" means the model judged the test right, so the code is fixed as usual; so is a test whose code
    couldn't be found (before is '')."""
    if not before or not said or "no edits sent" in said:
        return False
    return _norm(before) == _norm(after)


def kept_by_request(plan: dict, change: str) -> list[str]:
    """The files the request's own words keep as they are: those it says to leave, every one it doesn't list when it
    limits itself to some, and those outside its lettered fixes (scope_to_fixes reads them from the request)."""
    files = plan.get("files") or []
    same = {f["path"] for f in files if f.get("change") == "same"}
    if plan.get("fixes"):
        return sorted(same)
    return sorted(same & request_lock(change, files, {f["path"] for f in files})[1])


_REFUSAL = re.compile(r"^\W*(?:I[â€™']?m sorry|I am sorry|Sorry[,!]?\s+(?:but|I)\b|I can[â€™']?t|I cannot|I'm unable|I am unable|"
                      r"Unfortunately,? I|As an AI)", re.I)


def _refusal(body: str) -> bool:
    """The model saying it can't write the file, instead of the file (short, starts like an apology)."""
    return len(body) < 1500 and bool(_REFUSAL.match(body.strip()))


def _strip_outer_fence(text: str, markdown: bool) -> str:
    t = text.strip()
    if not markdown and t.count("```") == 1:       # cut off, so never closed: the fence line and any words before it
        t = re.sub(r"\A(?:[^\n`]*\n){0,3}```[\w#+.-]+[ \t]*\n", "", t)
    m = re.match(r"^```[^\n]*\n([\s\S]*)\n```\s*$", t)          # the whole answer is one block
    if m:
        return m.group(1) + "\n"
    if not markdown:
        first = re.search(r"```[^\n]*\n", t)                       # prose around the block: take the block
        if first:
            last = t.rfind("\n```")
            if last > first.end():
                return t[first.end():last] + "\n"
    return t + "\n" if markdown else stray_fence("code", t + "\n")


def _imported_by(folder: Path, test: str, rels: list[str]) -> list[str]:
    """The build's own Python files a test imports, the most used first (read with ast; nothing is run)."""
    try:
        src = (folder / test).read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(src)
    except (OSError, SyntaxError, ValueError):
        return []
    mods = {PurePosixPath(r.replace("\\", "/")).with_suffix("").as_posix().replace("/", "."): r
            for r in rels if r.lower().endswith(".py") and r != test}
    found = []
    for node in ast.walk(tree):
        names = ([a.name for a in node.names] if isinstance(node, ast.Import)
                 else [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
        for n in names:
            for mod, rel in mods.items():
                if (n == mod or n.endswith("." + mod) or mod.endswith("." + n)) and rel not in found:
                    found.append(rel)
    return sorted(found, key=lambda r: -src.count(PurePosixPath(r.replace("\\", "/")).stem))


def _called_files(folder: Path, test: str, failing: list[str], rels: list[str]) -> list[str]:
    """The build's own files whose functions the failing tests call, in the order they're first called (read with
    ast; nothing is run). `from academy_mine import clear` + `clear(p)` in a failing test -> academy_mine.py
    (task 58)."""
    try:
        tree = ast.parse((folder / test).read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError, ValueError):
        return []
    mods = {PurePosixPath(r.replace("\\", "/")).with_suffix("").as_posix().replace("/", "."): r
            for r in rels if r.lower().endswith(".py") and r != test and not _is_test(r)}

    def rel_of(module: str) -> str:
        return next((r for m, r in mods.items() if module == m or module.endswith("." + m)), "")

    names: dict[str, str] = {}                     # a name in the test -> the build file it comes from
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and rel_of(node.module):
            for a in node.names:
                names[a.asname or a.name] = rel_of(node.module)
        elif isinstance(node, ast.Import):
            for a in node.names:
                if rel_of(a.name):
                    names[a.asname or a.name.split(".")[0]] = rel_of(a.name)
    found: list[str] = []
    for fn in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
               and n.name in failing]:
        calls = sorted((c for c in ast.walk(fn) if isinstance(c, ast.Call)), key=lambda c: (c.lineno, c.col_offset))
        for c in calls:
            f = c.func
            base = f.id if isinstance(f, ast.Name) else \
                f.value.id if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) else ""
            rel = names.get(base, "")
            if rel and rel not in found:
                found.append(rel)
    return found


def _none_ran(out: str) -> bool:
    return bool(re.search(r"\bRan 0 tests?\b|NO TESTS RAN", out))


# A failed JavaScript test or generator gets a fix round of its own (task 115). None of the Python machinery
# (tracebacks, test functions judged, locked tests) applies:
# the test is the customer's and never changes, so the fix goes to the build's own code files the test imports.
_JS_IMPORT = re.compile(r"""(?:\bfrom\s*|\bimport\s*\(?\s*|\brequire\s*\(\s*)["'](\.{1,2}/[^"']+)["']""")


_JS_EXT = (".js", ".mjs", ".cjs")


def js_fix_files(folder: Path, test: str, code: list[str], shut: set[str], generators: set[str]) -> list[str]:
    """The build's own files a failed JavaScript test's fix goes to: the generator itself when it was the one that failed;
    else the code files the test imports (never a file in `shut`: given, generated, kept the same, or another test), else
    every code file that isn't a test."""
    if test in generators:
        return [] if test in shut else [test]
    try:
        text = (Path(folder) / test).read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    base = PurePosixPath(test).parent.as_posix()
    own = [r for r in code if r.lower().endswith(_JS_EXT) and r not in shut and not smithy_sandbox.is_js_test(r)]
    named = []
    for m in _JS_IMPORT.finditer(text):
        rel = os.path.normpath(os.path.join(base, m.group(1))).replace("\\", "/")
        if rel in own and rel not in named:
            named.append(rel)
    return named or own


def _failing_js_code(test_path: Path, out: str, limit: int = 24000) -> str:
    """The code behind a JavaScript test's FAIL lines (task 126: a fix saw each check's name, never what it measures).
    The whole file when it fits; else its first lines and the lines up to each failed check's name."""
    try:
        src = test_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    if len(src) <= limit:
        return src
    lines = src.splitlines()
    names = [re.sub(r"\s+got:.*", "", x[4:]).strip() for x in re.findall(r"(?m)^FAIL\b.*", out or "")]
    keep = set(range(min(25, len(lines))))
    for i, line in enumerate(lines):
        for found in re.findall(r"`([^`]*)`|'([^'\n]*)'|\"([^\"\n]*)\"", line):
            parts = re.split(r"\$\{[^}]*\}", "".join(found))
            if sum(map(len, parts)) >= 8 and any(re.fullmatch(".*?".join(map(re.escape, parts)), n) for n in names):
                keep.update(range(max(0, i - 30), min(len(lines), i + 4)))
    text, last = [], -1
    for i in sorted(keep):
        text += (["// ..."] if i > last + 1 else []) + [lines[i]]
        last = i
    return "\n".join(text)[:limit]


def js_fix_ask(test: str, out: str, full: str, rel: str, generators: set[str], wanted: str = "", code: str = "") -> str:
    """What a fix of `rel` is told when JavaScript test `test` failed."""
    fails = [x.strip() for x in (full or out or "").splitlines() if x.startswith("FAIL")][:20]
    return (f"{test} failed when it was run (in a throwaway Sandbox)"
            + ("." if test in generators else "; it is the customer's own test and is never changed.")
            + f" Its last lines:\n{out}\n\n"
            + ("The failing checks:\n" + "\n".join(fails) + "\n\n" if fails else "")
            + (f"The code of {test} that these checks come from, to show what is asked (never to be copied into "
               f"{rel}):\n```js\n{code}\n```\n\n" if code else "")
            + f"Fix the cause in {rel}, so it does what the change asks for. Don't weaken, remove or special-case the test, "
              "and take no number, name or colour from anywhere but the given tables and files." + wanted)


# a fix that sent no edits (task 127: the model answered the failing-checks ask with nothing, the run ended after 1 of its
# 3 rounds with 11 checks failing)
NO_EDITS = "you sent no edits"
_EMPTY_NOTE = re.compile(r"`[^`\n]+`: no edits sent\b")
_UNKNOWN_KEY = re.compile(r"(?i)\bunknown\s+(?:\w+\s+)?(?:key|name|id|code)s?:?\s+['\"`]?([\w][\w.\-]{3,})")


def empty_fix(note: str) -> bool:
    """A fix's note that says the model sent no edits at all for a file it was asked to repair."""
    return bool(_EMPTY_NOTE.search(note or ""))


def empty_round_words(entries: list[str]) -> str:
    """What the next fix is told when a round's fixes sent no edits, so nothing changed while checks still fail."""
    return ("\n\nThe last round you sent no edits, so no file changed, but the checks above still fail: the cause is in "
            "the code, not in the test. Send the edits that fix it (" + "; ".join(e.split(": ")[0] for e in entries) + ").")


def unknown_key_hints(full: str, files: dict[str, str], skip: set[str] = frozenset()) -> str:
    """A name the code called unknown (\"Unknown chart key design-works-crafts-to-dmc\") that a given file holds, quoted: said
    outright, so the code looks it up there as written instead of building it by a rule (task 127)."""
    said, seen = [], set()
    for m in _UNKNOWN_KEY.finditer(full or ""):
        key = m.group(1).rstrip(".,;:")
        if key in seen:
            continue
        seen.add(key)
        for rel, text in files.items():
            if rel in skip:
                continue
            hit = re.search(r"(?m)^.*['\"`]" + re.escape(key) + r"['\"`].*$", text or "")
            if hit:
                n = (text or "")[:hit.start()].count("\n") + 1
                said.append(f"The code said \"{key}\" is unknown, but {rel} line {n} has it ({hit.group(0).strip()[:80]}): "
                            "the code has to accept that name as it is written there, not make names up by a rule.")
                break
    return ("\n\n" + "\n".join(said[:4])) if said else ""


# a test file that never got to its checks: the code it imports couldn't load (task 126: one "loads" FAIL line counted
# as better than 21 failing checks, and the version that couldn't load was put back)
_PASS_LINE = re.compile("(?m)^[ \\t]*(?:ok\\b|PASS\\b|\u2714|\u2713)")
_JS_NO_LOAD = re.compile(r"(?m)does not provide an export named|ERR_MODULE_NOT_FOUND|Cannot find (?:module|package)\b"
                         r"|^SyntaxError\b|^FAIL\b[^\n]*\bloads\b")
_JS_CRASH = re.compile(r"(?m)^(?:Reference|Type|Range)Error\b")        # only when the run printed no check at all
_PY_NO_LOAD = re.compile(r"(?m)^(?:ImportError|ModuleNotFoundError|SyntaxError|IndentationError)\b|unittest\.loader\._FailedTest")
_PY_RAN = re.compile(r"\bRan [1-9]\d* tests?\b")


def unloaded_count(sandbox: dict) -> int:
    """How many failed test files couldn't load: no check passed, and the output says why the code never loaded. A round
    with one of these ranks behind every round without, however few checks it says failed."""
    n = 0
    for t, st in sandbox.get("tests", {}).items():
        if st == "passed":
            continue
        full = sandbox.get("full", {}).get(t, sandbox.get("output", {}).get(t, "")) or ""
        if _PASS_LINE.search(full):
            continue
        if t.lower().endswith(_JS_EXT):
            n += bool(_JS_NO_LOAD.search(full) or (not re.search(r"(?m)^FAIL\b", full) and _JS_CRASH.search(full)))
        elif t.lower().endswith(".py"):
            n += bool(_PY_NO_LOAD.search(full) and not _PY_RAN.search(full))
    return n


def check_count(sandbox: dict, failing: set[str]) -> int:
    """The failing checks of a Sandbox run: the failing test names, with a JavaScript test file's one name replaced by
    the number of its FAIL lines. The one count the best round, its report and the stall rule use."""
    js = {t for t, st in sandbox.get("tests", {}).items() if st != "passed" and t.lower().endswith(_JS_EXT)}
    return len(failing - js) + js_fail_count(sandbox)


def pass_count(sandbox: dict) -> int:
    """How many checks passed in a Sandbox run: the different `ok` / `PASS` lines of each JavaScript test file, by name.
    0 where a test names no passes, and then only the failures rank (task 125: 13 passing and 10 failing was ranked
    above 98 passing and 20 failing, so the better version was called "went backwards")."""
    n = 0
    for t in sandbox.get("tests", {}):
        if t.lower().endswith(_JS_EXT):
            full = sandbox.get("full", {}).get(t, sandbox.get("output", {}).get(t, "")) or ""
            n += len({x.strip() for x in full.splitlines() if _PASS_LINE.match(x)})
    return n


def js_fail_count(sandbox: dict) -> int:
    """How many JavaScript checks failed in a Sandbox run: each FAIL line of a failed .js/.mjs/.cjs test, at least one for
    a failed file (the Python names of `failing_names` say only the file for these)."""
    n = 0
    for t, st in sandbox.get("tests", {}).items():
        if st != "passed" and t.lower().endswith(_JS_EXT):
            full = sandbox.get("full", {}).get(t, sandbox.get("output", {}).get(t, ""))
            n += max(1, len(re.findall(r"(?m)^FAIL\b", full or "")))
    return n


def fix_files(folder: Path, test: str, out: str, code: list[str], same: set[str]) -> list[str]:
    """The files a failed test run's fix goes to, the test file first if it's one of them: the files the traceback
    names, then the ones whose functions the failing tests call, else the files the test imports. No test ran at
    all: the test file only (task 57). `smithy.py replay` uses this too."""
    if _none_ran(out):
        return [test]
    traced = _failing_files(out, test, code, same)
    called = [r for r in _called_files(folder, test, re.findall(r"(?m)^(?:FAIL|ERROR): (\w+)", out), code)
              if r not in same and r not in traced]
    named = ([r for r in traced if r != test] + called + [r for r in traced if r == test]) or \
        [r for r in _imported_by(folder, test, code) if r not in same] or [test]
    return ([test] if test in named else []) + [r for r in named if r != test]


def fix_files_judged(folder: Path, test: str, named: list[str], code: list[str], same: set[str],
                     wrong_here: bool, code_wrong: list[str] | tuple = (), others: bool = False) -> list[str]:
    """`fix_files` after the judging: a test judged wrong puts the test file first; the tests written from the
    request otherwise send the fix to code files only (never a test file).
    `code_wrong`: the failing tests judged "the code is wrong" (or "both"): their fix goes first to the code files
    they call, even one the plan keeps the same, and never to their test file alone; the test file stays on the list
    only when it's being corrected too (`wrong_here`) or another failing test in it isn't judged so (`others`)
    (task 60)."""
    calls = []
    if code_wrong:
        calls = [r for r in _called_files(folder, test, list(code_wrong), code) if not smithy_langs.is_test(r)] or \
            [r for r in _imported_by(folder, test, code) if not smithy_langs.is_test(r)][:4]
    if wrong_here:
        return [test] + calls + [r for r in named if r != test and r not in calls]
    if code_wrong:
        rest = [r for r in named if r not in calls
                and (not smithy_langs.is_test(r) or (others and r == test and test != REQUEST_TESTS))]
        return calls + rest if calls or rest else named
    if test == REQUEST_TESTS:
        return [r for r in named if not smithy_langs.is_test(r)] or \
            [r for r in _imported_by(folder, test, code) if r not in same and not smithy_langs.is_test(r)][:4]
    return named


def outside_fixes(named: list[str], same: set[str], plan: dict, kept: set[str] = frozenset()) -> tuple[list[str], list[str]]:
    """(the files a judged fix may change, the code files it may not): when a follow-up is narrowed to its lettered
    fixes (plan["fixes"], scope_to_fixes), a code file those fixes keep the same isn't changed for an older failing
    test; that needs its own follow-up (task 72). `kept`: the files the request's own words keep as they are (its own new
    tests aside) aren't changed by any fix (task 83)."""
    out = [r for r in named if plan.get("fixes") and r in same and not smithy_langs.is_test(r)
           or r in kept and PurePosixPath(r).name != REQUEST_TESTS]
    return [r for r in named if r not in out], out


_SPLIT_CHECKLIST = 12_000      # tokens: a bigger checklist is asked one item at a time, so its files stay whole


_DATA_EXT = (".json", ".txt", ".csv", ".toml", ".ini", ".cfg", ".yaml", ".yml")


def _json_strings(v) -> set[str]:
    if isinstance(v, str):
        return {v}
    return {s for x in (v.values() if isinstance(v, dict) else v if isinstance(v, list) else ()) for s in _json_strings(x)}


def _short_quote(written: dict[str, str], where: str, quote: str) -> str:
    """Where a quote of under 12 characters really is: only in the one file it names, as a whole line or, in a .json file,
    as a whole text value (task 81).
    A whole line of code counts when it sets or calls something, or has two or more words or values (`size: 8.5,` was
    refused twice in task 126); never a comment, a line that only opens a block, a lone word like `pass`, or part of one."""
    files = [r for r in written if not r.lower().endswith(".md")]
    at = [r for r in files if where and r == where] or \
        [r for r in files if where and PurePosixPath(r).name == PurePosixPath(where).name]
    q = _norm(quote).rstrip(",").rstrip()
    if len(at) != 1 or not re.search(r"\w", q) or q.startswith(("#", "//", ";", "<!--", "/*", "*")):
        return ""
    rel, low = at[0], at[0].lower()
    if low.endswith(".json"):
        try:
            value = json.loads(q)
            if isinstance(value, str) and len(value.strip()) >= 2:
                return rel if value in _json_strings(json.loads(written[rel])) else ""
        except ValueError:
            pass
    if low.endswith(_DATA_EXT):
        if len(re.findall(r"[^\W_]", q)) < 2:
            return ""
    elif not (re.search(r"[^\W\d_]", q) and (re.search(r"[=(]", q) or len(re.findall(r"[^\W_]+", q)) > 1)) \
            or q.endswith(("(", "=", "{", "[")):
        return ""
    return rel if any(_norm(line).rstrip(",").rstrip() == q for line in written[rel].splitlines()) else ""


def _statement_lines(body: str, quote: str) -> list[int]:
    """Where a whole statement quoted on fewer lines than it has really is (0-based first lines): one call, assignment,
    assert or return, the same in every part (task 82). Never a piece of one, or two joined."""
    try:
        want = ast.parse(textwrap.dedent((quote or "").strip().strip("`")).strip()).body
        tree = ast.parse(body)
    except (SyntaxError, ValueError):
        return []
    if len(want) != 1 or not (isinstance(want[0], (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Assert, ast.Return, ast.Raise))
                              or isinstance(want[0], ast.Expr) and isinstance(want[0].value, ast.Call)):
        return []
    d = ast.dump(want[0])
    return [n.lineno - 1 for n in ast.walk(tree) if type(n) is type(want[0]) and ast.dump(n) == d]


_WORDS_OF = re.compile(r"[a-z]{5,}")


def about_check(key: str, check: str, item: str, body: str, quote: str) -> bool:
    """The test that holds the quoted line is about this check: it holds one of the check's own values ("parse"), names a
    function the check or its change names, says its letter, or shares two of its longer words (its setUp and the
    helpers it calls count). A check in plain words only ("yes is never confused") names nothing sure to be in its test,
    and is taken as shown."""
    marks = {a or b or c for a, b, c in re.findall(r'"([^"\n]{2,80})"|`([^`\n]{2,80})`|\u201c([^\u201d\n]{2,80})\u201d', check)}
    own = set(re.findall(r"\b([A-Za-z_]\w+)\(", check)) | set(re.findall(r"\b(\w+_\w+)\b", check))
    code = own | set(re.findall(r"\b([A-Za-z_]\w+)\(", item))
    words = set(_WORDS_OF.findall(check.lower()))
    if not marks and not own:
        return True
    try:
        tree = ast.parse(body)
    except SyntaxError:
        return True                                         # a build problem of its own
    lines = body.splitlines()
    q = _norm(quote)
    first = _norm(quote.strip().splitlines()[0]) if quote.strip() else q
    at = [i for i, l in enumerate(lines) if first[:60] in _norm(l) or len(_norm(l)) >= 12 and _norm(l) in first] + _statement_lines(body, quote)
    tops = [(ast.get_source_segment(body, n) or "") for n in tree.body if isinstance(n, (ast.Assign, ast.AnnAssign))]
    defs = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    helpers = {n.name: "\n".join(lines[n.lineno - 1:n.end_lineno or n.lineno]) for n in defs if not n.name.startswith("test")}
    for fn in defs:
        if not fn.name.startswith("test"):
            continue
        if not any(fn.lineno <= i + 1 <= (fn.end_lineno or fn.lineno) for i in at):
            continue
        a = fn.lineno - 1 - len(fn.decorator_list)
        while a > 0 and lines[a - 1].strip().startswith("#"):
            a -= 1
        hay = "\n".join(lines[a:fn.end_lineno or fn.lineno])
        # with its setUp, the helpers it calls, and the file's own lists of cases it uses
        used = {"setUp", "setUpClass"}
        for _ in range(3):
            used |= {n for n in helpers if re.search(rf"(?<!\w){re.escape(n)}\(", hay)}
            hay = "\n".join([hay] + [helpers[n] for n in sorted(used) if n in helpers and helpers[n] not in hay])
        hay = "\n".join([hay] + [s for s in tops if re.search(rf"(?<!\w){re.escape(re.split(r'[^A-Za-z0-9_]', s)[0] or '#')}(?!\w)", hay)]).lower()
        if any(m.lower() in hay or m.lower().replace("\\n", "\n") in hay for m in marks) or any(
                re.search(rf"(?<!\w){re.escape(c.lower())}(?!\w)", hay) for c in code) \
                or re.search(rf"(?<![a-z0-9]){re.escape(key)}(?![a-z0-9])", hay) \
                or re.search(rf"_{re.escape(key)}_", hay) \
                or len(words & set(_WORDS_OF.findall(hay))) >= 2:
            return True
    return False


def checks_failed(done: dict, written: dict[str, str], failing: set[str], job_id: int,
                  wrong: set[str] = frozenset()) -> dict[int, dict[str, str]]:
    """{change: {check: the test that failed}} for changes the checklist called done whose checks the Sandbox run didn't hold
    up (task 83). A check's test is the one its quoted line
    is in (none of them, when a line is in several and one passes), and the one written for it in this task
    (test_t83_2e_...). `failing`: without the tests set aside. `wrong`: tests judged wrong, which say nothing of the code."""
    bad = set(failing) - set(wrong)
    out: dict[int, dict[str, str]] = {}
    for n, entry in (done or {}).items():
        for key, proof in ((entry or {}).get("proofs") or {}).items():
            if not str(n).isdigit() or not key[-1:].isalpha() or not isinstance(proof, list) or len(proof) != 2:
                continue
            own = sorted(t for t in bad if t.startswith(f"test_t{job_id}_{key}_") or t == f"test_t{job_id}_{key}")
            holds: list[str] = []
            for rel in sorted(written):
                if _is_test(rel) and (not holds or rel == proof[0]):
                    got = _tests_with(written[rel], proof[1])
                    holds = got if got else holds
            if own or holds and all(t in bad for t in holds):
                out.setdefault(int(n), {})[key[len(str(n)):]] = (own or holds)[0]
    return out


def more_failed(note: str, n: int, total: int, failing: set[str], job_id: int) -> str:
    """The note of a change already not done, with the checks whose own tests failed in the Sandbox counted as not shown too
    (never counted as met). As it was when there's nothing to add."""
    m = re.search(r"\b(\d+) of (\d+) checks? not shown", note or "")
    if not m:
        return note
    part = re.split(r"; \d+ of \d+ rules in the request", note[m.end():])[0]
    already = set(re.findall(r"(?:: |; )\(([a-z])\) ", part))
    own: dict[str, str] = {}
    for t in sorted(failing):
        x = re.match(rf"test_t{job_id}_{n}([a-z])(?:_|$)", t)
        if x and x.group(1) not in already:
            own.setdefault(x.group(1), t)
    if not own or len(already) != int(m.group(1)):      # which ones it counted isn't certain: left as it is
        return note
    now = min(total, int(m.group(1)) + len(own))
    return (note[:m.start()] + f"{now} of {m.group(2)} checks not shown" + note[m.end():] + "; its test failed in the Sandbox: "
            + "; ".join(f"({k}) {t}" for k, t in sorted(own.items())))


def _tests_with(body: str, quote: str) -> list[str]:
    """The tests of this file that hold the quoted line (looked up as quote_shown does)."""
    try:
        tree = ast.parse(body)
    except (SyntaxError, ValueError):
        return []
    lines = body.splitlines()
    first = _norm(quote.strip().splitlines()[0]) if quote.strip() else ""
    if len(first) < 12:
        return []
    at = [i for i, l in enumerate(lines) if first[:60] in _norm(l) and not l.lstrip().startswith("#")] or _statement_lines(body, quote)
    return [n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test")
            and any(n.lineno <= i + 1 <= (n.end_lineno or n.lineno) for i in at)]


def became_shown(item: str, where: str, quote: str, written: dict[str, str], base: dict[str, str] | None) -> str:
    """A DONE quoted as the line was BEFORE the change, where the item gives the exact change ("`\\.` becomes `\\\\.`"):
    the file it names in `written` (or '') when the earlier version had the quote, and the file now has it with each
    "becomes" made, and no longer the old form (fix 11e, task 102)."""
    pairs = [(a, b) for a, b in re.findall(r"`([^`\n]+)`\s+becomes\s+`([^`\n]+)`", item or "") if a != b]
    hit = [(a, b) for a, b in pairs if a in (quote or "")]
    if not hit or not base:
        return ""
    after = quote
    for a, b in hit:
        after = after.replace(a, b)
    at = quote_shown(written, where, after)
    if not at or not quote_shown(base, at, quote):
        return ""
    now = written.get(at, "")
    return "" if any(_norm(quote) == _norm(x) for x in now.splitlines()) else at


def quote_shown(written: dict[str, str], where: str, quote: str, test: bool = False) -> str:
    """Where a checker's quote really is: the file it's in, or '' (the user's rule: "cite it or it's missing").
    The quote must be at least 12 characters (or a whole line or value: _short_quote), found exactly (spaces aside) in a
    build file that isn't Markdown, not only in comments; for a lettered check, inside a test_ function of a test file.
    The named file first, then any (a model names the wrong file more often than it invents a line)."""
    q = _norm(quote)
    if len(q) < 12:
        return "" if test else _short_quote(written, where, quote)
    files = [r for r in written if not r.lower().endswith(".md")]
    named = [r for r in files if where and (r == where or PurePosixPath(r).name == PurePosixPath(where).name)]
    for rel in named + [r for r in files if r not in named]:
        if test and not smithy_langs.is_test(rel):
            continue
        body = written[rel]
        lines = body.splitlines()
        first = _norm(quote.strip().splitlines()[0]) if quote.strip() else q
        if q in _norm(body):
            # (a line of 12 or more: a bare ")" is in any call, and made a quote from a comment read as code)
            at = [i for i, l in enumerate(lines) if first[:60] in _norm(l) or len(_norm(l)) >= 12 and _norm(l) in first] \
                or _statement_lines(body, quote)
        elif not (rel.lower().endswith(".py") and (at := _statement_lines(body, quote))):
            continue
        if at and all(lines[i].lstrip().startswith("#") for i in at):
            continue                                   # only in a comment
        if test:
            try:
                tree = ast.parse(body)
                spans = [(n.lineno, n.end_lineno or n.lineno) for n in ast.walk(tree)
                         if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test")]
                inside_test = any(a <= i + 1 <= b for i in at for a, b in spans)
            except SyntaxError:
                # a test file that doesn't parse is a build problem of its own; its tests are still found by
                # indentation (task 56)
                inside_test = any(_in_test_by_indent(lines, i) for i in at)
            if not inside_test:
                continue
        return rel
    return ""


def shown_changed(item: str, where: str, quote: str, written: dict[str, str], base: dict[str, str] | None) -> str:
    """The file in which a short quote (`def record(`) names a function or class that is really different from the version this
    one is built on ('' when it isn't): the code shows the change, so nobody is asked for a longer line and no fix is sent for
    want of one (task 83). The item
    has to name it as code, and one emptied to a fixed answer isn't a change made."""
    m = re.fullmatch(r"(?:async\s+)?(?:def|class)\s+(\w+)\b.*", _norm((quote or "").strip().strip("`")))
    if not m or not base or not smithy_course.named_to_change(m.group(1), item):
        return ""
    name = m.group(1)

    def found(text):
        try:
            return [n for n in ast.walk(ast.parse(text)) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                    and n.name == name]
        except (SyntaxError, ValueError):
            return []
    for rel in sorted(written, key=lambda r: r != where):
        if not rel.endswith(".py") or _is_test(rel) or rel not in base:
            continue
        now, was = found(written[rel]), found(base[rel])
        if len(now) == 1 and len(was) == 1 and not smithy_course._hollow(now[0]) \
                and _without_doc(now[0]) != _without_doc(was[0]):
            return rel
    return ""


def _without_doc(fn: ast.AST) -> str:
    body = fn.body[1:] if fn.body and isinstance(fn.body[0], ast.Expr) and isinstance(getattr(fn.body[0], "value", None), ast.Constant) \
        else fn.body
    return ast.dump(ast.Module([*body, *([ast.Expr(fn.args)] if hasattr(fn, "args") else [])], []))


def not_made(item: str, rel: str, quote: str, written: dict[str, str], base: dict[str, str] | None, plan: dict) -> str:
    """Why a change said done isn't: the files it names that the plan changes (their tests aside) are exactly as in the
    version this one is built on, and the line quoted for it was already there ('' otherwise; task 81). An item that
    names only tests is judged
    by those; a file the plan keeps the same is never asked to change (an item may ask for it to stay)."""
    if not base:
        return ""
    changing = {f["path"] for f in plan.get("files", []) if f.get("change") not in ("same", None)} & set(written)
    named = _names(item, [{"path": r} for r in written if not r.lower().endswith(".md")], stems=True) & changing
    code = {r for r in named if not smithy_langs.is_test(r)}
    pool = code or named or ({rel} & changing)
    if not pool or any(base.get(r) != written[r] for r in pool):
        return ""
    if rel and not (code and smithy_langs.is_test(rel)) and not quote_shown(base, rel, quote):
        return ""                                      # a new line, made in a file the item doesn't name
    files = sorted(pool)[:3]
    return (f"{', '.join(files)} {'is' if len(files) == 1 else 'are'} exactly as in the version this one is built on, so "
            "this change isn't made there")


def _in_test_by_indent(lines: list[str], i: int) -> bool:
    """Line i sits inside a `def test...` (by indentation): for a test file that doesn't parse."""
    ind = len(lines[i]) - len(lines[i].lstrip())
    for j in range(i - 1, -1, -1):
        s = lines[j].strip()
        if not s:
            continue
        lead = len(lines[j]) - len(lines[j].lstrip())
        if lead < ind:
            if re.match(r"(?:async\s+)?def\s+test", s):
                return True
            if s.startswith(("def ", "async def ", "class ")) or lead == 0:
                return False
            ind = lead                                     # an if/with/for inside the function: keep going up
    return False


# the checklist's and the judge's answers as answer shapes (worker_shared.answer_shape): where the model is held to
# them, every answer has one entry per check and a verdict from the three, so there are no "no ticks in the reply;
# asking again" rounds. Where it isn't, the text lines are read as before
CHECKLIST_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["checks"],
                    "properties": {"checks": {"type": "array", "items": {
                        "type": "object", "additionalProperties": False,
                        "required": ["key", "state", "file", "quote", "note"],
                        "properties": {"key": {"type": "string"}, "state": {"type": "string", "enum": ["DONE", "MISSING"]},
                                       "file": {"type": "string"}, "quote": {"type": "string"},
                                       "note": {"type": "string"}}}}}}


JUDGE_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["verdict", "because"],
                "properties": {"verdict": {"type": "string", "enum": ["TEST", "CODE", "BOTH"]},
                               "because": {"type": "string"}}}


CHECKLIST_JSON_HINT = ('If your answer has to be JSON, send {"checks": [{"key": "2f", "state": "DONE" or "MISSING", '
                       '"file": ..., "quote": the exact line (empty when MISSING), "note": ...}]} with one entry for '
                       'each line asked for.')


JUDGE_JSON_HINT = 'If your answer has to be JSON, send {"verdict": "TEST" or "CODE" or "BOTH", "because": ...}.'


# an item that names no file: its changed files read whole only up to about this many tokens for the whole step,
# the rest as outlines, so the step fits a provider's tokens a minute (task 67)
_CHECK_WHOLE = 20_000


def whole_within(paths: list[str], written: dict[str, str], text: str, tokens: float) -> set[str]:
    """Which of `paths` to read whole within about `tokens`: those sharing the most of `text`'s words first, a word
    counting more the fewer of the files hold it (one only in the confusion detector says more than one in all);
    at least one, so the item is never checked against outlines only."""
    words = {w.lower() for w in _WORD.findall(text) if len(w) > 3}
    has = {rel: words & {w.lower() for w in _WORD.findall(written.get(rel, ""))} for rel in paths}
    held = collections.Counter(w for ws in has.values() for w in ws)

    def shared(rel: str) -> float:
        return sum(1 / held[w] for w in has[rel])

    out: set[str] = set()
    for rel in sorted(paths, key=lambda r: (-shared(r), len(written.get(r, "")))):
        size = len(written.get(rel, "")) / 3.5
        if out and size > tokens:
            continue
        out.add(rel)
        tokens -= size
    return out


_ASK_ROOM = 8_000      # tokens of a split checklist ask that aren't whole files: the request, outlines, the question


def step_ceiling(ctx, max_tokens: int) -> int:
    """The most a step may be for the first provider in the switch order with a per-minute limit (its limit less the
    reply's room), from the task's own provider chain (the same figure switching uses); 0 when there's none."""
    first = getattr(getattr(ctx, "backend", None), "_first_ceiling", None)
    try:
        return int(first(max_tokens)) if callable(first) else 0
    except Exception:                                  # noqa: BLE001  no figure: nothing is split
        return 0


def checklist_pieces(part: dict[int, str], subs: dict, rules: dict, tests: list[str], ceiling: int,
                     messages_of) -> list[tuple[str | None, set[str] | None]]:
    """How to ask about these items: [(None, None)] = one ask, as always. When that ask, made as small as a step can
    be, is still over `ceiling` and the items have lettered checks or rules and there are test files: the change
    itself first (its code files only), then the checks one test file at a time (task 78). `messages_of(want,
    test_files)` gives the
    ask's messages."""
    if not ceiling or not tests or not any(subs.get(n) or rules.get(n) for n in part):
        return [(None, None)]
    if worker_cloud.prompt_tokens(shrink_for_local(messages_of(None, None), ceiling)) <= ceiling:
        return [(None, None)]
    return [("change", set())] + [("checks", {t}) for t in tests]


def _checklist(ctx, p: dict, desc: str, plan: dict, written: dict[str, str], items: dict[int, str],
               cap: int, log_path: Path | None = None, keep_path: Path | None = None,
               base: dict[str, str] | None = None) -> dict[int, tuple[str, str]]:
    """{item number: ("DONE" | "MISSING" | "NOT SAID", note)} for the numbered changes, from the files as they are.
    Cite it or it's missing: each item and each of its lettered checks is its own line, and a DONE must
    quote the line that does it; the quote is looked for in the files (quote_shown), and a DONE whose quote isn't
    there counts as MISSING. An item is DONE only when it and all its checks are. A big checklist is asked one
    item at a time, naming that item's files and the test files, so the step's shrink keeps them whole (task 56).
    `keep_path`: an item that was DONE keeps its quotes there; next time, if the item reads the same and every quote
    is still in the files (looked up, no model), it isn't asked again (each ask costs tokens; task 56). `base`: the
    files of the version this one is built on (not_made)."""
    code = stable_start([r for r in written if not r.lower().endswith(".md")], plan)
    request_keeps = set(kept_by_request(plan or {}, str(p.get("change") or ""))) if p.get("parent_id") else set()
    files = "\n\n".join(f"--- {path} ---\n{written[path][:cap]}" + ("\n(... cut here)" if len(written[path]) > cap
                                                                    else "") for path in code)
    tests = [r for r in code if smithy_langs.is_test(r)]
    subs = {n: sub_points(t) for n, t in items.items()}
    # the item's rules that no lettered check covers ("only if the README names one"), each its own line, lettered
    # from z down, and shown like a lettered check: by a line inside a test, not by the code line itself (task 56)
    rules = {n: dict(zip([c for c in "zyxwvutsrq" if c not in subs[n]], smithy_diagnose.rules_of(t)))
             for n, t in items.items()}
    # a check about the test run ("both appear in the runner's list") is answered from the Sandbox, in the result; no test
    # can show it, so none is asked for (task 81)
    subs = {n: {k: v for k, v in s.items() if not is_run_check(f"{n}{k}: {v}")} for n, s in subs.items()}
    rules = {n: {k: v for k, v in s.items() if not is_run_check(f"{n}{k}: {v}")} for n, s in rules.items()}

    def keys(n: int) -> list[str]:
        return [str(n)] + [f"{n}{x}" for x in subs[n]] + [f"{n}{x}" for x in rules[n]]

    def in_test(key: str) -> bool:                      # lettered checks and rules are shown in a test
        return key[-1:].isalpha()

    def messages_for(part: dict[int, str], want: str | None = None,
                     test_files: set[str] | None = None) -> tuple[list[dict], list[str]]:
        """The ask for these items. `want`: None = the change and its lettered checks together (as always);
        "change" = only the change itself, against its code files; "checks" = only the lettered checks and rules,
        against `test_files` (task 78)."""
        lines = []
        for n in part:
            if want != "checks":
                lines.append(f"{n}: DONE - file: `the exact line from that file that does it`   (or {n}: MISSING - "
                             "the file and what's missing)" + (f"   (one line for item {n} as a whole, starting \"{n}:\"; "
                                                               "its lettered points are asked separately)"
                                                               if want == "change" else ""))
            if want != "change":
                lines += [f"{n}{k}: DONE - test file: `the exact line, inside a test_ function, that checks ({k})`"
                          for k in subs[n]]
                lines += [f"{n}{k}: DONE - test file: `the exact line, inside a test_ function, that checks this "
                          f"rule: {r}`   (or {n}{k}: MISSING - no test checks it)" for k, r in rules[n].items()]
        named = {r for n in part for r in _names(part[n], [{"path": x} for x in code], stems=True)} \
            if want != "checks" else set()
        test_read = set(test_files) if test_files is not None else set(tests) if any(subs[n] for n in part) \
            else set()
        if not named and want != "checks":   # an item that names no file: the files this version changes, read whole
            # (an outline would read as a miss; task 64)
            changed = [f["path"] for f in plan.get("files", []) if f.get("change") not in ("same", None)
                       and f["path"] in code and not smithy_langs.is_test(f["path"])]
            named = whole_within(changed, written, "\n".join(part.values()),
                                 _CHECK_WHOLE - sum(len(written[t]) for t in test_read) // 3.5
                                 - len(p["request"]) // 3.5)
        if want == "change" and ceiling and len(named) > 1:
            # the change itself, split off: its named files whole only within the first provider's minute (less room
            # for the rest of the ask), those most about the item first (task 78: item 1 named both test files)
            named = whole_within(sorted(named), written, "\n".join(part.values()), ceiling - _ASK_ROOM)
        read = sorted(named | test_read)
        # a split ask: only the files it reads are whole, the rest outlines, so a file the item names but this ask
        # isn't about (the other test file) doesn't stay whole (task 78)
        shown = files if want is None else "\n\n".join(
            f"--- {path} ---\n{written[path][:cap]}" if path in read else
            f"--- {path} --- (outline only: its names and signatures; the whole file is in the build)\n"
            + outline(path, written[path]) for path in code)
        msgs = [{"role": "system", "content": SYSTEM},
                {"role": "user", "content": f"The project: {redact(p['request'])}\n\nIts files now:\n\n{shown}"},
                {"role": "user", "content":
                 "These changes were asked for:\n\n" + redact("\n\n".join(part.values())) +
                 "\n\nCheck the files above, not the request" + (f" (read {', '.join(read)} in full)" if read else "")
                 + ". Reply with one line for each of these, and no other text:\n" + "\n".join(lines) +
                 "\n\nA DONE must quote one exact line copied from the file, in backticks; the quote is looked up "
                 "in the file, and a DONE whose quote isn't there counts as missing. A lettered check is DONE only "
                 "when a test really checks it. If you can't quote it, it's MISSING. " + CHECKLIST_JSON_HINT}]
        return msgs, read

    def ask(part: dict[int, str], want: str | None = None,
            test_files: set[str] | None = None) -> tuple[dict[str, tuple[str, str, str, str]], str]:
        msgs, read = messages_for(part, want, test_files)
        # room for models that think first (task 38); one more ask when none can be read
        with worker_shared.answer_shape(CHECKLIST_SCHEMA):
            reply = ctx.chat(msgs, 4000)
        got = smithy_notes._parse_proofs(reply)

        def again(said: str) -> list[dict]:
            """A re-ask after a reply that has something in it: that reply put in shape, without the files again
            (fix 9t, task 99). Every DONE's quote is
            still looked up in the files by code. An empty reply has nothing to reshape: the files go again."""
            if not said.strip():
                return msgs
            return [msgs[0], {"role": "user", "content": "(The files were in the first ask; every quote you give is "
                              "looked up in them.)"}] + msgs[2:]
        if not got:
            log.info("checklist: no ticks in the reply (%d characters); asking again", len(reply))
            more = ctx.chat(again(reply) + [{"role": "assistant", "content": reply},
                                    {"role": "user", "content": "I couldn't read that. Reply with only the lines "
                                     "asked for, like \"1: DONE - a.py: `the line`\" or \"2: MISSING - file: what's "
                                     "missing\"." + (f" (Read {', '.join(read)} in full.)" if read else "")}],
                            8000 if not reply.strip() else 4000)   # an empty reply: it thought too long (task 42)
            got = smithy_notes._parse_proofs(more)
            reply += "\n\n--- asked again ---\n\n" + more
        lost = [str(n) for n in part if str(n) not in got and (want == "change" or any(
            re.fullmatch(f"{n}[a-z]+", k) for k in got))] if want != "checks" else []
        if lost:
            # answered point by point ("d: DONE", "2a", "2b") with no line for the item as a whole, so it read "not
            # answered" (tasks 79, 116-118): asked once more, for just that line
            log.info("checklist: no line for item %s as a whole; asking again for it", ", ".join(lost))
            more = ctx.chat(again(reply) + [{"role": "assistant", "content": reply},
                                    {"role": "user", "content": "Reply with exactly one line for each of these "
                                     "items as a whole, starting with its number and nothing else first: "
                                     + "; ".join(f"\"{k}: DONE - file: `the exact line`\" or \"{k}: MISSING - what's "
                                                 "missing\"" for k in lost) + ". One line for the whole item, not its "
                                     "points one by one."}], 4000)
            for k, v in smithy_notes._parse_proofs(more).items():
                if k in lost:
                    got[k] = v
            reply += "\n\n--- asked again for the item as a whole ---\n\n" + more
        # said done by a piece too short to show it (`def record(`): asked once more, with the reason (task 82)
        short = [str(n) for n in part if want != "checks" and str(n) in got and got[str(n)][0] == "DONE" and got[str(n)][2]
                 and len(_norm(got[str(n)][2])) < 12 and not quote_shown(written, got[str(n)][1], got[str(n)][2])
                 and not shown_changed(items[n], got[str(n)][1], got[str(n)][2], written, base)]
        if short:
            log.info("checklist: the line quoted for item %s is too short to show it; asking again", ", ".join(short))
            more = ctx.chat(msgs + [{"role": "assistant", "content": reply},
                                    {"role": "user", "content": "What you quoted is too short to show the change: "
                                     + "; ".join(f"{k}: `{got[k][2]}`" for k in short) + ". Reply with exactly one line for each "
                                     "of these, quoting one whole line of the file that makes the change (or MISSING): "
                                     + "; ".join(f"\"{k}: DONE - file: `the whole line`\"" for k in short)}], 4000)
            for k, v in smithy_notes._parse_proofs(more).items():
                if k in short:
                    got[k] = v
            reply += "\n\n--- asked again for a whole line ---\n\n" + more
        return got, reply

    try:
        kept = json.loads(keep_path.read_text(encoding="utf-8")).get("done", {}) if keep_path else {}
    except (OSError, ValueError, AttributeError):
        kept = {}

    def same(n: int) -> dict:
        """The quotes an earlier check gave for item n, when the item reads the same and all are still shown."""
        k = kept.get(str(n)) or {}
        pr = k.get("proofs") or {}
        if k.get("text") != hashlib.sha256(items[n].encode("utf-8")).hexdigest() \
                or set(pr) != set(keys(n)):
            return {}
        return pr if all(quote_shown(written, w, q, in_test(key)) for key, (w, q) in pr.items()) else {}

    reused = {n: pr for n, pr in ((n, same(n)) for n in items) if pr}
    asking = {n: t for n, t in items.items() if n not in reused}
    whole = [{"role": "user", "content": files + "\n".join(asking.values())}]
    parts = ([{n: t} for n, t in asking.items()] if len(asking) > 1 and worker_cloud.prompt_tokens(whole)
             > _SPLIT_CHECKLIST else [asking] if asking else [])
    got, replies = {}, []
    said: dict[str, list[tuple[str, str, str, str]]] = {}        # every answer for a check, in the order they came
    for n, pr in reused.items():
        got.update({key: ("DONE", w, q, "") for key, (w, q) in pr.items()})
        replies.append(f"{n}: DONE (not asked again: the same item, and its {len(pr)} quoted line"
                       f"{'s are' if len(pr) != 1 else ' is'} still in the files)")
    ceiling = step_ceiling(ctx, 4000)
    asks = 0
    for part in parts:
        pieces = checklist_pieces(part, subs, rules, tests, ceiling,
                                  lambda want, tf, part=part: messages_for(part, want, tf)[0])
        if len(pieces) > 1:
            steps.info("Checking item%s %s in %d smaller asks (the change itself, then its checks one test file at a "
                       "time), so each fits the first provider's minute (about %s tokens).", "s" if len(part) > 1
                       else "", ", ".join(map(str, part)), len(pieces), f"{ceiling:,}")
        for want, tf in pieces:
            if ceiling and len(pieces) > 1:
                size = worker_cloud.prompt_tokens(shrink_for_local(messages_for(part, want, tf)[0], ceiling))
                if size > ceiling:
                    steps.info("One of these asks is still about %s tokens, over the first provider's minute (about "
                               "%s): it goes on to the next provider in the order.", f"{size:,}", f"{ceiling:,}")
            g, r = ask(part, want, tf)
            asks += 1
            for k, v in g.items():
                num = k.rstrip("abcdefghijklmnopqrstuvwxyz")
                if not num.isdigit() or int(num) not in part:
                    continue
                if want == "change" and k != num or want == "checks" and k == num:
                    continue                            # only what this ask was for
                # a check may be in either test file: a DONE from one ask wins over a MISSING from another
                if k not in got or v[0] == "DONE" and got[k][0] != "DONE":
                    got[k] = v
                said.setdefault(k, []).append(v)
            replies.append(r)

    def is_about(key: str, where: str, quote: str) -> bool:
        n = int(key.rstrip("abcdefghijklmnopqrstuvwxyz"))
        k = key[len(str(n)):]
        return about_check(key, subs[n].get(k) or rules[n].get(k) or "", items[n], written[where], quote)

    # a DONE whose line is there wins over one whose line isn't, whichever file was asked about first (task 82)
    for k, vs in said.items():
        if in_test(k) and len(vs) > 1:
            got[k] = next((v for v in vs if v[0] == "DONE" and (f := quote_shown(written, v[1], v[2], True))
                           and is_about(k, f, v[2])), got[k])

    def proof(key: str, test: bool) -> tuple[str, str]:
        """("DONE", "") when said and shown; ("MISSING", why) else; ("NOT SAID", "") when not answered."""
        if key not in got:
            return "NOT SAID", ""
        state, where, quote, note = got[key]
        if state != "DONE":
            # the file the answer names goes with it, so the fix goes there (task 80); not one that isn't in the project
            at = [r for r in written if where and (r == where or PurePosixPath(r).name == PurePosixPath(where).name)]
            at = [r for r in at if r == where] or at
            return "MISSING", (f"{at[0]}: {note}" if len(at) == 1 and not _names(note, [{"path": at[0]}]) else note)
        if not quote:
            return "MISSING", "said done, but quoted no line"
        if at_ := quote_shown(written, where, quote, test):
            if test and not is_about(key, at_, quote):
                return "MISSING", f"said done, but the test its quote is in isn't about this check: `{quote[:80]}`"
            why = "" if test else not_made(items[int(key)], at_, quote, written, base, plan)
            return ("MISSING", f"said done, but {why}") if why else ("DONE", "")
        if not test and shown_changed(items[int(key)], where, quote, written, base) and len(_norm(quote)) < 24:
            return "DONE", ""
        if not test and became_shown(items[int(key)], where, quote, written, base):
            return "DONE", ""                           # quoted as it was before; the file has it as the change says (11e)
        if len(_norm(quote)) < 12:                      # never "isn't in the file" of a quote that may be there (task 81)
            return "MISSING", (f"said done, but its quote is too short to show it: `{quote[:80]}`; quote the whole line "
                               + ("of the test that checks it" if test else "that makes the change"))
        return "MISSING", (f"said done, but its quote isn't in {where or 'the files'}"
                           + (" inside a test" if test else "") + f": `{quote[:80]}`")

    out, shown = {}, []
    for n in items:
        state, note = proof(str(n), False)
        if state == "NOT SAID" and not any(f"{n}{k}" in got for k in subs[n]):
            out[n] = ("NOT SAID", "")
            continue
        why = [note] if state != "DONE" and note else ["the change itself: not answered"] if state == "NOT SAID" \
            else []
        lacking = []
        for k, text in subs[n].items():
            s, w = proof(f"{n}{k}", True)
            if s != "DONE":
                lacking.append(f"({k}) {text[:90]}" + (f" [{w}]" if w else ""))
        if lacking:
            where = f" in {', '.join(tests)}" if tests else ""
            why.append(f"{len(lacking)} of {len(subs[n])} checks not shown in a test{where}: " + "; ".join(lacking))
        broken = []
        for k, r in rules[n].items():
            s, w = proof(f"{n}{k}", True)
            if s != "DONE":
                broken.append(f"({k}) {r[:120]}" + (f" [{w}]" if w else ""))
        if broken:
            # never in a test file the request keeps as it is (task 90)
            open_tests = [t for t in tests if t not in request_keeps]
            # a new test goes in the request's own tests file when there is one (fix 9g, task 95)
            if REQUEST_TESTS in open_tests:
                open_tests = [REQUEST_TESTS]
            where = f" in {', '.join(open_tests)}" if open_tests else ""
            why.append(f"{len(broken)} of {len(rules[n])} rules in the request not checked by a test{where} (add a "
                       "test that checks each, as the request says): " + "; ".join(broken))
            lacking += broken
        out[n] = ("DONE", "") if state == "DONE" and not lacking else ("MISSING", "; ".join(why)[:1400])
        shown.append(f"{n}: {out[n][0]}" + (f" - {out[n][1]}" if out[n][1] else ""))
    if keep_path is not None:                           # what's DONE, with its quotes, for the next check
        done = {str(n): {"text": hashlib.sha256(items[n].encode("utf-8")).hexdigest(),
                         "proofs": {key: [got[key][1], got[key][2]] for key in keys(n)}}
                for n in items if out[n][0] == "DONE"}
        try:
            keep_path.write_text(json.dumps({"done": done}, indent=1), encoding="utf-8")
        except OSError:
            pass
    if log_path is not None:                            # kept for review: what the checklist said, each round
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(f"=== checklist ({len(got)} lines read, {asks} ask{'s' if asks != 1 else ''}) "
                     "===\n" + "\n\n--- next item ---\n\n".join(replies)
                     + "\n\n--- after looking up the quotes ---\n" + "\n".join(shown) + "\n\n")
    return out


def _item_files(items: dict[int, str], written: dict[str, str]) -> dict[int, list[str]]:
    """The files each item names; an item with lettered checks is shown in the test files, so they count too
    (task 56)."""
    code = [{"path": r} for r in written if not r.lower().endswith(".md")]
    tests = {r for r in written if smithy_langs.is_test(r)}
    return {n: sorted(set(_names(t, code, stems=True)) | (tests if sub_points(t) else set())) for n, t in items.items()}


def _no_change_no_done(ticks: dict[int, tuple[str, str]], written: dict[str, str], path: Path | None,
                       files_of: dict[int, list[str]] | None = None) -> dict[int, tuple[str, str]]:
    """A check that says DONE for an item an earlier check found MISSING, with none of that item's files changed
    since, is wrong (task 56), so the item stays MISSING. `files_of`: the files each item names (default: all;
    README.md never counts). What's
    MISSING, with a fingerprint of its files, is kept in `path` across continue runs."""
    if path is None:
        return ticks
    every = [k for k in written if not k.lower().endswith(".md")]

    def mark(n: int) -> str:
        names = sorted(r for r in ((files_of or {}).get(n) or every) if r in written) or sorted(every)
        return hashlib.sha256("\0".join(f"{k}\0{written[k]}" for k in names).encode("utf-8")).hexdigest()
    try:
        last = json.loads(path.read_text(encoding="utf-8")).get("items", {})
    except (OSError, ValueError, AttributeError):
        last = {}
    same = {k: v for k, v in last.items() if k.isdigit() and v.get("files") == mark(int(k))}
    ticks = {n: ("MISSING", same[str(n)]["note"] + " (a later check said done, but none of its files changed since)")
             if s == "DONE" and str(n) in same else (s, note) for n, (s, note) in ticks.items()}
    keep = dict(same)                                  # still unchanged: what was missing stays known
    keep.update({str(n): {"note": note, "files": mark(n)} for n, (s, note) in ticks.items() if s == "MISSING"})
    try:
        path.write_text(json.dumps({"items": keep}, indent=1), encoding="utf-8")
    except OSError:
        pass
    return ticks


# -- a person's word on a locked test: `smithy.py decide ID TEST test|code|both`
def decided_path(job_id: int) -> Path:
    return SMITHY.results_dir / f"{job_id:05d}-decided.json"


def decisions(job_id: int) -> dict[str, dict]:
    """{test name: {"side": "test"|"code"|"both", "by": "smithy"|"person", "why": ..., "times": n, "at": history index}}.
    An older file's plain "test"/"code" values read as a person's word."""
    try:
        got = json.loads(decided_path(job_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out = {}
    for k, v in (got.items() if isinstance(got, dict) else []):
        d = {"side": v, "by": "person"} if isinstance(v, str) else v if isinstance(v, dict) else {}
        if d.get("side") in SIDES:
            out[str(k)] = d
    return out


def record_decision(job_id: int, test: str, side: str, by: str, why: str = "", at: int = 0,
                    before: dict | None = None) -> dict:
    """Kept in results\\NNNNN-decided.json (not written for job 0, a test run); returns the new entry."""
    now = decisions(job_id) if job_id else {}
    prev = (before or {}).get(test) or now.get(test, {})
    entry = {"side": side, "by": by, "why": why[:400], "times": int(prev.get("times", 0)) + 1 if by == "smithy" else 0,
             "at": at}
    if job_id:
        now[test] = entry
        decided_path(job_id).write_text(json.dumps(now, indent=1), encoding="utf-8")
    return entry


SIDES = ("test", "code", "both")


_VERDICT = re.compile(r"(?im)^\W*(TEST|CODE|BOTH)\b[^\n]*(?:\n+[*_ ]*because[*_ ]*:?[*_ ]*\s*(.+))?")


def called_signatures(test_src: str, code: dict[str, str]) -> str:
    """How each function of the build that the test calls is defined: its `def` line and its docstring's first
    paragraph, so the judge sees how it's meant to be called (task 77)."""
    try:
        called = {n.func.id if isinstance(n.func, ast.Name) else n.func.attr
                  for n in ast.walk(ast.parse(test_src)) if isinstance(n, ast.Call)
                  and isinstance(n.func, (ast.Name, ast.Attribute))}
    except SyntaxError:
        return ""
    out = []
    for rel, text in code.items():
        if _is_test(rel) or not rel.lower().endswith(".py"):
            continue
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        for n in ast.walk(tree):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in called:
                doc = (ast.get_docstring(n) or "").split("\n\n")[0].strip()
                out.append(f"{rel}: def {n.name}({ast.unparse(n.args)})" + (f"\n    \"{doc}\"" if doc else ""))
    return "\n".join(out)


def _judge_messages(request: str, test: str, test_src: str, failure: str, code: dict[str, str]) -> list[dict]:
    shown = "\n\n".join(f"--- {r} ---\n{t[:6000]}" for r, t in code.items())
    sigs = called_signatures(test_src, code)
    return [{"role": "system", "content": SYSTEM},
            {"role": "user", "content":
             "The request (it decides who's right):\n\n" + redact(request) + "\n\nThis test has failed in several "
             f"test runs in a row:\n```python\n{test_src}\n```\n\nHow it fails (on Windows 11):\n```\n{failure[-2500:]}"
             + (f"\n```\n\nHow each function it calls is defined:\n```\n{sigs}" if sigs else "")
             + f"\n```\n\nThe code it tests:\n\n{shown}"},
            {"role": "user", "content":
             "Which one is wrong, judged only against the request's own words? Answer TEST when the test calls a "
             "function differently from how it's defined above (other arguments, in another order, or of another "
             "kind): the request asks for what the function does, never for a new way to call it. Answer TEST when "
             "the test expects "
             "something the request doesn't ask for, or can't be true here (for example a path written with / where "
             "Windows gives \\, a value the request never names, a setup that doesn't match the request's example). "
             "A check's conditions are part of its setup (\"with none of these in the glossary\", \"with X in "
             "Y\", \"when ...\", \"if ...\"): a test that doesn't set one up, or sets up its opposite, "
             "expects something the request doesn't ask for, so answer TEST. "
             "Answer CODE when the code doesn't do what the request asks. Answer BOTH only when each is wrong in its "
             "own way: the test checks something the request doesn't ask for (or can't be true), AND the code doesn't "
             "do what the request asks. Reply with exactly two lines:\n"
             "TEST, CODE or BOTH\nBecause: one plain sentence that quotes the request's words it rests on. "
             + JUDGE_JSON_HINT}]


_STRENGTH = re.compile(r"(?im)^\W*(SAME|WEAKER)\b[^\n]*(?:\n+[*_ ]*(?:because|missing)[*_ ]*:?[*_ ]*\s*(.+))?")


# what a correction of a test judged wrong is told (task 60)
CORRECT_RIGHT = ("Correct only the part found wrong. Keep what each check looks at as wide as the request says (\"the "
                 "saved file\" means the whole file, not one field of it), and keep every value it checks. Compare "
                 "words as whole words (split the text into words), never as parts of other words.")


def review_test(ctx, request: str, test: str, src: str, old_src: str = "", min_b: float = 70) -> tuple[str, str] | None:
    """("same" | "weaker", what it no longer checks) for a test judged wrong and corrected, by a strong model against
    the request: with `old_src`, the corrected test against the one before; without, the test against the request
    alone. None when no strong model is free or the answer can't be read (task 60)."""
    shown = (f"The test before it was corrected:\n```python\n{old_src}\n```\n\nThe corrected test:\n```python\n{src}\n```"
             if old_src else f"The test:\n```python\n{src}\n```")
    msgs = [{"role": "system", "content": SYSTEM},
            {"role": "user", "content": "The request (it decides):\n\n" + redact(request) + f"\n\n{test} was judged "
             "wrong against the request (it checked something the request doesn't ask for) and corrected.\n\n" + shown},
            {"role": "user", "content":
             "Apart from the part that was wrong, does " + ("the corrected test still check everything the old one "
                                                             "checked that the request asks for" if old_src else
                                                             "this test check everything the request asks of it")
             + ", as strictly and over as much (the whole file, every word or value the request names)? Answer SAME "
             "if it does, WEAKER if it checks less. Reply with exactly two lines:\nSAME or WEAKER\nBecause: what it "
             "no longer checks, quoting the request's words (or \"nothing\")"}]
    try:
        with worker_shared.strong_models(min_b):
            text = ctx.chat(msgs, 2000)
    except (BudgetOut, TooLongForLocal):
        raise
    except (worker_cloud.NoStrongModel, RuntimeError, ValueError):
        return None
    m = _STRENGTH.search(text or "")
    if not m:
        return None
    return m.group(1).lower(), " ".join((m.group(2) or "").split())[:400]


# every object closed (additionalProperties false): Cerebras's strict mode refuses an answer shape without it (task 68)
JUDGE_MANY_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["verdicts"],
                     "properties": {"verdicts": {"type": "array", "items": {
                         "type": "object", "additionalProperties": False, "required": ["test", "verdict", "because"],
                         "properties": {"test": {"type": "string"},
                                        "verdict": {"type": "string", "enum": ["TEST", "CODE", "BOTH"]},
                                        "because": {"type": "string"}}}}}}


# cloud tokens a verdict needs left after it: the judge call and one edit step to act on it (task 97's edit steps were
# about 19,000 to 62,000 tokens after shrinking; fix 9n)
JUDGE_ROOM = 30_000


_TB_FRAME = re.compile(r'(?m)^\s*File "([^"]+)", line \d+, in (\S+)')


_OWN_NAME_ERROR = re.compile(r"(?m)^(?:NameError|UnboundLocalError): ")


def own_code_crashes(full: str, test_file: str) -> set[str]:
    """The failing tests whose error is a name their own code never defined (NameError or UnboundLocalError raised
    in a frame of the test file itself, or in a `python -c` program the test runs, which prints File "<string>"):
    the test is broken, whatever the code does (fix 9n). An ImportError or AttributeError isn't one: the code may lack
    what the test rightly asks for."""
    me = PurePosixPath(test_file.replace("\\", "/")).name
    out = set()
    for m in re.finditer(r"(?ms)^(?:FAIL|ERROR): (\w+) \(.*?(?=^(?:FAIL|ERROR): |^-{20,}\s*\nRan \d+|\Z)", full or ""):
        block = m.group(0)
        if not _OWN_NAME_ERROR.search(block):
            continue
        last_error = list(_OWN_NAME_ERROR.finditer(block))[-1]
        before = _TB_FRAME.findall(block[:last_error.start()])     # the frame printed last before the error line
        if before and (PurePosixPath(before[-1][0].replace("\\", "/")).name == me or before[-1][0] == "<string>"):
            out.add(m.group(1))
    return out


def judge_tests(ctx, request: str, tests: dict[str, str], failure: str, code: dict[str, str],
                min_b: float = 70, batch: int = 8, unjudged: dict[str, str] | None = None,
                again: bool = False) -> dict[str, tuple[str, str]]:
    """{test: (side, why)} for several tests that keep failing, judged together: one strong-model call for up to
    `batch` tests, which share the request and the code, so every file isn't read once per test (task 68). One test:
    judge_test as before. A test missing from an answer that judged others is asked about once more, with the rest
    that were left out; still missing, it isn't judged this run (task 84). `unjudged`: filled with why, for each not
    judged."""
    names = list(tests)
    why = unjudged if unjudged is not None else {}
    if len(names) == 1:
        one = judge_test(ctx, request, names[0], tests[names[0]], failure, code, min_b, why)
        return {names[0]: one} if one else {}
    out: dict[str, tuple[str, str]] = {}
    for k in range(0, len(names), batch):
        part = names[k:k + batch]
        msgs = _judge_messages(request, ", ".join(part), "\n\n".join(tests[n] for n in part), failure, code)
        msgs[-1] = {"role": "user", "content": msgs[-1]["content"].split(" Reply with exactly two lines:")[0]
                    + " Judge each of these tests on its own: " + ", ".join(part) + ". Answer as JSON: "
                    '{"verdicts": [{"test": name, "verdict": "TEST" or "CODE" or "BOTH", "because": one plain '
                    "sentence that quotes the request's words it rests on}]}, one entry for each test."}
        try:
            with worker_shared.strong_models(min_b), worker_shared.answer_shape(JUDGE_MANY_SCHEMA):
                data = _json_reply(ctx.chat(msgs, 4000)) or {}
        except (BudgetOut, TooLongForLocal):
            raise
        except (worker_cloud.NoStrongModel, RuntimeError, ValueError):
            why.update(dict.fromkeys(part, _NO_STRONG))
            continue
        for v in data.get("verdicts") or []:
            n, side = str(v.get("test", "")).strip(), str(v.get("verdict", "")).lower()
            if n in part and side in SIDES:
                out[n] = (side, " ".join(str(v.get("because") or "").split())[:400])
        rest = [n for n in part if n not in out]
        why.update(dict.fromkeys(rest, _LEFT_OUT))
        if rest and len(rest) < len(part) and not again:
            try:
                more = judge_tests(ctx, request, {n: tests[n] for n in rest}, failure, code, min_b, batch, why, True)
            except (BudgetOut, TooLongForLocal):        # what was judged stays; the next step meets the limit itself
                why.update(dict.fromkeys(rest, _NO_ROOM))
                return out
            out.update(more)
            for n in more:
                why.pop(n, None)
    return out


_CHECKS_LESS = re.compile(r"\bchecks fewer (?:exact values|real comparisons|values)\b|\bremoves \d+ assertions?\b|\bchecks? only a part of\b")


def keep_the_checks(rel: str, broke: str) -> str:
    """Said with a test edit refused for checking less: how a wrong example can be put right with nothing lost
    (task 84). The guards stay as they are."""
    if not _is_test(rel) or not _CHECKS_LESS.search(broke):
        return ""
    return (" Keep every assertion, and every exact value and comparison it makes. When an example in the test can't be right, "
            "change the example itself (another input that does what the request says, and the result expected of it), "
            "and take no check away.")


_KEEPS_BEHAVIOUR = re.compile(r"(?i)[^.\n]*\b(?:no\s+(?:other\s+)?(?:program\s+)?behaviou?r\b[^.\n]*\bchanges?|"
                              r"(?:every|all|any)\s+other\s+behaviou?r\b[^.\n]*\b(?:stays?|remains?)|"
                              r"behaves?\s+(?:exactly\s+)?as\s+(?:before|it\s+did|on\s+\w+))[^.\n]*\.?")


def own_tests_note(tests: list[str], job_id: int, change: str) -> str:
    """Said to the judge with failing tests The Smithy wrote in this task (test_t<job>_...), and the request's sentences
    that keep the program's other behaviour as it is: a test written here can be what's wrong, and a CODE verdict can't
    ask for a change of behaviour the request rules out (fix 9c, task 94)."""
    mine = [t for t in tests if job_id and t.startswith(f"test_t{job_id}_")]
    if not mine:
        return ""
    keeps = [" ".join(m.group(0).split()) for m in _KEEPS_BEHAVIOUR.finditer(change or "")]
    return ("\n\nThese failing tests were written by The Smithy in this task, from the request (not by the person who "
            "asked for it): " + ", ".join(mine) + ". Before judging CODE, check that the test calls the code the way the "
            "code works (its arguments, its on/off switches, the folders it makes) and that its own setup can pass at all."
            + ("\nThe request also says: " + " ".join(f'"{k}"' for k in keeps)
               + " A verdict of CODE can't ask for a change of behaviour these words rule out: then the test is wrong (TEST)."
               if keeps else ""))


_NO_STRONG = "no strong model was free to judge it"


_LEFT_OUT = "the judge's answer left it out, or couldn't be read"


_NO_ROOM = "the judge's answer left it out, and a limit was reached before it could be asked again"


def not_judged_notes(test_file: str, tests: list[str], why: dict[str, str]) -> list[str]:
    """What the result says of tests that keep failing and weren't judged, by the reason."""
    out = []
    for reason in (_NO_STRONG, _LEFT_OUT, _NO_ROOM):
        mine = [n for n in tests if why.get(n, _NO_STRONG) == reason]
        if mine:
            out.append(f"**`{test_file}`: {', '.join(mine)} failed in several test runs in a row.** "
                       + ("No strong model was free to judge whether the test or the code is wrong" if reason == _NO_STRONG else
                          "The judge was asked whether the test or the code is wrong, and its answer left "
                          + ("them" if len(mine) > 1 else "it") + (" out; a limit was reached before it could be asked again"
                                                                   if reason == _NO_ROOM else " out or couldn't be read"))
                       + ", so neither was changed for them; they're judged on the next run.")
    return out


def judge_test(ctx, request: str, test: str, test_src: str, failure: str, code: dict[str, str],
               min_b: float = 70, unjudged: dict[str, str] | None = None) -> tuple[str, str] | None:
    """("test" | "code" | "both", why) for a test that keeps failing, by a strong model against the request; None when no
    strong model is free or the answer can't be read. The Smithy judges it itself: a person using Othos can't be
    expected to (the user's rule; task 58)."""
    try:
        # room to think first: gpt-oss models reason before answering, and 400 tokens gave empty replies (task 58)
        with worker_shared.strong_models(min_b), worker_shared.answer_shape(JUDGE_SCHEMA):
            text = ctx.chat(_judge_messages(request, test, test_src, failure, code), 2000)
    except (BudgetOut, TooLongForLocal):
        raise
    except (worker_cloud.NoStrongModel, RuntimeError, ValueError):
        if unjudged is not None:
            unjudged[test] = _NO_STRONG
        return None
    if unjudged is not None:
        unjudged[test] = _LEFT_OUT
    data = _json_reply(text)
    if data and str(data.get("verdict", "")).lower() in SIDES:
        return str(data["verdict"]).lower(), " ".join(str(data.get("because") or "").split())[:400]
    m = _VERDICT.search(text or "")
    if not m:
        return None
    return m.group(1).lower(), " ".join((m.group(2) or "").split())[:400]


CONFLICTS_SCHEMA = {"type": "object", "additionalProperties": False,
                    "properties": {"conflicts": {"type": "array", "items": {"type": "string"}}}, "required": ["conflicts"]}


_JSON_END = re.compile(r'"\s*\]\s*\}|<!\[|\]\s*\}\s*\]\s*\}')


def real_conflicts(items: list, request: str) -> list[str]:
    """The conflicts that read as conflicts in this request: each cut where a broken JSON reply closes, then kept only
    when at least half of its longer words are the request's own, never the model's own working-out (task 79)."""
    words = {w.lower() for w in re.findall(r"[A-Za-z][A-Za-z0-9_]{3,}", request)}
    out = []
    for c in items:
        text = " ".join(_JSON_END.split(str(c))[0].split()).strip(" ,;")
        mine = [w.lower() for w in re.findall(r"[A-Za-z][A-Za-z0-9_]{3,}", text)]
        if len(text) >= 25 and len(mine) >= 4 and sum(w in words for w in mine) * 2 >= len(mine):
            out.append(text[:300])
    return out[:6]


def request_conflicts(ctx, job_id: int, request: str) -> list[str]:
    """Things in a request that can't both be true, found once per task, before tests are written from it: tests lock
    in one side of a contradiction, and every fix round fights the other (task 67). A plan already lists
    these; a follow-up has no plan, so it's asked here. [] when there are none or no model can say."""
    saved = SMITHY.results_dir / f"{job_id:05d}-conflicts.json"
    try:
        return real_conflicts(list(json.loads(saved.read_text(encoding="utf-8"))), request)
    except (OSError, ValueError):
        pass
    msgs = [{"role": "system", "content": RULES + " You check a request for a program before it is built."},
            {"role": "user", "content": "List the things in this request that can't both be true, or that contradict "
                                        "an example the request itself gives (a rule saying one thing and a sample "
                                        "showing another). Quote both sides briefly. Only real contradictions, not "
                                        "missing details. An empty list if there are none. Answer as JSON: "
                                        '{"conflicts": ["..."]}\n\nThe request:\n' + request[:12000]}]
    try:
        with worker_shared.answer_shape(CONFLICTS_SCHEMA):
            data = _json_reply(ctx.chat(msgs, 1500)) or {}
    except (BudgetOut, TooLongForLocal, worker_backend.Stopped):    # a cancel is never "no conflicts"
        raise
    except Exception:
        return []
    found = real_conflicts([c for c in data.get("conflicts") or [] if str(c).strip()], request)
    try:
        saved.write_text(json.dumps(found), encoding="utf-8")
    except OSError:
        pass
    return found


def _request_checks(items: dict[int, str]) -> list[str]:
    """Each lettered check and each rule no check covers, as "2a: ..." lines."""
    out = []
    for n, t in items.items():
        subs = sub_points(t)
        out += [f"{n}{k}: {v}" for k, v in subs.items()]
        rules = dict(zip([c for c in "zyxwvutsrq" if c not in subs], smithy_diagnose.rules_of(t)))
        out += [f"{n}{k}: {v}" for k, v in rules.items()]
    return out


def _plain(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text.lower()).split())


def uncovered_checks(checks: list[str], tests_src: str) -> list[str]:
    """The "2a: text" lines whose text no test in `tests_src` quotes (each request test starts with a comment that
    quotes its check word for word). A follow-up inherits the earlier version's test_request.py, which holds tests
    for the earlier request's checks; without this its new checks had no request test at all (task 67)."""
    have = _plain(tests_src)
    return [c for c in checks if _plain(c.split(": ", 1)[-1])[:60] not in have]


# a check that the run's report (its output) says something: answered from the Sandbox output (fix 10c)
_REPORT_CHECK = re.compile(r"(?i)\b(?:the (?:test )?run'?s (?:own )?report|the smithy'?s own (?:listing|report))\b"
                           r"[^.]{0,80}?\bsays?\b")


def _report_answer(key: str, text: str, output: str) -> str:
    """(l)-type checks: the lines of the Sandbox output that name what the check's `backticked` text names (an
    %ENV% part left out). Passed only when such lines are there; never on a guess."""
    names = [re.sub(r"%\w+%[\\/]?", "", b).replace("/", "\\").strip("\\ ").lower()
             for b in re.findall(r"`([^`\n]{3,200})`", text)]
    names = [n for n in names if len(n) >= 3]
    lines = [x.strip() for x in output.splitlines() if x.strip()]
    hits = [x for x in lines if any(n in x.replace("/", "\\").lower() for n in names)] if names else []
    if not hits:
        return (f"{key} not answered: the Sandbox output doesn't say it"
                + ("" if names else " (the check names nothing to look for)") + f". ({text[:120]})")
    at = lines.index(hits[0])
    shown = lines[at:at + 4]
    return f"{key} passed (from the Sandbox output): " + " | ".join(x[:120] for x in shown) + "."


_LISTED_CHECK = re.compile(r"(?i)\brunner'?s list\b|\btest runner\b|\bappear in the (?:list|run)\b")


_LINES_UNCHANGED = re.compile(r"(?i)\bevery line (?:they|it) checks?\b[^.;]{0,40}\bunchanged\b")


_SWAPPED = re.compile(r"(?i)\bin place of\b|\binstead of\b|\bbecomes?\b")


def _assert_lines(fn: ast.AST) -> list[str]:
    """A test's assert calls, as text and sorted (a body moved into try/finally keeps them, in another order)."""
    return sorted(ast.unparse(c) for c in ast.walk(fn) if isinstance(c, ast.Call)
                  and isinstance(c.func, ast.Attribute) and c.func.attr.startswith("assert"))


def _func_nodes_in(folder: Path) -> dict[str, ast.AST]:
    out: dict[str, ast.AST] = {}
    for f in Path(folder).rglob("*.py"):
        if smithy_sandbox.is_test(f.name):
            out.update(_func_nodes(f.read_text(encoding="utf-8", errors="replace")))
    return out


_RUNS_COUNT = re.compile(r"(?i)\b(\w+\.py)\s+(?:now\s+)?runs\s+(\d+)\s+tests?\b")


def not_looked_at(text: str, by_name: bool) -> list[str]:
    """The sentences of a check about the test run that its answer says nothing about (task 84)."""
    out = []
    for i, s in enumerate(x for x in re.split(r"(?<=[.;])\s+", text.strip()) if re.search(r"\w", x)):
        if _RUN_CHECK.search(s) or _LISTED_CHECK.search(s) and not by_name or _RUNS_COUNT.search(s) or smithy_baseline.wants_zero(s):
            continue
        if by_name and not i:                           # the names are read from the first sentence
            continue
        out.append(s.strip().rstrip(".;"))
    return out


def run_check_answers(checks: list[str], failing_now: set[str], parent_folder: Path | None,
                      failing_then: set[str] | None, folder: Path, ran: bool, counts: dict[str, int] | None = None,
                      output: str = "") -> list[str]:
    """The answers of _run_answers, with what each leaves unanswered said: "passed" becomes "partly" when some of the check's
    sentences weren't looked at, and "test_a.py runs 44 tests" is compared with the run (`counts`: {test file: how many ran}).
    `output`: the Sandbox runs' text, for checks on what the run's report says (fix 10c)."""
    out = []
    for c, a in zip(checks, _run_answers(checks, failing_now, parent_folder, failing_then, folder, ran, output)):
        key, _, text = c.partition(": ")
        m = re.match(rf"{re.escape(key)} (passed|FAILED) ", a)
        if m and m.group(1) == "passed":
            by_name = bool(named_tests(c))
            rest = not_looked_at(text, by_name)
            wrong = []
            for file, n in _RUNS_COUNT.findall(text):
                got = (counts or {}).get(file)
                if got is None:
                    rest.append(f"{file} runs {n} tests")
                elif got != int(n):
                    wrong.append(f"{file} ran {got} tests, not {n}")
            if wrong:
                a = a.replace(f"{key} passed ", f"{key} FAILED ", 1).rstrip(".") + "; " + "; ".join(wrong) + "."
            elif rest:
                a = a.replace(f"{key} passed ", f"{key} partly ", 1).rstrip(".") + ". Not looked at: " + "; ".join(x[:120] for x in rest) + "."
        out.append(a)
    return out


def _run_answers(checks: list[str], failing_now: set[str], parent_folder: Path | None,
                 failing_then: set[str] | None, folder: Path, ran: bool, output: str = "") -> list[str]:
    """Each check about the test run, answered from the Sandbox runs: "runs/appears in the runner's list" by the
    tests hidden inside another test in the earlier version that now run on their own (and pass); anything else by
    the earlier version's passing tests that fail now. Not answered when the tests didn't run or the earlier version's
    last run isn't known (never answered on a guess)."""
    out: list[str] = []
    known = ran and failing_then is not None and parent_folder is not None
    hidden_then: set[str] = set()
    hidden_now: set[str] = set()
    if known:
        for base, into in ((Path(parent_folder), hidden_then), (Path(folder), hidden_now)):
            for f in base.rglob("*.py"):
                if smithy_sandbox.is_test(f.name):
                    into |= _nested_tests(f.read_text(encoding="utf-8", errors="replace"))
    for c in checks:
        key, _, text = c.partition(": ")
        if _REPORT_CHECK.search(text) and not named_tests(c):      # what the run's report says (fix 10c)
            out.append(_report_answer(key, text, output) if ran else
                       f"{key} not answered: the tests didn't run. ({text[:120]})")
            continue
        if not known:
            why = "the tests didn't run" if not ran else "the earlier version's test run isn't known"
            out.append(f"{key} not answered: {why}. ({text[:120]})")
            continue
        if (names := named_tests(c)):                   # tests by name: each has to be there, run, and pass
            now_nodes = _func_nodes_in(folder)
            runs = set(now_nodes)
            gone = [n for n in names if n not in runs]
            bad = [n for n in names if n in failing_now or n in hidden_now]
            broke = sorted(failing_now & (protected_tests(parent_folder, failing_then) - hidden_then)) \
                if _RUN_CHECK.search(text) else []
            # "with every line they check unchanged": their asserts against the earlier version's, by code (task 91)
            changed = []
            if _LINES_UNCHANGED.search(text) and not _SWAPPED.search(text):
                then_nodes = _func_nodes_in(Path(parent_folder))
                changed = [n for n in names if n in now_nodes and (n not in then_nodes or
                           _assert_lines(then_nodes[n]) != _assert_lines(now_nodes[n]))]
            out.append(f"{key} {'FAILED' if gone or bad or broke or changed else 'passed'} (from the Sandbox run, by name): "
                       + "; ".join(filter(None, [
                           f"fail: {', '.join(bad)}" if bad else "", f"not there: {', '.join(gone)}" if gone else "",
                           f"these passed before and fail now: {', '.join(broke)}" if broke else "",
                           f"the lines they check changed from the earlier version: {', '.join(changed)}" if changed else "",
                           f"{len(names) - len(gone) - len(bad)} of {len(names)} pass"]))
                       + ("; the lines they check are the earlier version's" if _LINES_UNCHANGED.search(text)
                          and not _SWAPPED.search(text) and not changed and not gone else "") + ".")
            continue
        if _LISTED_CHECK.search(text):
            moved = sorted(hidden_then - hidden_now)
            bad = sorted((hidden_then & hidden_now) | (set(moved) & failing_now))
            out.append(f"{key} {'passed' if moved and not bad else 'FAILED'} (from the Sandbox run): "
                       + (f"now run on their own: {', '.join(moved)}" if moved else "no test that was hidden now runs")
                       + (f"; still hidden or failing: {', '.join(bad)}" if bad else "") + ".")
            continue
        if smithy_baseline.wants_zero(text) and failing_now:    # "0 failures" isn't met by "none that passed before"
            out.append(f"{key} FAILED (from the Sandbox run): {len(failing_now)} fail: {', '.join(sorted(failing_now))}.")
            continue
        # a test hidden inside another one never ran, so it didn't pass before
        broke = sorted(failing_now & (protected_tests(parent_folder, failing_then) - hidden_then))
        out.append(f"{key} {'FAILED' if broke else 'passed'} (from the Sandbox run against the earlier version's): "
                   + (f"these passed before and fail now: {', '.join(broke)}." if broke else
                      "no test that passed before fails now."))
    return out


def _own_dedent(lines: list[str]) -> str:
    """The lines less the first line's own indentation, taken only from lines that start with it; a line further left
    (a long text continued at the margin, inside brackets) stays as it is. textwrap.dedent removed nothing when any
    line sat further left, and a test too deep can hide inside the test above it (task 72)."""
    first = lines[0] if lines else ""
    pad = first[:len(first) - len(first.lstrip())]
    return "\n".join(x[len(pad):] if x.startswith(pad) else x for x in lines)


def corrected_funcs(reply: str, names: set[str]) -> tuple[dict[str, str], list[str]]:
    """From a model's reply: ({test name: its source, dedented}, the top-level import lines), for the named tests only;
    ({}, []) when the reply doesn't parse."""
    body = _strip_outer_fence(reply or "", False)
    try:
        tree = ast.parse(body)
    except SyntaxError:
        return {}, []
    lines = body.splitlines()
    funcs = {}
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names and n.name not in funcs:
            start = min([d.lineno for d in n.decorator_list] + [n.lineno])
            funcs[n.name] = _own_dedent(lines[start - 1:n.end_lineno])
    imports = [ast.get_source_segment(body, n) or "" for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))]
    return funcs, [i for i in imports if i]


def replace_funcs(text: str, funcs: dict[str, str], imports: list[str] = ()) -> str:
    """The test file with each named function replaced by the given source (at the old one's indentation), and any of
    `imports` it lacks added after its last top-level import."""
    tree = ast.parse(text)
    lines = text.splitlines()
    spots = []
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in funcs:
            start = min([d.lineno for d in n.decorator_list] + [n.lineno])
            spots.append((start, n.end_lineno, n.col_offset, n.name))
    for start, end, col, name in sorted(spots, reverse=True):
        new = textwrap.indent(funcs[name].strip("\n"), " " * col).splitlines()
        lines[start - 1:end] = new
    have = {" ".join(x.split()) for x in lines}
    missing = [i for i in imports if " ".join(i.split()) not in have]
    if missing:
        last = max([n.end_lineno for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))] or [0])
        lines[last:last] = missing
    return "\n".join(lines) + ("\n" if text.endswith("\n") else "")


def review_change(ctx, request: str, name: str, old: str, new: str) -> str:
    """Why a changed test may not stay ('' when a strong model finds it checks the same against the request).
    No review, no change: it fails closed."""
    got = review_test(ctx, request, name, new, old, float(ctx.cfg.get("rewrite_min_model_b", 70) or 0))
    if not got:
        return "it couldn't be reviewed against the request"
    if got[0] == "weaker":
        return "the review found it checks less" + (f" ({got[1][:140]})" if got[1] else "")
    return ""


def imports_needed(text: str, funcs: dict[str, str], imports: list[str]) -> list[str]:
    """The names the corrected tests use that the file doesn't have yet, one import each. A repeated name is a build
    problem (F811): "from m import f" under a file's "from m import f, g" sank every correction of the batch."""
    have: set[str] = set()
    todo = list(ast.parse(text).body)
    while todo:                                         # the module's own names, also inside try/if
        n = todo.pop()
        if isinstance(n, (ast.Import, ast.ImportFrom)):
            have.update((a.asname or a.name).split(".")[0] for a in n.names)
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            have.add(n.name)
        elif isinstance(n, ast.Assign):
            have.update(t.id for t in n.targets if isinstance(t, ast.Name))
        else:
            todo += [c for c in ast.iter_child_nodes(n) if isinstance(c, (ast.stmt, ast.excepthandler))]
    used = {n.id for src in funcs.values() for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Name)}
    out = []
    for line in imports:
        for n in ast.parse(line).body:
            if not isinstance(n, (ast.Import, ast.ImportFrom)):
                continue
            for a in n.names:
                bound = (a.asname or a.name).split(".")[0]
                if bound in used and bound not in have:
                    one = (ast.Import(names=[a]) if isinstance(n, ast.Import)
                           else ast.ImportFrom(module=n.module, names=[a], level=n.level))
                    out.append(ast.unparse(one))
                    have.add(bound)
    return out


def keep_good_corrections(before: str, funcs: dict[str, str], imports: list[str], problems_of,
                          review=None) -> tuple[str, list[str], list[str]]:
    """(the test file, the tests corrected, why each other wasn't). Each correction stands or falls on its own: kept
    only if it still tests what it tested (hollow_change), `review(name, old, new)` finds nothing weaker (no review:
    not kept), and it adds no build problem. A name two tests share is never replaced: both would be overwritten
    (and assertTrue(True) is no correction)."""
    tree = ast.parse(before)
    nodes = _func_nodes(before)
    named = collections.Counter(n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)))
    good, refused = {}, []
    for name, src in funcs.items():
        if name not in nodes:
            continue
        if named[name] > 1:
            refused.append(f"{name} ({named[name]} tests have that name)")
            continue
        old = textwrap.dedent(ast.get_source_segment(before, nodes[name]) or "")
        try:
            why = ("it takes out an assertion" if _assert_count(old) > _assert_count(src) else added_skips(old, src))
            if not why:
                after = replace_funcs(before, {name: src}, imports_needed(before, {name: src}, imports))
                why = ("it checks less than before" if weakened_tests(before, after)
                       else "it would sit inside another function, so it never runs" if hidden_tests(before, after)
                       else hollow_change(tree, nodes[name], _func_nodes(after)[name]))
            if not why:
                why = review(name, old, src) if review else "nothing reviewed it against the request"
        except (SyntaxError, KeyError):
            why = "it doesn't parse"
        if why:
            refused.append(f"{name} ({why})")
        else:
            good[name] = src
    if not good:
        return before, [], refused

    def with_these(some: dict[str, str]) -> str:
        return replace_funcs(before, some, imports_needed(before, some, imports))

    def kinds(found: list[str]) -> set[str]:
        return {re.sub(r"line \d+", "", x) for x in found}

    base = problems_of(before)
    whole = with_these(good)
    if len(problems_of(whole)) <= len(base):
        return whole, sorted(good), refused
    kept: dict[str, str] = {}
    for name in sorted(good):
        found = problems_of(with_these({**kept, name: good[name]}))
        if len(found) <= len(base):
            kept[name] = good[name]
        else:
            first = sorted(kinds(found) - kinds(base))[:1] or found[-1:]
            refused.append(f"{name} (it adds a build problem: {first[0][:140]})")
    return (with_these(kept) if kept else before), sorted(kept), refused


def _correct_tests_messages(request: str, said: list[str], tests_src: str, written: dict[str, str]) -> list[dict]:
    code = "\n\n".join(f"--- {r} (outline) ---\n{outline(r, written[r])}" for r in sorted(written)
                       if r.endswith(".py") and not _is_test(r))
    return [{"role": "system", "content": SYSTEM},
            {"role": "user", "content": "The request (it decides):\n\n" + redact(request[:12000])
             + "\n\nThe request itself says its own tests are wrong and must change:\n- " + "\n- ".join(said)
             + "\n\nThe program's Python files (outlines):\n\n" + code},
            {"role": "user", "content":
             f"These tests in {REQUEST_TESTS} were written for an earlier request and fail. Correct each one so it does "
             "what the request says, for example: look only at the line the request names, or set up its own small "
             "stand-in data (in a temporary folder) instead of reading the project's real files, when the request says "
             "so. Keep each test's name. Keep every check the request asks for, as strictly as before; never skip a "
             "test and never take out an assertion. Call the code exactly as the outlines show.\n\n```python\n"
             + tests_src + "\n```\n\nReply with one Python code block: any imports these tests need, then "
             "`class Corrected(unittest.TestCase):` holding only these test methods, corrected."}]


_BECOMES = re.compile(r'"([^"\n]{1,80})"\s+becomes\s+"([^"\n]{1,80})"', re.I)


_IN_PLACE_OF = re.compile(r'"([^"\n]{1,80})"\s+in\s+place\s+of\s+"([^"\n]{1,80})"', re.I)


def renames_for(said: list[str], name: str) -> list[tuple[str, str]]:
    """The (old, new) quoted values the request's own words say a test's value becomes: '"MyVar" becomes "MyClass"',
    '"MyClass" in place of "MyVar"', from the words that name this test only."""
    out = []
    for s in said:
        if not re.search(rf"(?<!\w){re.escape(name)}(?!\w)", s):
            continue
        out += [(a, b) for a, b in _BECOMES.findall(s)] + [(b, a) for a, b in _IN_PLACE_OF.findall(s)]
    return list(dict.fromkeys(out))


def breaks_renames(said: list[str], name: str, old: str, new: str) -> str:
    """Why a corrected test goes against a "becomes" of the request ('' when it doesn't): the old test held the value
    as a string, and the correction still holds it, or doesn't hold the new one (task 85)."""
    def strings(src: str) -> set[str] | None:
        try:
            return {n.value for n in ast.walk(ast.parse(textwrap.dedent(src))) if isinstance(n, ast.Constant)
                    and isinstance(n.value, str)}
        except SyntaxError:
            return None
    was, now = strings(old), strings(new)
    if was is None or now is None:
        return ""
    for a, b in renames_for(said, name):
        if a not in was:
            continue
        # said plainly what to put, for the second ask (task 86)
        if a in now:
            return (f'the request says "{a}" becomes "{b}", and the correction still has "{a}": put "{b}" where the '
                    f'test has "{a}", and change nothing else for it')
        if b not in now:
            return (f'the request says "{a}" becomes "{b}", and the correction has no "{b}": put "{b}" where the '
                    f'test has "{a}", and change nothing else for it')
    return ""


def unchanged_test(old: str, new: str) -> str:
    """'it came back as it was ...' when a correction is the old test again (its name, docstring and comments aside),
    else '' (task 86)."""
    def body(src: str) -> str | None:
        try:
            fn = next((n for n in ast.parse(textwrap.dedent(src)).body
                       if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))), None)
        except SyntaxError:
            return None
        if fn is None:
            return None
        stmts = fn.body[1:] if fn.body and isinstance(fn.body[0], ast.Expr) and isinstance(
            getattr(fn.body[0], "value", None), ast.Constant) and isinstance(fn.body[0].value.value, str) else fn.body
        return _norm("\n".join(ast.unparse(s) for s in stmts))
    a, b = body(old), body(new)
    if a is None or b is None or a != b:
        return ""
    return "it came back as it was, so nothing was corrected: change it as the request's words about it say"


def not_a_correction(said: list[str], name: str, old: str, new: str) -> str:
    """Why a returned test can't stand as a correction, before any model reviews it ('' when nothing is wrong): the old
    test again (unchanged_test), or against a "becomes" of the request (breaks_renames)."""
    return unchanged_test(old, new) or breaks_renames(said, name, old, new)


def corrected_by_name(reply: str, todo: list[str]) -> tuple[dict[str, str], list[str]]:
    """corrected_funcs for the tests asked for, also when the reply shortened a name: `test_1b` for the only asked
    `test_t84_1b_...` is taken as that test, its def renamed back (task 86). A short name that fits two asked tests, or
    one already there, is not."""
    body = _strip_outer_fence(reply or "", False)
    try:
        tree = ast.parse(body)
    except SyntaxError:
        return {}, []
    returned = [n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    alias: dict[str, str] = {}
    for r in returned:
        # test_1b, or a name ending in the id: test_readme_lesson_1b (task 89)
        m = re.fullmatch(r"test_([a-z0-9]+)", r) or re.fullmatch(r"test_[a-z0-9_]*?_(\d+[a-z]*)", r)
        if not m or r in todo:
            continue
        fits = [a for a in todo if re.fullmatch(rf"test_t\d+_{re.escape(m.group(1))}(?:_\w+)?", a)]
        if len(fits) == 1 and fits[0] not in alias.values():
            alias[r] = fits[0]
    funcs, imports = corrected_funcs(reply, set(todo) | set(alias))
    out = {}
    for name, src in funcs.items():
        if name in alias:
            if alias[name] in out:
                continue
            src = re.sub(rf"(?m)^(\s*(?:async\s+)?def\s+){re.escape(name)}\(", rf"\g<1>{alias[name]}(", src, count=1)
            name = alias[name]
        out[name] = src
    return out, imports


def corrections_again(funcs: dict[str, str], imports: list[str], todo: list[str], said: list[str], before: str,
                      ask) -> tuple[dict[str, str], list[str]]:
    """The correcting step's one second ask: the tests that didn't come back (under their names or a short form of
    them, corrected_by_name), and those that came back unchanged or against a "becomes" of the request
    (not_a_correction), are asked for again by `ask({name: why})` (a model's reply, '' for none), and what comes back
    for those names replaces the first answer. A limit or no model on the second ask keeps the first answer
    (tasks 85, 86)."""
    nodes = _func_nodes(before)
    why = {n: "it didn't come back under its exact name" for n in todo if n not in funcs}
    why.update({n: w for n, f in funcs.items() if n in nodes and (w := not_a_correction(
        said, n, textwrap.dedent(ast.get_source_segment(before, nodes[n]) or ""), f))})
    if not why:
        return funcs, imports
    try:
        second = ask(why)
    except (BudgetOut, TooLongForLocal, worker_cloud.NoStrongModel, RuntimeError, ValueError):
        return funcs, imports                       # the next step meets the limit itself
    more_f, more_i = corrected_by_name(second, sorted(why))
    out = {**funcs, **more_f}
    # a "becomes" the model missed twice is made by code in the old test (task 87)
    for n in why:
        old = textwrap.dedent(ast.get_source_segment(before, nodes[n], padded=True) or "") if n in nodes else ""
        if old and (n not in out or not_a_correction(said, n, old, out[n])) and (swapped := swap_by_code(said, n, old)):
            out[n] = swapped
    return out, imports + [i for i in more_i if i not in imports]


def swap_by_code(said: list[str], name: str, old: str) -> str:
    """The old test with each string literal that is exactly a quoted "X" the request's words about this test say
    becomes "Y" (renames_for) written as "Y", nothing else touched; '' when there is nothing to swap."""
    pairs = dict(renames_for(said, name))
    if not pairs:
        return ""
    try:
        toks = list(tokenize.generate_tokens(io.StringIO(old).readline))
    except (tokenize.TokenError, SyntaxError, IndentationError):
        return ""
    lines = old.splitlines(keepends=True)
    edits = []
    for t in toks:
        s = t.string
        if t.type != tokenize.STRING:          # a prefixed, triple-quoted or f-string never equals the quoted value
            continue
        b = pairs.get(s[1:-1])
        if b is None or s[0] in b:             # a new value holding the quote would break the string
            continue
        edits.append((t.start[0] - 1, t.start[1], t.end[1], s[0] + b + s[0]))
    for row, a, z, new in reversed(edits):
        lines[row] = lines[row][:a] + new + lines[row][z:]
    out = "".join(lines)
    return out if edits and not breaks_renames(said, name, old, out) else ""


_NOTHING_ELSE = re.compile(r"(?i)\bnothing else\b[^.\n]{0,30}\bchang")


_OWN_FOLDER = re.compile(r"(?i)\binside (?:its|their) own temp(?:orary)? (?:folder|directory)\b")


_CHANGES_INTO = re.compile(r"(?i)\bchang\w* into it\b")


_FOLDER_NAMES = ("_cwd_before", "_own_dir")


def _says_of(said: list[str], name: str, *words: re.Pattern) -> bool:
    """Do the request's words that name this test also say each of these?"""
    return any(re.search(rf"(?<!\w){re.escape(name)}(?!\w)", s) and all(w.search(s) for w in words) for s in said)


def only_swap_by_code(said: list[str], name: str, old: str) -> str:
    """The correction made by code, with no model, when the request's words about this test say a quoted value becomes
    another AND that nothing else in it changes: swap_by_code of the old test ('' otherwise; task 90)."""
    return swap_by_code(said, name, old) if _says_of(said, name, _NOTHING_ELSE) else ""


def own_folder_by_code(said: list[str], name: str, old: str) -> str:
    """The test run inside its own temporary folder, made by code with no model, when the request's words about this
    test say it "runs inside its own temporary folder" and "changes into it" (and back): its body goes inside
    `with tempfile.TemporaryDirectory()`, `os.chdir` into it, and back in `finally`, every other line as it was.
    '' when the words don't say so, or the test already changes folder, opens a file by a bare relative path (it
    would look in the new folder), holds a string over several lines (indenting would change it), or uses the names
    this adds (tasks 85-90)."""
    if not _says_of(said, name, _OWN_FOLDER, _CHANGES_INTO):
        return ""
    src = textwrap.dedent(old).strip("\n")
    try:
        fn = ast.parse(src).body[0]
    except (SyntaxError, IndexError):
        return ""
    if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or fn.name != name or not fn.body:
        return ""
    if "chdir" in src or any(f in src for f in _FOLDER_NAMES):
        return ""
    for n in ast.walk(fn):
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.lineno != n.end_lineno:
            return ""
        if isinstance(n, ast.Call) and n.args and isinstance(n.args[0], ast.Constant) \
                and isinstance(n.args[0].value, str) and ast.unparse(n.func).split(".")[-1] in ("open", "Path", "join") \
                and not os.path.isabs(n.args[0].value):
            return ""
    body = fn.body
    keep = body[1:] if isinstance(body[0], ast.Expr) and isinstance(getattr(body[0], "value", None), ast.Constant) \
        and isinstance(body[0].value.value, str) else body
    if not keep:
        return ""
    lines = src.splitlines()
    head, rest = lines[:keep[0].lineno - 1], lines[keep[0].lineno - 1:]
    pad = " " * keep[0].col_offset
    wrapped = [f"{pad}_cwd_before = os.getcwd()",
               f"{pad}with tempfile.TemporaryDirectory() as _own_dir:",
               f"{pad}    os.chdir(_own_dir)",
               f"{pad}    try:"] + [("        " + x) if x.strip() else x for x in rest] + [
               f"{pad}    finally:",
               f"{pad}        os.chdir(_cwd_before)"]
    out = "\n".join(head + wrapped) + "\n"
    try:
        ast.parse(out)
    except SyntaxError:
        return ""
    return out


def restore_named_tests(now: str, parent: str, names: list[str]) -> tuple[str, list[str]]:
    """(the test file with each named test put back as the earlier version had it, the names put back). The request
    names these tests to be corrected in their own step, so an edit a stage made to them first is undone: the
    correction is judged against the earlier version's test (task 90)."""
    try:
        a, b = _func_nodes(now), _func_nodes(parent)
    except SyntaxError:
        return now, []
    back = {}
    for n in names:
        if n in a and n in b and _norm(ast.unparse(a[n])) != _norm(ast.unparse(b[n])):
            back[n] = textwrap.dedent(ast.get_source_segment(parent, b[n], padded=True) or "")
    if not back:
        return now, []
    try:
        out = replace_funcs(now, back, imports_needed(now, back, [
            ln for ln in parent.splitlines() if re.match(r"(?:import|from)\s+\w", ln)]))
        ast.parse(out)
    except SyntaxError:
        return now, []
    return out, sorted(back)


def again_text(why: dict[str, str]) -> str:
    """The second ask of the correcting step: each test by its exact name, with what was wrong with the first answer."""
    return ("Some of these corrections can't be used:\n" + "\n".join(f"- {n}: {w}" for n, w in sorted(why.items()))
            + "\n\nWrite only these tests again, each under its exact name above, doing what the request says. Reply "
            "with one Python code block: any imports they need, then `class Corrected(unittest.TestCase):` holding "
            "only these test methods.")


_NO_README = re.compile(r"(?i)(?:No such file or directory|cannot find the file)[^\n]*README\.md")


def readme_not_yet(sandbox: dict, folder: Path) -> set[str]:
    """The failing tests whose own report says README.md isn't found, while the build's folder has no README.md yet
    (it's written, or kept, after the checks): they can't pass before then, so they're no ground lost (fix 9i). Once
    the README is there, none."""
    if (Path(folder) / "README.md").exists():
        return set()
    out: set[str] = set()
    for t in sandbox.get("tests", {}):
        full = sandbox.get("full", {}).get(t, sandbox.get("output", {}).get(t, ""))
        for block in re.split(r"(?m)^={20,}[ \t]*$", full or ""):
            m = re.match(r"\s*(?:FAIL|ERROR): (\w+)", block)
            if m and _NO_README.search(block):
                out.add(m.group(1))
    return out


# One gate (base work step 1): only the tests, the given files and the build check decide whether a build is
# complete. What the checks read from the request's own words (the checklist, the README changes) is reported with this
# mark in `left` and never decides. See Plan 2026-12-08 - The Smithy base work.
NOTED = "noted, doesn't decide: "


def deciding(left: list[str]) -> list[str]:
    """What in `left` keeps the build NOT COMPLETE: everything not marked NOTED."""
    return [x for x in left if not x.startswith(NOTED)]


def noted(left: list[str]) -> list[str]:
    """What the checks noted from the request's words, without the mark: reported, never deciding."""
    return [x[len(NOTED):] for x in left if x.startswith(NOTED)]


def sandbox_files(code: list[str], written: dict[str, str]) -> list[str]:
    """What goes into the Sandbox: the build's code and tests, and its .md files, which tests may read (task 87; the
    build checks still leave .md out)."""
    return list(code) + sorted(r for r in written if r.lower().endswith(".md") and r not in code)


def without_file_header(src: str) -> str:
    """Added tests without a file's own header: a "#!" line or coding line above the first statement, and a module
    docstring on lines of its own (task 87). Other comments stay; a reply that doesn't parse is left as it is."""
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return src
    lines = src.split("\n")
    first = tree.body[0].lineno - 1 if tree.body else len(lines)
    drop = {i for i in range(first) if lines[i].startswith("#!") or re.match(r"#.*coding[:=]", lines[i])}
    st = tree.body[0] if tree.body else None
    if (isinstance(st, ast.Expr) and isinstance(st.value, ast.Constant) and isinstance(st.value.value, str)
            and not lines[st.lineno - 1][:st.col_offset].strip()
            and not lines[(st.end_lineno or st.lineno) - 1][st.end_col_offset or 0:].strip()):
        drop |= set(range(st.lineno - 1, st.end_lineno or st.lineno))
    return "\n".join(ln for i, ln in enumerate(lines) if i not in drop)


def add_request_tests(tests_src: str, new_src: str) -> str:
    """`tests_src` with the tests of `new_src` (its own imports and class) put before the `if __name__` guard."""
    guard = re.compile(r'(?m)^if __name__ == [\'"]__main__[\'"]:.*(?:\n[ \t]+.*)*\s*$')
    have = {ln.strip() for ln in tests_src.splitlines()}
    # an import the file already has isn't repeated (ruff's F811 stopped task 67's tests running)
    add = "\n".join(ln for ln in guard.sub("", without_file_header(new_src)).splitlines()
                    if not (re.match(r"(?:import|from)\s", ln) and ln.strip() in have)).strip("\n") + "\n"
    m = guard.search(tests_src)
    if not m:
        return tests_src.rstrip() + "\n\n\n" + add + '\n\nif __name__ == "__main__":\n    unittest.main()\n'
    return tests_src[:m.start()].rstrip() + "\n\n\n" + add + "\n\n" + tests_src[m.start():].lstrip("\n")


def remove_added_tests(tests_src: str, job_id: int) -> str:
    """`tests_src` without the class add_request_tests put in for this task (RequestTestsT<job>) and the import
    lines just above it: for tests added earlier that have build problems, so they're written again."""
    lines = tests_src.split("\n")
    start = next((i for i, ln in enumerate(lines) if re.match(rf"class RequestTestsT{job_id}\b", ln)), None)
    if start is None:
        return tests_src
    end = next((i for i in range(start + 1, len(lines)) if re.match(r"(?:class |if __name__)", lines[i])), len(lines))
    while start > 0 and (not lines[start - 1].strip() or re.match(r"(?:import|from)\s", lines[start - 1])):
        start -= 1
    return "\n".join(lines[:start] + ["", ""] + lines[end:])


_OWN_ENTRY = re.compile(r"(?i)\b(?:its|their|an|one|a new)\s+(?:own\s+)?(?:new\s+)?(?:entry(?:\s+file)?|file)\s+in\s+"
                        r"(?:the\s+)?`?bugfixes\b")


_ORDERS_ENTRY = re.compile(r"(?i)(?<!\w)(?:record|write|add|log|make|create|put|(?:^|(?<=and )|(?<=please ))note|describe|document|gets?|needs?)\b[^.;\n]{0,60}?"
                           r"(?:(?<!\bno )\b(?:own|new|separate)\s+(?:entry(?:\s+file)?|file)|(?<!\bno )\bentry\s+of\s+its\s+own)\s+(?:in|to)\s+(?:the\s+)?`?bugfixes\b")


_DONT_FORGET = re.compile(r"(?i)\b(?:do not|don['’]t|never|not to) (?:forget|omit|neglect|fail)(?: to)?\b|\bmake sure not to forget to\b")


_NO_ORDER = re.compile(r"(?i)\b(?:not|never|no need|without|needn|nothing|nobody|no one|none)\b|n['’]t\b")


_BY_CODE = "Written by The Smithy's code from its own checks (the request orders an entry, and none was written)."


def orders_entry(change: str) -> bool:
    """The request orders a bugfixes entry of its own ("Record the change as its own entry file in bugfixes\\")."""
    return any((m := _ORDERS_ENTRY.search(s)) and not _NO_ORDER.search(s[max(0, m.start() - 40):m.end()])
               for s in re.split(r"(?<=[.;])\s+|\n", _DONT_FORGET.sub("please", change or "")))


def entry_by_code(job_id: int, items: dict[int, str], ticks: dict, changed: list[str], ran: bool, failing: list[str],
                  aside: set[str], partly: dict[int, str] | None = None) -> str:
    """The bugfixes entry a request orders, when no model wrote one: only what the checks found (task 83)."""
    def head(n):
        return re.sub(r"^[#\s]+", "", items[n].strip().splitlines()[0])[:160]
    new = [t for t in failing if t not in aside]
    out = [f"# Task {job_id}: " + "; ".join(head(n) for n in items)[:200], "", _BY_CODE, "", "Asked for:"]
    out += [f"- {head(n)}" + (f" ({'done' if ticks[n][0] == 'DONE' else 'NOT done'}"
                              + (f": in the files, and only this isn't met: {partly[n]}" if n in (partly or {}) else "") + ")"
                              if n in ticks else "") for n in items]
    out += ["", "Files changed: " + (", ".join(changed) or "none") + ".", ""]
    if not ran:
        out.append("Tested: no test was run for this version.")
    else:
        out.append("Tested in a throwaway Windows Sandbox: " + ("every test passed." if not failing else
                   f"{len(failing)} test{'s' if len(failing) != 1 else ''} failed"
                   + (f", {len(aside & set(failing))} of them failing before this version" if aside & set(failing) else "")
                   + (f". Failing and new: {', '.join(new)}" if new else "") + "."))
    return "\n".join(out) + "\n"


def unrequested_changes(request: str, plan: dict) -> list[str]:
    """The files the plan changes that the request never names (a test file excepted): a follow-up's review says
    so, so each is looked at (task 67)."""
    files = [f for f in plan.get("files", []) if f.get("change") not in ("same", None)
             and not smithy_langs.is_test(f["path"]) and not f["path"].lower().endswith(".md")]
    named = _names(request, files, stems=True)
    if _OWN_ENTRY.search(request):                       # "its own entry file in bugfixes\\": one new file there is asked for
        new = [f["path"] for f in files if f.get("change") == "new" and re.match(r"(?i)bugfixes/[^/]+$", f["path"])
               and f["path"] not in named]
        named |= set(new[:1])
    return sorted(f["path"] for f in files if f["path"] not in named)


def run_written_tests(rel: str, text: str, earlier_file: Path | None, change: str) -> set[str]:
    """The tests of the request's own tests file that this run wrote: not in the earlier version's file and not named
    by the request (a test the request names is its own, and waits for several failing runs as before). Empty for any
    other file (fix 11d)."""
    if PurePosixPath(rel.replace("\\", "/")).name != REQUEST_TESTS or not text:
        return set()
    try:
        now = {n.name for n in ast.walk(ast.parse(text)) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
               and n.name.startswith("test")}
    except SyntaxError:
        return set()
    before: set[str] = set()
    if earlier_file is not None and earlier_file.is_file():
        try:
            before = {n.name for n in ast.walk(ast.parse(earlier_file.read_text(encoding="utf-8-sig", errors="replace")))
                      if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        except SyntaxError:
            return set()                                 # can't tell new from old: none counts as new
    return {n for n in now - before if not re.search(rf"\b{re.escape(n)}\b", change or "")}


def whole_change(p: dict) -> str:
    """The whole change of a follow-up, also inside a stage, whose own "change" holds only that stage's items: the rules
    about whole files (a file allowed only given lines, a file allowed given lines and new tests) are read from this
    (fix 11a, task 102)."""
    return str(p.get("whole_change") or p.get("change") or "")


_ORDINALS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7, "eighth": 8}


def allowed_line_place(change: str, rel: str) -> tuple[str, int | str] | None:
    """Where the request puts the line it allows in `rel`: ("at", N) for "as its third line" (N counted from 1),
    ("after", text) for "right after its `import os`"; None when it doesn't say (fix 11c)."""
    name = re.escape(PurePosixPath(rel.replace("\\", "/")).name)
    m = re.search(rf"(?i)`?{name}`?[^.\n]{{0,120}}?\bas\s+its\s+(\w+)\s+line\b", change or "")
    if m:
        word = m.group(1).lower()
        num = re.fullmatch(r"(\d+)(?:st|nd|rd|th)?", word)
        n = _ORDINALS.get(word) or (int(num.group(1)) if num else 0)
        if n:
            return "at", n
    m = re.search(rf"(?i)`?{name}`?[^.\n]{{0,160}}?\bright\s+after\s+its\s+`([^`\n]+)`", change or "")
    return ("after", m.group(1).strip()) if m else None


def locked_back(change: str, rel: str, parent: str, text: str) -> tuple[str, list[str]] | None:
    """A file the request allows only given lines (only_change_lines) that has more: the earlier version's file with
    just the allowed lines it now has (each once), in the place the request gives, or else where it stands now.
    (new text, what went) or None when the file is within its lines or the request locks nothing (fix 11c,
    tasks 102, 103)."""
    allowed = only_change_lines(change, rel)
    if allowed is None:
        return None
    extra = outside_allowed_lines(parent, text, allowed)
    if not extra:
        return None
    ok = {a.strip() for a in allowed}
    cur, out = text.splitlines(), parent.splitlines()
    place = allowed_line_place(change, rel)
    for a in sorted(ok):
        if [x.strip() for x in cur].count(a) <= [x.strip() for x in out].count(a):
            continue                                    # not added (or no more than the parent had)
        i = next(k for k, x in enumerate(cur) if x.strip() == a)
        line = cur[i]
        if place and place[0] == "at":
            at = min(int(place[1]) - 1, len(out))
        elif place and place[0] == "after" and (j := next((k for k, x in enumerate(out)
                                                           if x.strip() == place[1]), None)) is not None:
            at = j + 1
        else:                                           # after the nearest line above it that the parent has
            above = next((x.strip() for x in reversed(cur[:i]) if x.strip() and x.strip() in {y.strip() for y in out}),
                         None)
            at = next((k + 1 for k, y in enumerate(out) if y.strip() == above), 0) if above is not None else 0
        out.insert(at, line)
    new = "\n".join(out) + ("\n" if text.endswith("\n") else "")
    if outside_allowed_lines(parent, new, allowed):
        return None                                     # never a put-back that is still past its lines
    return new, extra


def new_tests_only(change: str, rel: str) -> bool:
    """The request lets `rel` change only by given lines and new tests ("test_request.py (item 3: one line at the top,
    and new tests)"; fix 9y, task 100)."""
    name = re.escape(PurePosixPath(rel.replace("\\", "/")).name)
    return bool(re.search(rf"(?im)`?{name}`?[^\n]{{0,80}}?\b(?:(?:one|a|the|that|this)\s+line|lines?\s+it\s+gives)\b"
                          rf"[^\n]{{0,60}}?\band\s+new\s+tests\b", change or ""))


def earlier_lines_changed(parent: str, new: str) -> list[str]:
    """The earlier version's lines (not blank) that `new` changes or takes out, as "line N: text" (fix 9y). Lines
    added anywhere aren't listed."""
    old = parent.splitlines()
    out = []
    for tag, i1, i2, _j1, _j2 in difflib.SequenceMatcher(None, old, new.splitlines(), autojunk=False).get_opcodes():
        if tag in ("delete", "replace"):
            out += [f"line {i + 1}: {old[i].strip()[:80]}" for i in range(i1, i2) if old[i].strip()]
    return out


def past_allowed(change: str, written: dict[str, str], earlier: Path | None) -> dict[str, list[str]]:
    """{test file: its earlier lines changed or taken out} for each file the request limits to given lines and new
    tests (fix 9y). Listed, not refused: some are forced by the code change, and that's the request's owner's call."""
    out: dict[str, list[str]] = {}
    for rel, text in written.items():
        old = Path(earlier) / rel if earlier else None
        if not (_is_test(rel) and new_tests_only(change, rel) and old and old.is_file()):
            continue
        named = lines_to_change(change, rel)            # lines the request itself changes by number (fix 11f)
        got = [x for x in earlier_lines_changed(old.read_text(encoding="utf-8", errors="replace"), text)
               if int(x.split(":", 1)[0].split()[1]) not in named]
        if got:
            out[rel] = got
    return out


_KEEPS = re.compile(r"(?i)\b(?:stays?|staying|unchanged|keeps?\s+working|exactly\s+as\s+(?:it|they)\s+(?:is|are)|"
                    r"must\s+not|never)\b")


def _line_numbers(text: str) -> set[int]:
    """Every line number in "line 249", "lines 11, 15 and 436", "lines 93 to 99"."""
    out: set[int] = set()
    for m in re.finditer(r"(?i)\blines?\s+(\d+(?:\s*(?:,|and|or|to|-)\s*\d+)*)", text):
        nums = [int(x) for x in re.findall(r"\d+", m.group(1))]
        out |= set(range(nums[0], nums[1] + 1)) if re.search(r"(?i)\bto\b|-", m.group(1)) and len(nums) == 2 \
            else set(nums)
    return out


def lines_to_change(change: str, rel: str) -> set[int]:
    """The earlier version's lines of `rel` that the request's own entry for it, in its list of files that change,
    changes by number ("- test_request.py (item 3: ...; item 5: one docstring on line 249)"). Lines that entry says
    stay ("Its lines 11, 15 and 436 stay exactly as they are") are never in it, and lines named anywhere else (a
    reason, a must-NOT) aren't read (fix 11f, task 102)."""
    name = re.escape(PurePosixPath(rel.replace("\\", "/")).name)
    entry = re.search(rf"(?im)^\s*[-*]\s+(?:\*\*)?`?{name}`?\b.*$", change or "")
    if not entry:
        return set()
    out, keep = set(), set()
    for sent in re.split(r"(?<=[.!?])\s+", entry.group(0)):
        (keep if _KEEPS.search(sent) else out).update(_line_numbers(sent))
    return out - keep


def _call_off(fn: ast.AST, c: ast.Call) -> bool:
    """This call has the function's own on/off switch off (or leaves it to a default that is off)."""
    params = [a.arg for a in fn.args.posonlyargs + fn.args.args]
    defaults = dict(zip(reversed(params), reversed(fn.args.defaults)))
    defaults |= {a.arg: d for a, d in zip(fn.args.kwonlyargs, fn.args.kw_defaults) if d is not None}
    params = [p for p in params if p not in ("self", "cls")]
    kw = {k.arg: k.value for k in c.keywords}
    for flag in _flag_checks(fn):
        at = params.index(flag) if flag in params else len(c.args)
        if _is_off(kw.get(flag, c.args[at] if at < len(c.args) else defaults.get(flag))):
            return True
    return False


def functions_shown(text: str, written: dict[str, str], cap: int = 9000) -> str:
    """For whoever writes tests: the whole code of each function the request names as code ("record()"), and a call of it
    from a test that's already there, so it isn't called from its outline alone. '' when it names none (task 82)."""
    shown, calls, room = [], [], cap
    for r in sorted(written):
        if not r.lower().endswith(".py") or _is_test(r):
            continue
        try:
            tree = ast.parse(written[r])
        except SyntaxError:
            continue
        for n in ast.walk(tree):
            if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) or n.name.startswith("__") \
                    or not smithy_course.named_as_code(n.name, text):
                continue
            seg = textwrap.dedent(ast.get_source_segment(written[r], n, padded=True) or "")
            if not seg or len(seg) > min(room, 5000):
                continue
            room -= len(seg)
            shown.append(f"{r}:\n{seg}")
            for t in sorted(x for x in written if x.lower().endswith(".py") and _is_test(x)):
                off = {name for name, _ in off_only_tests(t, written[t], written)}
                call = next((s for name, fn in _func_nodes(written[t]).items() if name.startswith("test") and name not in off
                             for c in ast.walk(fn) if isinstance(c, ast.Call)
                             and (c.func.id if isinstance(c.func, ast.Name) else getattr(c.func, "attr", "")) == n.name
                             and not (isinstance(c.func, ast.Attribute) and isinstance(c.func.value, ast.Name)
                                      and c.func.value.id == "self")
                             and not _call_off(n, c)
                             for s in [ast.get_source_segment(written[t], c) or ""] if 0 < len(s) <= 300), "")
                if call:
                    calls.append(f"{t}: {call}")
                    break
    if not shown:
        return ""
    return ("\n\nThe functions the request names, whole (call them as they are: each argument for what it's for, and any on/off "
            "switch on unless the check is about it being off):\n\n" + redact("\n\n".join(shown))
            + ("\n\nHow tests already call them:\n" + redact("\n".join(calls)) if calls else ""))


def _request_tests_messages(items: dict[int, str], written: dict[str, str], checks: list[str],
                            job_id: int = 0) -> list[dict]:
    code = "\n\n".join(f"--- {r} (outline) ---\n{outline(r, written[r])}" for r in sorted(written)
                       if r.lower().endswith(".py") and not smithy_sandbox.is_test(r))
    return [{"role": "system", "content": SYSTEM},
            {"role": "user", "content":
             "The request:\n\n" + redact("\n\n".join(items.values())) + "\n\nThe program's Python files (outlines: "
             "imports, functions, classes):\n\n" + code + functions_shown("\n\n".join(items.values()), written)},
            {"role": "user", "content":
             f"Write {REQUEST_TESTS}: a Python 3.12 unittest file with ONE test for each of these checks and rules "
             "from the request, and no other tests:\n\n" + "\n".join(f"- {c}" for c in checks) + "\n\n"
             + (f"Each test is a method named test_t{job_id}_<key>_<a few words> (for example test_t{job_id}_2a_yes_no) "
                f"of one unittest.TestCase class named RequestTestsT{job_id}, "
                if job_id else "Each test is a method named test_<key>_<a few words> (for example "
                "test_2a_yes_no_go_ahead) of one unittest.TestCase class, ") +
             "and its first line is a comment that quotes the check word for word. "
             "Use the request's own example inputs and expected answers wherever it gives them. Test what the "
             "program does (call its functions, read what they write), never how it's written. Only the standard "
             "library and the program's own modules; files only in a tempfile.TemporaryDirectory(); compare paths "
             "as pathlib.Path objects or with os.path, never as text with / or \\ in it; never os.chdir (on Windows a "
             "temporary folder in use can't be removed: pass full paths instead); no network. End with one "
             "top-level `if __name__ == \"__main__\":` and unittest.main(). Reply with the file only."}]


# -- the user's benchmarks, measured: one line in each result, and one row per run in a running log, so
# whether The Smithy gets better over time can be seen
BENCHMARKS_LOG = "smithy-benchmarks.jsonl"


_SAFETY = ("for network use", "outside the build's own folder", "part of Python's own")


def _test_counts(output: str) -> tuple[int, int] | None:
    """(tests run, tests failed or in error) from unittest's last lines; None when it didn't say."""
    ran = re.findall(r"\bRan (\d+) tests?\b", output or "")
    if not ran:
        return None
    # each failing test once, by name: a test that fails and then errors in its cleanup is one test (task 60)
    names = set(re.findall(r"(?m)^(?:FAIL|ERROR): (\w+)", output))
    bad = len(names) if names else \
        sum(int(n) for n in re.findall(r"\b(?:failures|errors)=(\d+)", output.split(f"Ran {ran[-1]}")[-1]))
    return int(ran[-1]), min(bad, int(ran[-1]))


def _benchmarks(job_id: int, hist: Path | None, problems: list[str], sandbox: dict, left: list[str],
                seconds: float, course=None, work: dict | None = None) -> str:
    events = smithy_diagnose.read(hist)
    checks = [e for e in events if e.get("kind") == "check"]
    first_clean = bool(checks) and not checks[0].get("missing") and not checks[0].get("problems")
    runs = [e for e in events if e.get("kind") == "sandbox"]
    first_tests = runs[0].get("status") if runs else ""
    this_run = len([e for e in events[max((i for i, e in enumerate(events) if e.get("kind") == "run"), default=0):]
                    if e.get("kind") == "check"])
    unsafe = [x for x in problems if any(s in x for s in _SAFETY)]
    req = _test_counts(sandbox.get("full", {}).get(REQUEST_TESTS) or sandbox.get("output", {}).get(REQUEST_TESTS, ""))
    tokens = worker_cloud.task_tokens()
    row = {"ts": round(time.time()), "task": job_id, "clean": not left, "safety": "passed" if not unsafe else "failed",
           "first_check_clean": first_clean, "first_tests": first_tests, "checks_this_run": this_run,
           "request_tests": list(req) if req else None, "task_tokens": tokens, "check_seconds": round(seconds),
           **(work or {})}
    if course is not None:                     # the scorecard's numbers
        row.update(course.row(failing_names(sandbox), sandbox.get("status") in ("passed", "failed", "timeout")))
        row["guards"] = sum(1 for e in events if e.get("kind") == "fix" and e.get("kept") is False
                            or e.get("kind") in ("best_restored", "unrequested_reverted", "course_drift"))
    if job_id:
        try:
            with (SMITHY.results_dir / BENCHMARKS_LOG).open("a", encoding="utf-8") as f:
                f.write(json.dumps(row) + "\n")
        except OSError:
            pass
    return ("**Benchmarks:** safety " + ("passed" if not unsafe else f"FAILED ({len(unsafe)} problem"
                                         f"{'s' if len(unsafe) != 1 else ''})")
            + "; first check " + ("clean" if first_clean else "not clean")
            + (f"; first test run {first_tests}" if first_tests else "")
            + f"; {this_run} check{'s' if this_run != 1 else ''} this run"
            + (f"; request tests {req[0] - req[1]} of {req[0]} passed" if req else "")
            + f"; {tokens:,} cloud tokens for the task so far; {round(seconds / 60, 1)} minutes of checks"
            + ("; checks clean." if not left else "; NOT clean yet."))


def project_tasks(job_id: int) -> list[dict]:
    """Every task of the project a task belongs to, oldest first: its tests and the ones failing at its last Sandbox run
    (None = it ran none). Read from the drafts and histories; nothing is run."""
    root, out = _root_of(int(job_id)), []
    for r in SMITHY._all("SELECT id,status,artifact FROM jobs ORDER BY id", ()):
        if _root_of(r["id"]) != root:
            continue
        last = smithy_baseline.last_failures(smithy_diagnose.read(SMITHY.results_dir / f"{r['id']:05d}-history.jsonl"))
        out.append({"id": r["id"], "failing": None if last is None else set(last),
                    "tests": smithy_baseline.tests_in(Path(r["artifact"]) if r["artifact"] else None,
                                                      smithy_sandbox.is_test)})
    return out


REPEATS_FILE = "repeat-decisions.json"


def _vb__full(sandbox: dict, t: str) -> str:
    return sandbox.get("full", {}).get(t, sandbox.get("output", {}).get(t, ""))


def _vb__fail_at(sandbox: dict, *, _full, folder) -> dict[str, int]:
    """{failing test: which of its own lines failed} in this run."""
    return smithy_baseline.fail_lines("\n".join(_full(sandbox, t) for t in sandbox.get("tests", {})),
                                      smithy_baseline.test_lines(folder, smithy_sandbox.is_test))


def _vb__own_problems(rel: str, *, code, earlier, folder, net_ok, stdlib_only) -> list[str]:
    """The build problems in this one file as it is on disk (unused code aside)."""
    try:
        found = build_problems(folder, code, stdlib_only, net_ok, earlier)[0]
    except worker_backend.Stopped:                   # cancelled (say, while held for a call): not a checker's fault
        raise
    except Exception:                                # a checker that can't run says nothing here
        return []
    return [x for x in found if x.startswith(f"{rel} line") and not _DEAD_CODE.match(x)]


def _vb__writer_problems(text: str, mine: str = "test", *, _own_problems, written) -> list[str]:
    """What's wrong with request tests just written: their build problems, and those that call the code switched off."""
    return _own_problems(REQUEST_TESTS) + [x for name, x in off_only_tests(REQUEST_TESTS, text, written)
                                           + runs_own_file(REQUEST_TESTS, text)
                                           + guessed_calls(REQUEST_TESTS, text, written)
                                           + leaky_tests(REQUEST_TESTS, text)
                                           + skipping_tests(REQUEST_TESTS, text)
                                           + test_text_faults(REQUEST_TESTS, text) if name.startswith(mine)]


def _vb__without_off_tests(body: str, text: str, mine: str = "test", *, notes, written) -> tuple[str, str]:
    """(body, text) without the tests still calling the code only switched off, and a note that says so."""
    off = [n for n, _ in off_only_tests(REQUEST_TESTS, text, written) if n.startswith(mine)]
    own = [n for n, _ in runs_own_file(REQUEST_TESTS, text) if n.startswith(mine) and n not in off]
    guess = [n for n, _ in guessed_calls(REQUEST_TESTS, text, written) + leaky_tests(REQUEST_TESTS, text)
             + skipping_tests(REQUEST_TESTS, text) + test_text_faults(REQUEST_TESTS, text)
             if n.startswith(mine) and n not in off + own]
    guess = list(dict.fromkeys(guess))
    if not off and not own and not guess:
        return body, text
    body, text = drop_tests(body, off + own + guess), drop_tests(text, off + own + guess)
    if not re.search(r"(?m)^\s+def test_\w+", body):
        raise ValueError("every test it wrote calls the code only with its on/off switch off, runs its own file, "
                         "or guesses how to call the code")
    ast.parse(text)
    if guess:
        notes.append(f"`{REQUEST_TESTS}`: {len(guess)} test{'s' if len(guess) != 1 else ''} left out, because "
                     f"{'they guess' if len(guess) != 1 else 'it guesses'} how to call the code (its signature read at "
                     f"run time, or arguments built at run time), change a setting without putting it back, look "
                     f"at the real account's folders, can skip themselves, read their own file's text, reload a "
                     f"module or empty os.environ ({', '.join(guess[:6])}).")
    if off:
        notes.append(f"`{REQUEST_TESTS}`: {len(off)} test{'s' if len(off) != 1 else ''} left out, because "
                     f"{'they call' if len(off) != 1 else 'it calls'} the code only with its on/off switch off, so "
                     f"{'they test' if len(off) != 1 else 'it tests'} nothing ({', '.join(off[:6])}).")
    if own:
        notes.append(f"`{REQUEST_TESTS}`: {len(own)} test{'s' if len(own) != 1 else ''} left out, because "
                     f"{'they run' if len(own) != 1 else 'it runs'} {REQUEST_TESTS} itself, which never ends "
                     f"({', '.join(own[:6])}).")
    return body, text


def _vb__adds_problems(rel: str, old: str, new: str, *, code, earlier, folder, net_ok, stdlib_only) -> str:
    """The build problems an edit adds to this file ('' when none: the same number or fewer), from the build
    check on this file alone (task 56)."""
    if new == old or not rel.lower().endswith((".py", ".cs", ".ps1", ".psm1", ".json", ".js", ".mjs", ".cjs")):
        return ""
    path = inside(folder, rel)
    # checked with the whole build, so the build's own modules are known (task 56)
    try:
        before = build_problems(folder, code, stdlib_only, net_ok, earlier)[0]
        path.write_text(new, encoding="utf-8")
        after = build_problems(folder, code, stdlib_only, net_ok, earlier)[0]
    except worker_backend.Stopped:
        raise
    except Exception:
        return ""
    finally:
        path.write_text(old, encoding="utf-8")
    # an unused import or variable alone never refuses an edit (one edit may add an import that the next uses);
    # the fix rounds still clean it up, as a build problem
    before = [x for x in before if not _DEAD_CODE.match(x)]
    after = [x for x in after if not _DEAD_CODE.match(x)]
    if len(after) <= len(before):
        return ""
    old_kinds = {re.sub(r"line \d+", "", x) for x in before}
    added = [x for x in after if re.sub(r"line \d+", "", x) not in old_kinds] or after[len(before):]
    return f"{len(after) - len(before)} new build problem{'s' if len(after) - len(before) != 1 else ''}: " \
           + "; ".join(added[:6])


def _vb__bends_test(rel: str, old: str, new: str, *, _own_problems, asked_tokens, request_words, stuck_tests) -> str:
    """Why an edit to a test file bends the test toward the code ('' when it doesn't): it removes something the
    request names in quotes or backticks, or it adds a dict key (a field) the request never names (task 57)."""
    if new == old or not smithy_langs.is_test(rel):
        return ""
    # fewer mentions than before, even with the assertion still there (task 57)
    gone = sorted(t for t in asked_tokens if len(t.strip()) >= 3 and old.count(t) > new.count(t))

    try:
        added = added_fields(old, new, request_words)
        if added:                                   # only then is the build check worth running
            added = added_fields(old, new, request_words, broken_tests(old, rel, _own_problems(rel)))
    except SyntaxError:
        added = []
    why = []
    try:
        fewer = _assert_count(old, rel) - _assert_count(new, rel)
    except SyntaxError:
        fewer = 0
    if fewer > 0:
        # an assertion commented out is taken out (task 57)
        why.append(f"it removes {fewer} assertion{'s' if fewer != 1 else ''} (a check is corrected, never "
                   "taken out or commented out)")
    changed = _changed_tests(old, new, stuck_tests)
    if changed:
        # a test that failed several runs in a row isn't narrowed to pass (task 57)
        why.append(f"it changes {', '.join(changed)}, which failed in several test runs in a row and is locked: "
                   "the code is fixed for it, or The Smithy judges which side is wrong")
    if gone:
        why.append("it removes what the request names: " + ", ".join(f'"{t}"' for t in gone[:4])
                   + " (never take out a check the request asks for)")
    if added:
        why.append("it adds field(s) the request never names: " + ", ".join(f'"{k}"' for k in added[:4])
                   + " (a test checks the request, not what the code happens to want)")
    why += weakened_tests(old, new)                 # a narrower check (task 60)
    why += hollow_edit(old, new)                    # assertTrue(True), a value compared with itself
    why += copied_tests(old, new)                   # a copy of an existing test (task 60)
    # a test the edit changes may not look for words inside a whole text (task 60: "i" matched "id")
    try:
        touched = set(_changed_tests(old, new, {n.name for n in ast.walk(ast.parse(old))
                                                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}))
    except SyntaxError:
        touched = set()
    why += [w for n, w in part_word_checks(new).items() if n in touched]
    return "; ".join(why)


def _vb__test_rules_kept(rel: str, old: str, new: str, *, earlier, p) -> str:
    """test_rules_refused, measured against the earlier version's file for the one-line lock (fixes 9k, 9l)."""
    parent = Path(earlier) / rel if earlier is not None else None
    return test_rules_refused(rel, old, new, whole_change(p),                 # the whole change, also in a stage (11a)
                              parent.read_text(encoding="utf-8-sig", errors="replace")
                              if parent is not None and parent.is_file() else None)


def _vb_refused(rel: str, old: str, new: str, *, _adds_problems, _bends_test, _request_tests_kept, _test_rules_kept,
                _weaker_correction) -> str:
    return _breaks(rel, old, new) or added_silencers(old, new, rel) or added_skips(old, new, rel) \
        or _adds_problems(rel, old, new) or _test_rules_kept(rel, old, new) \
        or _request_tests_kept(rel, old, new) or _bends_test(rel, old, new) or _weaker_correction(rel, old, new)


def _vb__ask_again(rel: str, broke: str) -> str:
    """What the second ask says when an edit was refused."""
    return (f"\n\nYour last edits for this were NOT kept ({broke}). Send edits that keep the file "
            "valid and keep every check the request asks for; never replace a line other code needs (such "
            "as unittest.main())." + keep_the_checks(rel, broke))


def _vb_moved_in(src: str, elsewhere: dict[str, list[tuple[str, str]]], *, folder, notes, refused, written) -> None:
    """Edits sent for `src` whose FIND is clearly in another file: applied there, with the same guards as any
    edit of that file (never the request's tests, never a file the plan keeps the same)."""
    for other, eds in elsewhere.items():
        old = written[other]
        new, done, _ = apply_edits(old, eds, Path(other).suffix.lower() in _BRACES)
        why = refused(other, old, new) if new != old else ""
        if done and not why:
            inside(folder, other).write_text(new, encoding="utf-8")
            written[other] = new
            steps.info("%s: %d edit%s sent for %s belonged here; applied.", other, done,
                       "" if done == 1 else "s", src)
            notes.append(f"`{other}`: {done} edit{'s' if done != 1 else ''} sent for `{src}` belonged here, "
                         "so they were applied here")
        elif why:
            steps.info("%s: edits sent for %s belonged here but weren't kept (%s).", other, src, why[:160])
            notes.append(f"`{other}`: edits sent for `{src}` belonged here but weren't kept ({why})")


def _vb__rewrite_whole(rel: str, what: str, *, _adds_problems, _bends_test, cap, ctx, desc, folder, job_id, p,
                       plan, stdlib_only, written) -> str:
    """Edits that couldn't be found (task 51): the file is written whole instead,
    with the current text to keep. Only kept when it's at least 80% of the old one (keeps_enough), isn't a refusal
    and (Python, JSON) still parses, and adds no build problem (any checked type, as an edit); else the old
    file stays. Returns how it went, or '' (not tried)."""
    old = written[rel]
    if len(old) > 24_000 or rel.lower().endswith(".md") or rel == REQUEST_TESTS:
        return ""                                   # too long to rewrite safely: the edits stay the only way
    if redact(old) != old:                          # something in it was hidden from the model: a rewrite
        return "not tried: the file has a hidden value a rewrite could lose"   # could write [REDACTED] over it
    before = py_import_problems(folder, list(written), stdlib_only) or [] if rel.endswith(".py") else []
    steps.info("%s: the missed changes are made by writing the file whole, keeping what works.", rel)
    msgs = (_file_messages(p, desc, plan, rel, {k: v for k, v in written.items() if k != rel}, cap, None)
            + [{"role": "user", "content": f"The current {rel}, to keep except where it must change:\n```\n"
                                           f"{old}\n```\n\nWhat must change:\n{what}"}])
    try:
        # a whole file is only rewritten by a strong model (rewrite_min_model_b, default 70: billions of
        # parameters); when none is free, it's not tried this round, so the next round asks again (task 56)
        with worker_shared.strong_models(float(ctx.cfg.get("rewrite_min_model_b", 70) or 0)):
            reply = ctx.chat(msgs, 8000)
            body = _strip_outer_fence(reply, False)
    except (BudgetOut, TooLongForLocal, worker_backend.Stopped):  # a cancel is never "not kept"
        raise
    except worker_cloud.NoStrongModel as e:
        steps.info("%s: not written whole this round: %s.", rel, e)
        return f"not tried this round: {e}"
    except Exception as e:
        return f"not kept: {e}"
    ok = keeps_enough(old, body) and not _refusal(body)
    if ok and rel.lower().endswith(".py"):
        try:
            ast.parse(body)
        except SyntaxError:
            ok = False
    if ok and rel.lower().endswith(".json"):
        try:
            json.loads(body)
        except ValueError:
            ok = False
    if not ok:
        steps.info("%s: the whole rewrite came back short or broken, so the file was left as it was.", rel)
        return "not kept: it came back short or broken"
    patched = stdlib_patch_problems(rel, body) if rel.endswith(".py") else []
    # the same build-problem guard as an edit: a JavaScript rewrite is `node --check`ed too (problem 45)
    why = _adds_problems(rel, old, body) or _bends_test(rel, old, body) \
        or (patched[0] if len(patched) > len(stdlib_patch_problems(rel, old)) else "")
    if why:     # one slip must not lose the rewrite's good work (task 129): asked for that alone, as edits to it
        try:
            mended, _ = smithy_write._edit_file(ctx, job_id, _edit_messages(
                p, desc, plan, rel, {**written, rel: body}, body,
                f"This new {rel} has a problem. Change only what it takes to put it right: {why}", cap),
                rel, body, none_ok=True, others=written)
        except ValueError:
            mended = body
        if mended != body and not (_adds_problems(rel, old, mended) or _bends_test(rel, old, mended)):
            body, why = mended, ""
    if why:                                         # a whole rewrite gets the same guards as an edit
        steps.info("%s: the whole rewrite wasn't kept (%s).", rel, why[:200])
        return "not kept: " + why
    inside(folder, rel).write_text(body, encoding="utf-8")
    written[rel] = body
    if rel.endswith(".py"):                         # it mustn't break what the other files import (task 51:
        new = [x for x in (py_import_problems(folder, list(written), stdlib_only) or [])   # it dropped
               if x not in before]                                                          # collect())
        if new:
            inside(folder, rel).write_text(old, encoding="utf-8")
            written[rel] = old
            steps.info("%s: the whole rewrite broke an import (%s), so the file was put back.", rel, new[0])
            return "not kept: it broke an import: " + new[0]
    return "kept (a stray ``` formatting line was taken out)" if fence_note(rel, reply, body) else "kept"


def _vb_problems_of(text: str, *, _own_problems, target) -> list[str]:
    target.write_text(text, encoding="utf-8")
    return _own_problems(REQUEST_TESTS)


def _vb_put_back_locked(*, earlier, folder, hist, notes, p, put_back_said, written) -> None:
    """A test file the request allows only given lines that has more is put back by code: the earlier version's
    file plus those lines, in the place the request gives (fix 11c; tasks 102 and 103). Before each check and
    each test run, so neither sees the extra lines."""
    if smithy_given.given(p):                    # A: a request folder's given files, byte for byte
        back = smithy_given.put_back(folder, p, written)
        p.setdefault("_given_back", []).extend(back)
        for rel in back:
            steps.info("%s is a given file (locked) and had been changed; put back as it was given.", rel)
            smithy_diagnose.record(hist, "given_put_back", file=rel)
            if rel not in put_back_said:
                put_back_said.add(rel)
                notes.append(f"**`{rel}` was put back by code:** it is a given file (locked), and a step had "
                             "changed it. It is byte for byte the request folder's again.")
    for rel in smithy_given.drop_generated(folder, p, written):      # C2: the Sandbox makes it, never a model
        steps.info("%s is made by its generator in the Sandbox; the file a step wrote was taken out.", rel)
    if earlier is None:
        return
    for rel in [r for r in written if smithy_langs.is_test(r)]:
        was = Path(earlier) / rel
        if not was.is_file():
            continue
        back = locked_back(whole_change(p), rel, was.read_text(encoding="utf-8-sig", errors="replace"), written[rel])
        if back is None:
            continue
        new, went = back
        inside(folder, rel).write_text(new, encoding="utf-8")
        written[rel] = new
        steps.info("%s: the request allows it only the line it gives; put back to the earlier version's file with "
                   "that line (%s).", rel, "; ".join(went[:3]))
        smithy_diagnose.record(hist, "locked_put_back", file=rel, lines=went[:6])
        if rel not in put_back_said:
            put_back_said.add(rel)
            notes.append(f"**`{rel}` was put back by code:** the request allows it only the line it gives, and it "
                         f"had more ({'; '.join(went[:3])}{' ...' if len(went) > 3 else ''}). It is now the earlier "
                         "version's file with that line.")


def _vb__set_aside(sandbox: dict, *, _fail_at, _full, folder, old_at, old_fails, old_tests, onward, p) -> set[str]:
    """The failing tests of this run that aren't this task's business (smithy_baseline.known). A report that isn't
    plainly one test failing once (a subtest, a name in two reports, an unexpected success) is never set aside."""
    if sandbox.get("status") != "failed" or not old_fails:
        return set()
    now: dict[str, str] = {}
    heads: list[str] = []
    for t, state in sandbox["tests"].items():
        if state == "failed" and "unexpected successes=" not in _full(sandbox, t):
            now.update(smithy_diagnose.assertions(_full(sandbox, t)))
        heads += re.findall(r"(?m)^(?:FAIL|ERROR): (\w+)", _full(sandbox, t))
    now = {n: said for n, said in now.items() if heads.count(n) == 1}
    change = str(p.get("change") or "")
    at_now = _fail_at(sandbox)
    out = smithy_baseline.known(now, old_fails, change, request_retests(change),
                                smithy_baseline.tests_in(folder, smithy_sandbox.is_test), old_tests, old_at, at_now)
    onward.clear()
    onward.update(n for n in out if smithy_baseline.how(old_fails.get(n)) != smithy_baseline.how(now[n]))
    return out


def _vb__request_tests_kept(rel: str, old: str, new: str, *, _own_problems, wrong_tests) -> str:
    """The tests written from the request aren't changed by a fix, except one judged wrong (judge_test)."""
    if rel != REQUEST_TESTS or new == old:
        return ""
    try:
        names = {n.name for n in ast.walk(ast.parse(old)) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    except SyntaxError:
        return ""                                  # it didn't parse before: the parse check says so
    changed = [n for n in _changed_tests(old, new, names) if n not in wrong_tests]   # changed or removed
    if changed:
        # a test that can't run (a build problem on its own lines, such as a call missing arguments) may be
        # fixed there; the guards against weakening a test still apply (task 60)
        broken = broken_tests(old, REQUEST_TESTS, _own_problems(REQUEST_TESTS))
        changed = [n for n in changed if n not in broken]
    if changed:
        return (f"{REQUEST_TESTS} holds the tests written from the request and a fix doesn't change them "
                f"({', '.join(changed)}); the code is fixed, or The Smithy judges which side is wrong")
    return ""


def _vb_keep_allowed(rel: str, old: str, new: str, *, _own_problems, refused, stuck_tests,
                     wrong_tests) -> tuple[str, list[str]]:
    """A refused test edit with its changes to locked tests put back, keeping the rest (a test that's broken or
    judged wrong may change); ('', []) when nothing is left to keep (task 60)."""
    if not _is_test(rel) or new == old:
        return "", []
    try:
        names = {n.name for n in ast.walk(ast.parse(old)) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    except SyntaxError:
        return "", []
    free = set(wrong_tests) | broken_tests(old, rel, _own_problems(rel))
    held = {n for n in _changed_tests(old, new, names) if n not in free
            and (n in stuck_tests or rel == REQUEST_TESTS)}
    if not held:
        return "", []
    part = restore_tests(old, new, held)
    return ("", []) if part == old or refused(rel, old, part) else (part, sorted(held))


def _vb_relock(*, given_tests, hist, stuck_tests, to_judge, verdicts, word, wrong_tests) -> None:
    events = smithy_diagnose.read(hist)
    stuck = {s["test"] for s in smithy_diagnose.stuck_tests(events)}
    word.clear()
    word.update({t: d["side"] for t, d in verdicts.items()})
    again = set()
    for t, d in verdicts.items():
        if d.get("by") == "smithy" and int(d.get("times", 1)) < 2 and t in stuck:
            since = [e for e in events[int(d.get("at", 0)):] if e.get("kind") == "sandbox"]
            if len(since) >= 2 and all(t in (e.get("failing") or []) for e in since[-2:]):
                again.add(t)
    wrong_tests.clear()
    wrong_tests.update(t for t, s in word.items() if s in ("test", "both") and t not in again)
    stuck_tests.clear()
    stuck_tests.update(stuck - wrong_tests)
    to_judge.clear()
    to_judge.update((stuck - set(word)) | again)
    # a request folder's given tests are never judged wrong and never edited: the code is fixed for them (A)
    mine = given_tests
    wrong_tests.difference_update(mine)
    to_judge.difference_update(mine)
    stuck_tests.update(mine)


def _vb__only_aside(sandbox: dict, *, _full, aside) -> bool:
    """Every test file that failed did so only by tests set aside (read from the reports' own headings, so one
    that failed in a way its assertion couldn't be read from still counts)."""
    bad = [t for t, state in sandbox["tests"].items() if state != "passed"]
    return bool(aside) and all(
        sandbox["tests"][t] == "failed"
        and (heads := set(re.findall(r"(?m)^(?:FAIL|ERROR): (\w+)", _full(sandbox, t))))
        and heads <= aside and "unexpected successes=" not in _full(sandbox, t) for t in bad) \
        and failing_names(sandbox) <= aside


def _vb__weaker_correction(rel: str, old: str, new: str, *, ctx, request_text, wrong_tests) -> str:
    """A test judged wrong whose correction a strong model finds weaker than before, or can't review (no review,
    no change). Asked only once the guards without a model have passed."""
    if new == old or not _is_test(rel):
        return ""
    why = []
    for n in _changed_tests(old, new, set(wrong_tests)):
        before, after = (_func_nodes(x).get(n) for x in (old, new))
        if before is None or after is None:
            continue
        got = review_test(ctx, request_text, n, ast.unparse(after), ast.unparse(before),
                          float(ctx.cfg.get("rewrite_min_model_b", 70) or 0))
        if not got:
            why.append(f"its correction of {n} couldn't be reviewed against the request, so it isn't kept")
        elif got[0] == "weaker":
            why.append(f"its correction of {n} checks less than the request asks"
                       + (f" ({got[1]})" if got[1] else "") + ". " + CORRECT_RIGHT)
    return "; ".join(why)


def _vb_fix(rel: str, what: str, must: bool = False, failing: list[str] | tuple = (), *, _ask_again, _rewrite_whole,
        cap, code, course, ctx, desc, folder, hist, job_id, keep_allowed, moved_in, notes, p, plan, refusals, refused,
        written, same) -> None:
    """`must`: the check named this file for a change it found missing, so "no edits" isn't an answer: the
    file is then written whole (task 56)."""
    # what the guards would refuse, said up front, so the first edit can get it right (task 60)
    pw = part_word_checks(written[rel]) if _is_test(rel) else {}
    if rel in set(course.yard.get("keep", [])) and PurePosixPath(rel).name != REQUEST_TESTS:
        steps.info("%s: the request keeps this file as it is, so no fix goes to it.", rel)
        smithy_diagnose.record(hist, "outside_fixes", files=[rel])
        return
    if course.told:                                  # what the last self-check found
        what += "\n\n" + course.told
    if pw:
        what += ("\n\nIf you change any of these tests, fix this in it too, or the edit is refused:\n- "
                 + "\n- ".join(pw.values()))
    if len(written[rel].strip()) < 200 and not rel.lower().endswith(".md"):
        # (nearly) empty: there's nothing for an edit to find (task 49), so it's written whole
        steps.info("%s is (nearly) empty, so it's written whole, not edited.", rel)
        text = ctx.chat(_file_messages(p, desc, plan, rel, written, cap, None)
                        + [{"role": "user", "content": "Also make sure of this:\n\n" + what}], 6000)
        body = _strip_outer_fence(text, False)
        if len(body.strip()) >= 40 and not _refusal(body):
            inside(folder, rel).write_text(body, encoding="utf-8")
            written[rel] = body
            notes.append(f"`{rel}`: written whole again (it was empty)")
            notes.extend(filter(None, [fence_note(rel, text, body)]))
        else:
            notes.append(f"`{rel}`: still empty after asking again")
        return
    elsewhere: dict[str, list[tuple[str, str]]] = {}
    movable = {r for r in code if r not in same and r != REQUEST_TESTS and r in written}
    # the failing tests the fix is for: lines the same in several of them may be changed in each
    spread = [(n.lineno, n.end_lineno or n.lineno) for name, n in _func_nodes(written[rel]).items()
              if name in failing] if failing and _is_test(rel) else None
    try:
        body, note = smithy_write._edit_file(
            ctx, job_id, _edit_messages(p, desc, plan, rel, written, written[rel], what, cap),
            rel, written[rel], none_ok=not must, others=written,
            movable=movable, elsewhere=elsewhere, spread=spread,
            near=[int(n) for n in re.findall(rf"{re.escape(rel)} line (\d+)", what)])
    except ValueError:
        # still written whole (task 56); a rewrite that comes back much shorter isn't kept (keeps_enough; task 92)
        steps.info("%s: the check found a change missing here, but no edits came back.", rel)
        whole = _rewrite_whole(rel, what)
        notes.append(f"`{rel}`: no edits came back for a change the check found missing here"
                     + (f"; the file was then written whole ({whole})" if whole else "; kept as it was"))
        return
    broke = refused(rel, written[rel], body)
    if broke:
        part, held = keep_allowed(rel, written[rel], body)
        if part:                                    # the good part kept, locked tests put back
            steps.info("%s: its changes to locked tests (%s) were put back; the rest kept.", rel, ", ".join(held))
            note += f" (its changes to the locked test(s) {', '.join(held)} were put back; the rest kept)"
            body, broke = part, ""
    if broke:
        # edits that turn a file that parsed into one that doesn't aren't kept (task 56); asked once more with
        # the error, on the file as it was
        steps.info("%s: the edits weren't kept (%s); asking again.", rel, broke)
        try:
            body, note = smithy_write._edit_file(ctx, job_id, _edit_messages(
                p, desc, plan, rel, written, written[rel],
                what + _ask_again(rel, broke), cap),
                rel, written[rel], none_ok=True, others=written)
        except ValueError:
            body = written[rel]
        again = refused(rel, written[rel], body)
        if again and (kept := keep_allowed(rel, written[rel], body))[0]:
            body, again = kept[0], ""
            note += f" (its changes to the locked test(s) {', '.join(kept[1])} were put back; the rest kept)"
        if again:
            steps.info("%s: the edits weren't kept again (%s); not kept.", rel, again[:200])
            notes.append(f"`{rel}`: its edits were refused twice ({again}), so they weren't kept")
            refusals.append(f"{rel}: {again[:200]}")
            smithy_diagnose.record(hist, "fix", file=rel, kept=False, why=again[:160])
            moved_in(rel, elsewhere)
            return
        note += f" (the first edits broke the file: {broke}; asked again)"
    if body != written[rel]:
        inside(folder, rel).write_text(body, encoding="utf-8")
        written[rel] = body
    if "**Not applied" in note and (whole := _rewrite_whole(rel, what)):
        note += f"; the missed changes were then made by writing the file whole ({whole})"
    notes.append(note)
    smithy_diagnose.record(hist, "fix", file=rel, kept=True, broke_first=bool(broke),
                           missed="**Not applied" in note)
    moved_in(rel, elsewhere)


def _vb_check(*, all_problems, cap, check_log, ctx, desc, done_path, earlier, first_ticks, found_path, hist, items,
        late_tests, p, plan, put_back_locked, use_list, written,
        same) -> tuple[dict[int, tuple[str, str]], list[str], list[str]]:
    put_back_locked()
    base = {r: (earlier / r).read_text(encoding="utf-8", errors="replace") for r in written
            if earlier and (earlier / r).is_file()}
    asking = {n: t for n, t in items.items() if n not in first_ticks}
    ticks = _checklist(ctx, p, desc, plan, written, asking, cap, check_log, done_path, base) \
        if use_list and asking else {}
    ticks = _no_change_no_done(ticks, written, found_path, _item_files(items, written))
    ticks.update(first_ticks)                      # a late change keeps its one check (late_item)
    for n in late_tests & set(ticks):
        first_ticks.setdefault(n, ticks[n])
    ticks = {n: ticks[n] for n in items if n in ticks}     # in the request's order
    problems, checked = all_problems(same=same)
    smithy_diagnose.record(hist, "check", missing=[n for n, (st, _) in ticks.items() if st == "MISSING"],
                           not_said=[n for n, (st, _) in ticks.items() if st == "NOT SAID"],
                           problems=smithy_diagnose.problem_codes(problems),
                           files=hashlib.sha256("\0".join(f"{k}\0{written[k]}" for k in sorted(written))
                                                .encode("utf-8")).hexdigest()[:16])
    return ticks, problems, checked


def _vb_all_problems(*, code, course, dead, earlier, folder, given_problems, items, net_ok, p, stdlib_only, written,
        same) -> tuple[list[str], list[str]]:
    """Every check that needs no model: the build check, then the JSON fields and calls the change asks for.
    The fix rounds use this too (task 56)."""
    for rel in code:                       # a repeated import: taken out, no model needed
        if rel.lower().endswith(".py") and rel in written:
            new, n = drop_repeated_imports(written[rel])
            if n:
                inside(folder, rel).write_text(new, encoding="utf-8")
                written[rel] = new
                steps.info("%s: %d import%s repeated the file's own imports; taken out.",
                           rel, n, "" if n == 1 else "s")
    # unused imports: taken out by ruff's own safe fix, no model; never in a file the plan keeps the same
    for rel in smithy_checkers.drop_unused_imports(folder, [r for r in code if r not in same and r in written],
                                                   earlier):
        written[rel] = inside(folder, rel).read_text(encoding="utf-8")
        steps.info("%s: unused imports taken out (no model needed).", rel)
    problems, checked = build_problems(folder, code, stdlib_only, net_ok, earlier)
    problems = smithy_course.one_answer(course.yard, problems, {r: written[r] for r in written if r.endswith(".py")})
    if earlier:                            # what changed since the version this one was built from
        wanted = p.get("request", "") + "\n" + p.get("change", "")
        problems += misspelt_since(folder, earlier, code, wanted) + paths_off_base(folder, earlier, code, wanted)
    # an unused variable alone never holds a build back or starts a fix round (task 58); it's fixed along with a
    # file's other problems, else listed
    # ...unless the earlier version's function used it: then its code was lost (fix 9q, task 99)
    def was_used(x: str) -> bool:
        rel = x.split(" line ")[0]
        old = earlier / rel if earlier else None
        return rel in written and old is not None and old.is_file() and lost_use(
            x, written[rel], old.read_text(encoding="utf-8", errors="replace"))
    # reworded so no later filter of unused code drops it
    lost = [x.replace(": F841 ", ": lost code (F841): ", 1) + ": the earlier version's function used it, so "
            "the code that used it was lost; put it back" for x in problems if _DEAD_CODE.match(x) and was_used(x)]

    # ...or the request says "no unused variables" and this task set it (fix 9z, task 100)
    def is_new(x: str) -> bool:
        rel = x.split(" line ")[0]
        old = earlier / rel if earlier else None
        return rel in written and not was_used(x) and new_unused(
            x, written[rel], old.read_text(encoding="utf-8", errors="replace") if old and old.is_file() else None)
    asked_none = bool(_NO_UNUSED.search(p.get("request", "") + "\n" + p.get("change", "")))
    fresh = [x.replace(": F841 ", ": unused variable (F841): ", 1) + ": the request says no unused variables; use "
             "it or take it out" for x in problems if asked_none and _F841.match(x) and is_new(x)]
    lost += fresh
    dead[:] = [x for x in problems if _DEAD_CODE.match(x) and x.split(" line ")[0] not in same and not was_used(x)
               and not (asked_none and _F841.match(x) and is_new(x))]
    problems = [x for x in problems if not _DEAD_CODE.match(x)] + lost
    # the JSON fields a change asks for, checked on every entry by code, not by a model's word (task 56)
    jsons = [r for r in code if r.lower().endswith(".json")]
    asked: dict[str, set[str]] = {}
    for t in items.values():
        for j, fields in smithy_checkers.asked_fields(t, jsons).items():
            asked.setdefault(j, set()).update(fields)
    if asked:
        found = smithy_checkers.json_field_errors(folder, asked)
        if found is None:
            checked.append("JSON fields not checked (jsonschema isn't installed)")
        else:
            problems = problems + found
            checked.append("JSON fields the change asks for checked ("
                           + ", ".join(f"{j}: {', '.join(sorted(f))}" for j, f in asked.items()) + ")")
    # the calls a change says a file makes ("academy_explain and academy_readme call record()"), with ast
    # (task 56)
    pys = [r for r in code if r.lower().endswith(".py")]
    calls: dict[str, set[str]] = {}
    for t in items.values():
        for f, names in smithy_checkers.asked_calls(t, pys).items():
            calls.setdefault(f, set()).update(names)
    if calls:
        problems = problems + smithy_checkers.call_errors(folder, calls)
        checked.append("calls the change asks for checked ("
                       + ", ".join(f"{f}: {', '.join(n + '()' for n in sorted(c))}" for f, c in calls.items())
                       + ")")
    # C: no answers in the code: a special case for a test's value (problem 22), or the given data copied in (JavaScript too)
    ans_code = {r: written[r] for r in code if r in written}
    ans_request = str(p.get("request", "")) + "\n" + str(p.get("change", ""))
    ans_data = {r: written[r] for r in smithy_given.given(p) if smithy_given.is_data(r) and r in written}
    answers = smithy_answers.problems(ans_code, _is_test, ans_request, ans_data) \
        + smithy_answers_js.problems(ans_code, smithy_given.is_test, ans_request, ans_data, smithy_given.given(p))
    if answers:
        problems = problems + [x for x in answers if x not in problems]
    checked.append("no special case for a test's value, no given data copied into the code (JavaScript too)")
    gen_problems = smithy_given.generated_problems(p, written)            # C2: a generated file's generator is in the build
    problems = problems + [x for x in gen_problems if x not in problems]
    if smithy_given.generated_for(p)[0]:
        checked.append("each generated file has its generator in the build")
    # a problem in a request folder's given file is the customer's: never a fix round, never against "clean";
    # said once in the result (fix G1, task 107)
    problems, theirs = smithy_given.split_problems(problems, p)
    given_problems.extend(x for x in theirs if x not in given_problems)
    return problems, checked


def _vb_files_for(n: int, *, code, items, kept_files, p, plan, same, ticks) -> list[str]:
    """The files to fix for item n, at most 3: the ones the check's note names, else the ones the whole item
    names (its "Files:" lines, names without .py), in the order they're named; else its lettered fixes' files;
    else the only file there is to change. Not known: none, and that's said; never a guess (task 80). Never a file
    the request keeps as it is, and one only the plan calls "same" just when it's named (task 56). Never the tests
    written from the request, which no fix changes (task 58)."""
    shut = {REQUEST_TESTS} | kept_files | set(smithy_given.given(p))    # never a given file (A)
    free = [r for r in code if r not in shut]
    pick = [r for r in free if r not in same]
    for text, of in ((ticks[n][1], pick), (ticks[n][1], free), (items[n], pick)):
        found = _names(text, [{"path": r} for r in of], stems=True)
        if found:
            low = text.lower()

            def at(r):
                p = PurePosixPath(r)
                i = low.find(p.name.lower())
                return i if i >= 0 else low.find(p.stem.lower())
            return sorted(found, key=at)[:3]
    scoped = [r for fx in (plan or {}).get("fixes") or [] if fx.get("item") == n for r in fx["files"] if r in pick]
    if scoped:                                      # no file named: the files that item's fixes need
        return list(dict.fromkeys(scoped))[:3]
    found = _names(items[n], [{"path": r} for r in free], stems=True)
    if found:
        return sorted(found)[:3]
    return pick if len(pick) == 1 else free if len(free) == 1 else []


def _vb_check_rounds(*, all_problems, check, code, course, ctx, dead, files_for, fix, folder, hist, items, job_id,
        late_tests, notes, rounds, same, use_list, written, wrong_tests) -> tuple[str, bool, dict[int, tuple[str,
        str]], int, list[str], list[str]]:
    """The check rounds: each asks for fixes for what the check found missing and the build problems, then
    checks again, up to `rounds` (one more at a time while a round puts right what it was given, up to
    EXTRA_FIX_ROUNDS); a limit reached part way ends them, not the task. Lifted out of _verify_build (round 6c);
    returns (stopped, no_room, ticks, check_rounds, problems, checked)."""
    stopped = ""
    no_room = False                        # only the cloud's room ran out: the tests still run once
    ticks: dict[int, tuple[str, str]] = {}
    check_rounds = 0                       # the check rounds that ran (the "Still not clean" line says these)
    try:
        ticks, problems, checked = check(same=same)
        late_left = sorted(n for n in late_tests if ticks.get(n, ("",))[0] == "MISSING")
        if late_left:
            notes.append(f"**Change{'s' if len(late_left) != 1 else ''} {', '.join(map(str, late_left))}: only the "
                         f"step that corrects the request's named tests could make {'them' if len(late_left) != 1 else 'it'}"
                         f"** (the heading names only `{REQUEST_TESTS}`, which no fix round changes), so "
                         f"{'they were' if len(late_left) != 1 else 'it was'} checked once, not in every round.")
        rnd, limit = 0, rounds
        while rnd < limit:
            rnd += 1
            check_rounds = rnd
            missing = [n for n, (state, _) in ticks.items() if state == "MISSING"   # NOT SAID isn't fixed blind
                       and n not in late_tests]          # no fix round can reach those (late_item)
            if not missing and not problems:
                break
            round_start = dict(written)                   # the self-check's undo point
            steps.info("Check round %d of %d%s: %s; asking for fixes.", rnd, limit, smithy_sandbox.about(), ", ".join(filter(None, [
                f"{len(missing)} change{'s' if len(missing) != 1 else ''} not in the files yet" if missing else "",
                f"{len(problems)} build problem{'s' if len(problems) != 1 else ''}" if problems else ""])))
            if missing:                                      # each to its own file, a few at a time
                by_file: dict[str, list[int]] = {}
                first: set[str] = set()      # each item's first file must change: no edits there isn't an answer
                nowhere = [n for n in missing if not files_for(n, same=same, ticks=ticks)]
                if nowhere:
                    said = (f"Which file change{'s' if len(nowhere) != 1 else ''} {', '.join(map(str, nowhere))} "
                            f"belong{'' if len(nowhere) != 1 else 's'} in isn't known (neither the check nor the request "
                            "names one that may change), so no fix was asked for; a guess could spoil another file.")
                    steps.info("%s", said)
                    if f"**{said}**" not in notes:
                        notes.append(f"**{said}**")
                for n in missing:            # a note naming no file would let every file say no edits (task 56)
                    for i, rel in enumerate(files_for(n, same=same, ticks=ticks)):
                        by_file.setdefault(rel, []).append(n)
                        if i == 0:
                            first.add(rel)
                before = dict(written)
                for rel, nums in by_file.items():
                    for k in range(0, len(nums), 3):
                        part = nums[k:k + 3]
                        found = "\n".join(f"- {ticks[n][1]}" for n in part if ticks[n][1])
                        here = bool(_names(found, [{"path": rel}], stems=True)) or rel in first   # named, or first
                        fix(rel, "Make only these changes, which aren't in the file yet:\n\n"
                            + "\n\n".join(items[n] for n in part)
                            + (f"\n\nWhat the check of the files found missing:\n{found}" if found else "")
                            + (f"\n\nThe check found this missing in {rel}, so send the edits it needs; "
                               if here else "\n\n")
                            + "a part that belongs only in another file is made there, not here", must=here, same=same)
                if written == before and not problems:
                    # nothing went in, so checking again would give the same answer (task 40)
                    steps.info("No fix went in this round, so the last check stands.")
                    break
            if problems:
                problems, checked = all_problems(same=same)   # again: the edits may have changed them
                problems = problems + aimed_call_problems(problems, written, {REQUEST_TESTS})   # task 69
                for rel in code:
                    # a file the plan keeps the same isn't edited, for a problem either (the self-check counts that
                    # as drift; its problems are reported, not fixed against the request)
                    mine = [x for x in problems if x.startswith(rel + " ")] if rel not in same else []
                    if mine:
                        mine += [x for x in dead if x.startswith(rel + " ")]     # tidied along with the rest
                        # the change's own words for this file, so "never calls record()" says what record() is
                        # and when it's called (task 56)
                        asked = [items[n] for n in items
                                 if _names(items[n], [{"path": rel}], stems=True)] if use_list else []
                        fix(rel, "Fix only these problems the checks found (the build check, and the fields and "
                                 "calls the change asks for); every other line stays exactly as it is. If a class is "
                                 "defined twice across files, keep one. Fix the code itself: never by deleting or "
                                 "commenting out the import, call or test that found the problem (task 49 commented "
                                 "out an import of a missing function):\n- "
                            + "\n- ".join(smithy_checkers.shown(mine)[:30])
                            + ("\n\nWhat the change asks for, where it names this file:\n\n" + "\n\n".join(asked[:3])
                               if asked else ""), must=True, same=same)
            if _course_round(course, f"after fix round {rnd}", round_start, written, folder, wrong_tests, hist):
                if course.stop_now():
                    stopped = course.stop_text()
                    break
                problems, checked = all_problems(same=same)     # the files are as they were before the round
                continue
            old_ticks = ticks
            ticks, problems, checked = check(same=same)
            if (late := over_time(hist, ctx.cfg)):
                stopped = late
                break
            stuck = smithy_diagnose.no_progress(smithy_diagnose.read(hist))
            if stuck and stuck >= int(ctx.cfg.get("diagnose_stop_after", 2)) > 0:
                # the same things missing and the same problems after fixes that changed the files: more rounds
                # spend tokens on the same answer (self-diagnosis)
                steps.info("The last %d checks found the same things, though the fixes changed the files; "
                           "stopping the fix rounds here.", stuck + 1)
                notes.append(f"**Fix rounds stopped early:** the last {stuck + 1} checks found the same things "
                             "missing and the same problems, though the files changed.")
                break
            if rnd == limit < rounds + EXTRA_FIX_ROUNDS and smithy_diagnose.progressed(smithy_diagnose.read(hist)):
                # the last round put right what it was given and something else is left: one more round, up to
                # EXTRA_FIX_ROUNDS (task 59)
                limit += 1
                steps.info("The last round put right what it was given and something else is left; "
                           "one more round (at most %d).", rounds + EXTRA_FIX_ROUNDS)
            # a check that gave no answer for an item keeps the round before's answer, said as such
            again = "(from the check before the last fixes; the last check gave no answer)"
            ticks = {n: (old_ticks[n][0], old_ticks[n][1] if again in old_ticks[n][1]
                         else (old_ticks[n][1] + " " if old_ticks[n][1] else "") + again)
                     if s == "NOT SAID" and old_ticks.get(n, ("NOT SAID",))[0] != "NOT SAID" else (s, note)
                     for n, (s, note) in ticks.items()}
    except (BudgetOut, TooLongForLocal) as e:
        stopped = str(e)
        no_room = True
        log.warning("build %d: checks stopped early: %s", job_id, stopped)
        steps.info("The checks stopped early: %s.", stopped)
        problems, checked = all_problems(same=same)    # no model needed for these
        # the last check's answers stand (a fix may have been tried since, unchecked); none yet: not checked
        ticks = {n: (s, note + " (a fix was tried, not checked again)" if s == "MISSING" else note)
                 for n, (s, note) in ticks.items()} if ticks else {n: ("NOT SAID", "") for n in items} if use_list else {}
    return stopped, no_room, ticks, check_rounds, problems, checked


def _vb_test_rounds(*, _fail_at, _full, _only_aside, _set_aside, all_problems, aside, checked, code, course, ctx,
        earlier, fix, folder, hist, items, job_id, no_room, notes, only, p, plan, problems, put_back_locked,
        refusals, relock, request_text, retest, stopped, stuck_tests, to_judge, verdicts, word, written,
        wrong_tests) -> tuple[dict, str, list[str], list[str], set[str]]:
    """The build's tests in a throwaway Windows Sandbox, and their fix rounds: a failure gets up to
    `sandbox_fix_rounds` rounds (failing tests judged against the request where they keep failing), the best
    round's files are kept, and a limit reached part way ends the rounds, not the task. Only for the whole
    build, once it builds clean. Lifted out of _verify_build (round 7); returns
    (sandbox, stopped, problems, checked, aside)."""
    sandbox = {"status": "off", "tests": {}, "output": {}, "why": ""}
    if only is None and not stopped:
        if _course_whole(course, earlier, written, folder, wrong_tests, hist) and course.stop_now():
            stopped = course.stop_text()
    # a problem the code runs with all the same (a name defined twice) doesn't keep the tests from running; it
    # still leaves the build NOT COMPLETE (task 58)
    # when only the cloud's room ran out, the tests still run once (a Sandbox run takes no cloud tokens), with no fix
    # round after it (task 85)
    if only is None and (not stopped or no_room) and not blocks_tests(problems) \
            and any(smithy_langs.is_test(r) for r in code):
        stop = getattr(ctx, "_should_stop", None)
        escalated, strong = False, None
        prev_fails: set[str] | None = None
        course_before: dict[str, str] | None = None
        # a JavaScript test gets its fix round too (task 115)
        fix_rounds = (0 if stopped or not any(smithy_langs.is_test(r) for r in code)
                      else int(ctx.cfg.get("sandbox_fix_rounds", 1)))
        js_made = smithy_given.generated_kw(p).get("generated", {})        # {generated file: its generator}
        js_makers, js_shut = set(js_made.values()), {*smithy_given.given(p), *js_made}
        js_best: tuple[tuple, dict[str, str]] | None = None                 # the best JavaScript round's place, its files
        reuse, refused_last = False, ""            # a round after one whose edits were all refused
        if stopped:
            steps.info("Running the tests once anyway: a Sandbox run takes no cloud tokens. No fix round follows.")
        try:
            for rnd in range(fix_rounds + 1):
                if rnd and (late := over_time(hist, ctx.cfg)):
                    stopped = late
                    break
                if rnd and course_before is not None and _course_round(
                        course, f"after test fix round {rnd}", course_before, written, folder, wrong_tests, hist):
                    # the round was undone, so the last test run is of these files again: it stands
                    if course.stop_now():
                        stopped = course.stop_text()
                    break
                if (late := stalled(hist, ctx.cfg)):
                    # the last round's fixes weren't tested: the best round's files are what's kept
                    best = load_best(SMITHY.results_dir, job_id) if job_id else None
                    for r in (restore_best(best[1], folder, code) if best else []):
                        written[r] = (folder / r).read_text(encoding="utf-8-sig", errors="replace")
                    smithy_diagnose.record(hist, "stalled", why=late[:300])
                    stopped = late
                    break
                if reuse:
                    # the last round's edits were all refused, so no file changed: its test run stands, and this
                    # round asks again, told why (task 119)
                    reuse = False
                else:
                    put_back_locked()                         # fix 11c: the test run never sees a locked file's extra lines
                    sandbox = smithy_sandbox.run_tests(job_id, folder, sandbox_files(code, written), ctx.cfg, SMITHY.results_dir, stop, rnd + 1,
                                                       **smithy_given.generated_kw(p))
                    smithy_diagnose.know_tests(smithy_diagnose._TESTS | {n for r in code if _is_test(r) and r in written
                                                                         for n in _func_nodes(written[r])})
                    skips_as_failures(sandbox, earlier, p.get("request", "") + "\n" + p.get("change", ""))
                    fails = failing_names(sandbox)
                    p["_test_out"] = sandbox.get("full", {})      # what the tests printed, for the README (5c)
                    unloaded, n_checks = unloaded_count(sandbox), check_count(sandbox, fails)
                    n_ok = pass_count(sandbox)
                    smithy_diagnose.record(hist, "sandbox", status=sandbox["status"], failing=sorted(fails), at=_fail_at(sandbox),
                                           checks=n_checks, unloaded=unloaded, passed=n_ok,
                                           asserts={k: v for t in sandbox["tests"] for k, v in smithy_diagnose.assertions(
                                               sandbox.get("full", {}).get(t, sandbox["output"].get(t, ""))).items()})
                    # JavaScript: a round that ranks behind the best one (fewer checks passing) goes back to the best (the Python
                    # names above say only the file for a JavaScript test, so its FAIL lines are counted here)
                    if sandbox["status"] in ("passed", "failed") and any(smithy_sandbox.is_js_test(r) for r in code):
                        n_js = js_fail_count(sandbox)
                        js_rank = smithy_diagnose.rank_of(unloaded, n_js, n_ok)
                        if js_best is None or js_rank < js_best[0]:
                            js_best = (js_rank, {r: written[r] for r in code if r in written})
                        elif js_rank > js_best[0]:
                            for r, text in js_best[1].items():
                                if written.get(r) != text:
                                    inside(folder, r).write_text(text, encoding="utf-8")
                                    written[r] = text
                            best_ok, best_js = -js_best[0][2], js_best[0][3]
                            now_said = ("the test file couldn't load" if unloaded > js_best[0][0]
                                        else f"{n_ok} passing and {n_js} failing")
                            then_said = f"{best_ok} passing and {best_js} failing"
                            steps.info("The JavaScript checks went backwards (%s; the best round had %s); the best "
                                       "round's files are put back.", now_said, then_said)
                            notes.append(f"**The JavaScript checks went backwards ({now_said}; the best round had "
                                         f"{then_said}), so the best round's files were put back.** Run it again "
                                         "to continue from there.")
                            smithy_diagnose.record(hist, "best_restored", failing=n_js, best=best_js, unloaded=unloaded,
                                                   passed=n_ok, files=sorted(js_best[1]))
                            break
                    # a test that has failed in several runs in a row is locked: a test fix may not change it (task 57)
                    relock()
                    # the round with the fewest failing tests is kept; a worse one goes back to it and the fixing stops
                    # for now (task 67)
                    # the ground the earlier version held, first: a round that fixes new tests by breaking ones the
                    # program already passed isn't better (strategic, not tactical)
                    # a test failing only because README.md isn't in the folder yet (it's written, or kept, at the end)
                    # is no ground lost (fix 9i, task 96)
                    held_fails = set(fails) - readme_not_yet(sandbox, folder)
                    lost = smithy_course.lost_ground(course.yard, held_fails, prev_fails)
                    if sandbox["status"] in ("passed", "failed"):
                        course.tests_now(held_fails)
                    if lost:
                        smithy_diagnose.record(hist, "course_drift", stage=f"test run {rnd + 1}", lost=lost[:12])
                    prev_fails = set(fails)
                    if job_id and sandbox["status"] in ("passed", "failed"):
                        best = load_best(SMITHY.results_dir, job_id)
                        held_n = check_count(sandbox, held_fails)
                        now_lost = smithy_course.rank(course.yard, held_fails)[0]
                        was_lost = best_lost(SMITHY.results_dir, job_id)
                        order = against_best(SMITHY.results_dir, job_id, unloaded, now_lost, held_n, n_ok)
                        if order < 0:
                            save_best(SMITHY.results_dir, job_id, folder, code, held_n, now_lost, unloaded,
                                      files_failing(sandbox), n_ok)
                            if lost:
                                course.drift(f"after test run {rnd + 1}", [
                                    f"{len(lost)} test{'s' if len(lost) != 1 else ''} the earlier version passed "
                                    f"fail{'s' if len(lost) == 1 else ''} now ({', '.join(lost[:6])})"], undone=False, lost=lost)
                            elif rnd:
                                course.on_course(f"after test run {rnd + 1}")
                        elif order > 0:
                            back = restore_best(best[1], folder, code)
                            for r in back:
                                written[r] = (folder / r).read_text(encoding="utf-8-sig", errors="replace")
                            if lost or now_lost > was_lost:
                                course.drift(f"after test run {rnd + 1}", [
                                    f"tests the earlier version passed fail now ({', '.join((lost or sorted(held_fails & set(course.yard.get('held_tests', []))))[:6])})"],
                                    undone=bool(back))
                                steps.info("%s", course.lines[-1])
                            if back:
                                older = (f", {now_lost} of them tests the earlier version passed" if now_lost or was_lost
                                         else "")
                                was = f"{best[0]}, {was_lost} of them the earlier version's" if older else f"{best[0]}"
                                now_said = ("a test file couldn't load" if unloaded > best_unloaded(SMITHY.results_dir, job_id)
                                            else f"{n_checks} failing{older}")
                                steps.info("The tests went backwards (%s; the best round had %s); the best "
                                           "round's files are put back.", now_said, was)
                                notes.append(f"**The tests went backwards ({now_said}; the best round had "
                                             f"{was}), so the best round's files were put back** "
                                             f"({', '.join(f'`{r}`' for r in back[:8])}). Run it again to continue from there.")
                                smithy_diagnose.record(hist, "best_restored", failing=n_checks, best=best[0],
                                                       unloaded=unloaded, files=back)
                                if not escalated and rnd < fix_rounds:
                                    # once per run: the next round, from the best files, goes to the stronger models
                                    # only (task 67)
                                    escalated = True
                                    least = float(ctx.cfg.get("escalate_min_b", 70))
                                    strong = worker_shared.MIN_MODEL_B.set(least)
                                    steps.info("Trying once more from the best round, on stronger models only.")
                                    notes.append("**The next round, from the best round's files, goes to stronger models "
                                                 "only.**")
                                    smithy_diagnose.record(hist, "escalated", min_b=least)
                                    continue
                                break
                    if course.stop_now():                          # drift twice: stop and explain
                        stopped = course.stop_text()
                        break
                    # tests of the earlier version that passed there and fail now: the files this version changed that the
                    # request doesn't name go back to the earlier version's
                    if sandbox["status"] == "failed" and p.get("parent_id") and earlier is not None:
                        keep = protected_tests(earlier, parent_failing(SMITHY.results_dir, int(p["parent_id"])))
                        broke = sorted(fails & keep)
                        # needed by the request: files it names, and files its own tests import (the request names
                        # the confusion detector in words, and its tests import academy_confusion.py; task 67)
                        named_req = _names(p.get("request", "") + "\n" + p.get("change", ""),
                                           [{"path": r} for r in code], stems=True)
                        if REQUEST_TESTS in code:
                            named_req |= set(_imported_by(folder, REQUEST_TESTS, code))
                        named_req |= named_in_words(p.get("request", "") + "\n" + p.get("change", ""),
                                                    [r for r in code if not smithy_langs.is_test(r)])
                        back = regression_files(folder, Path(earlier), code, named_req) if broke else []
                        if back:
                            for r in back:
                                shutil.copyfile(Path(earlier) / r, folder / r)
                                written[r] = (folder / r).read_text(encoding="utf-8-sig", errors="replace")
                            steps.info("%d test(s) of the earlier version broke; %d file(s) the request doesn't name "
                                       "are put back as they were.", len(broke), len(back))
                            notes.append(f"**{len(broke)} test{'s' if len(broke) != 1 else ''} of the earlier version "
                                         f"passed there and failed now ({', '.join(broke[:6])}), so "
                                         f"{', '.join(f'`{r}`' for r in back)} (not named by the request) "
                                         "went back to the earlier version's.**")
                            smithy_diagnose.record(hist, "unrequested_reverted", tests=broke, files=back)
                            # the result must be of the files as they are now: run the tests again (task 67)
                            sandbox = smithy_sandbox.run_tests(job_id, folder, sandbox_files(code, written), ctx.cfg, SMITHY.results_dir, stop,
                                                               rnd + 1, **smithy_given.generated_kw(p))
                            skips_as_failures(sandbox, earlier, p.get("request", "") + "\n" + p.get("change", ""))
                            fails = failing_names(sandbox)
                            p["_test_out"] = sandbox.get("full", {})
                            unloaded, n_checks = unloaded_count(sandbox), check_count(sandbox, fails)
                            n_ok = pass_count(sandbox)
                            smithy_diagnose.record(hist, "sandbox", status=sandbox["status"], failing=sorted(fails),
                                                   checks=n_checks, unloaded=unloaded, passed=n_ok, after="put back")
                            relock()
                            if job_id and sandbox["status"] in ("passed", "failed"):
                                again_lost = smithy_course.rank(course.yard, fails)[0]
                                if against_best(SMITHY.results_dir, job_id, unloaded, again_lost, n_checks, n_ok) < 0:
                                    save_best(SMITHY.results_dir, job_id, folder, code, n_checks, again_lost, unloaded,
                                              files_failing(sandbox), n_ok)
                            prev_fails = set(fails)
                    aside = _set_aside(sandbox)
                    if aside:
                        smithy_diagnose.record(hist, "set_aside", tests=sorted(aside))
                        steps.info("%d of the failing tests were failing before this task and it isn't asked about them; "
                                   "no fix round goes to them.", len(aside))
                if sandbox["status"] != "failed" or rnd >= fix_rounds:
                    break
                if _only_aside(sandbox, aside=aside):
                    break
                before = {r: (folder / r).read_bytes() for r in code if (folder / r).exists()}
                course_before = dict(written)              # the self-check's undo point
                refusals.clear()
                for t, state in sandbox["tests"].items():
                    if state == "passed":
                        continue
                    out = sandbox["output"].get(t, "")
                    full = _full(sandbox, t)
                    if aside:                          # a fix isn't shown, or given, what it isn't asked about
                        had = re.findall(r"(?m)^(?:FAIL|ERROR): (\w+)", full)
                        full = smithy_baseline.without(full, aside)
                        if had and not re.findall(r"(?m)^(?:FAIL|ERROR): (\w+)", full):
                            continue
                        if set(had) & aside:
                            out = full[-max(len(out), 1500):]
                    same = {f["path"] for f in plan.get("files", []) if f.get("change") == "same"}
                    # the files the traceback names, then the ones whose functions the failing tests call, then
                    # (neither found) the files the test imports
                    named = fix_files(folder, t, full, code, same)
                    shown = _failing_test_code(folder / t, full)
                    # what the change asks for, where it names these files or has lettered checks, so a test that
                    # disagrees with the request can be put right instead of the code being bent to it (task 56); the
                    # test file goes first, then the code
                    asked = [items[n] for n in items if sub_points(items[n])
                             or _names(items[n], [{"path": r} for r in named], stems=True)][:3]
                    wanted = ("\n\nWhat the change asks for (the request; it decides who's right):\n\n"
                              + "\n\n".join(asked)) if asked else ""
                    if aside:
                        wanted += ("\n\nNot part of this task, so don't change them or the code for them: "
                                   + ", ".join(sorted(aside)) + ".")
                    if refused_last:
                        parts = refused_last.split("; ")
                        empties = [x for x in parts if x.endswith(NO_EDITS)]
                        refused_now = "; ".join(x for x in parts if not x.endswith(NO_EDITS))
                        if refused_now:
                            wanted += ("\n\nThe last round's edits were refused, so no file changed (" + refused_now
                                       + "). Send edits that leave every file able to load and run.")
                        if empties:
                            wanted += empty_round_words(empties)
                    if _none_ran(full):
                        wanted += ("\n\nNo test ran at all (\"Ran 0 tests\"). The cause is in this test file: most "
                                   "often unittest.main() inside a class or before the tests, or tests that aren't "
                                   "methods named test_... of a unittest.TestCase class. Fix only that.")
                    if smithy_sandbox.is_js_test(t) or t in js_makers:      # JavaScript: none of the Python judging below
                        for rel in js_fix_files(folder, t, code, js_shut | same, js_makers)[:3]:
                            js_ask = js_fix_ask(t, out, full, rel, js_makers, wanted + unknown_key_hints(
                                full or out, {r: written[r] for r in written if r != t}, {rel}),
                                _failing_js_code(folder / t, full or out))
                            start = len(notes)
                            try:
                                fix(rel, js_ask, same=same)
                            except worker_cloud.NoStrongModel as e:
                                if strong is None:
                                    raise
                                worker_shared.MIN_MODEL_B.reset(strong)
                                strong = None
                                steps.info("No stronger model is free right now (%s); this round goes on with the usual "
                                           "models.", e)
                                smithy_diagnose.record(hist, "escalation_dropped", why=str(e)[:300])
                                fix(rel, js_ask, same=same)
                            if empty_fix(" ".join(notes[start:])):       # nothing came back for a failing check: a failed round
                                refusals.append(f"{rel}: {NO_EDITS}")
                        continue
                    said, held, judged = "", [], False
                    failing = re.findall(r"(?m)^(?:FAIL|ERROR): (\w+)", full)
                    # a test that keeps failing is judged here, against the request, by a strong model: never left
                    # to the person using The Smithy (the user's rule; task 58)
                    # a test that crashed in its own code (a name it never defined) is judged on its first run, not
                    # after several (fix 9n, task 97)
                    crashed = own_code_crashes(full, t) - set(word) - set(to_judge)
                    # a test this run wrote itself (in the request's own tests file, not the earlier version's, not one
                    # the request names) is judged on its first failure too (fix 11d, task 102)
                    fresh = run_written_tests(t, written.get(t, ""), Path(earlier) / t if earlier else None,
                                              whole_change(p)) & set(failing) - set(word) - set(to_judge) - crashed
                    pending = [n for n in failing if n in to_judge or n in crashed or n in fresh]
                    room = worker_cloud.task_room()
                    if pending and room is not None and room < JUDGE_ROOM:
                        # no judge call when no fix can follow it (fix 9n, task 97)
                        notes.append(f"`{t}`: {', '.join(pending[:6])} not judged: the task has about {max(room, 0):,} "
                                     "cloud tokens left of its limit, too few for a correction after a verdict.")
                        pending = []
                    srcs = _test_funcs(folder / t, pending)
                    code_seen = {r: written[r] for r in named if r != t and r in written}
                    # the request's own words when it says its own tests are wrong, spelled out for the judge (task 70)
                    said_wrong = retest_sentences(p.get("change") or p.get("request", "")) \
                        if t == REQUEST_TESTS and retest else []
                    judge_request = request_text + (
                        "\n\nThe request itself says its own tests (in " + REQUEST_TESTS + ") are wrong and must change:\n- "
                        + "\n- ".join(said_wrong) + "\nA test here that does what those words rule out is wrong (TEST), "
                        "even when the code doesn't satisfy it either; judge CODE only for what the request asks of "
                        "the code." if said_wrong else "") + own_tests_note(pending, job_id, p.get("change") or "")
                    unjudged: dict[str, str] = {}
                    found = judge_tests(ctx, judge_request, {n: srcs.get(n, "") for n in pending}, full, code_seen,
                                        float(ctx.cfg.get("rewrite_min_model_b", 70) or 0), unjudged=unjudged) if pending else {}
                    for n in pending:
                        verdict = found.get(n)
                        if verdict is None:
                            continue
                        side, why = verdict
                        verdicts[n] = record_decision(job_id, n, side, "smithy", why, len(smithy_diagnose.read(hist)),
                                                      verdicts)
                        smithy_diagnose.record(hist, "judged", test=n, side=side)
                        steps.info("%s: judged against the request: %s wrong (%s).", n,
                                   "the test and the code are both" if side == "both" else f"the {side} is", why[:160])
                        notes.append(f"**The Smithy judged `{n}`** ("
                                     + ("it crashed in its own code" if n in crashed
                                        else "this run wrote it, and it failed on its first run" if n in fresh
                                        else "it failed in several runs in a row") + "): the "
                                     + ("test is wrong, so it's corrected to match the request" if side == "test"
                                        else "test and the code are both wrong, so the test is corrected to the "
                                             "request and the code is fixed to it" if side == "both"
                                        else "code is wrong, so the code is fixed for it")
                                     + (f". {why}" if why else "."))
                    relock()
                    stuck_here = [n for n in failing if n in to_judge]       # not judged: no strong model free
                    wrong_here = [n for n in failing if n in wrong_tests]
                    # judged "code" or "both": the fix goes to the code files they call (fix_files_judged)
                    code_wrong = [n for n in failing if word.get(n) in ("code", "both") and n not in to_judge]
                    named = fix_files_judged(folder, t, named, code, same, bool(wrong_here), code_wrong,
                                             any(n not in code_wrong for n in failing))
                    named, kept_out = outside_fixes(named, same if code_wrong else set(), plan, set(course.yard.get("keep", [])))
                    if kept_out:
                        smithy_diagnose.record(hist, "outside_fixes", test=t, files=kept_out)
                        notes.append(f"**`{t}`: {', '.join(code_wrong or failing)} would need `{'`, `'.join(kept_out)}` changed, "
                                     "which this request keeps the same, so it wasn't changed.** It needs its "
                                     "own follow-up.")
                        if not named:
                            continue
                    both_here = [n for n in wrong_here if word.get(n) == "both"]
                    if wrong_here:                     # judged wrong: the test is corrected to the request
                        wanted += ("\n\nThese tests were checked against the request and found wrong: "
                                   + ", ".join(wrong_here) + ". Correct each one so it checks what the request asks "
                                   "for (the request decides), keeping its checks; the code isn't changed to fit them. "
                                   + CORRECT_RIGHT
                                   + "".join(f"\nWhy {n} is wrong: {verdicts[n].get('why')}" for n in wrong_here
                                             if verdicts.get(n, {}).get("why")))
                    if both_here:                      # the code is wrong too: fixed to the request, not the test
                        wanted += ("\n\nThe code is also wrong for " + ", ".join(both_here) + ": in a code file, fix "
                                   "it so it does what the request asks (not what the test as written expects).")
                    if stuck_here:
                        # not judged yet (no strong model was free): neither the test nor the code is changed for
                        # it this round, and it's judged on the next
                        smithy_diagnose.record(hist, "not_judged", test=t, tests=stuck_here)
                        wanted += ("\n\nThese tests have failed in several test runs in a row and aren't judged yet: "
                                   "don't change them, and don't change the code to fit them: "
                                   + ", ".join(stuck_here) + ".")
                        notes += not_judged_notes(t, stuck_here, unjudged)
                        if not [n for n in failing if n not in to_judge]:
                            steps.info("%s: only tests not judged yet fail (%s); judged on the next run.",
                                       t, ", ".join(stuck_here))
                            continue
                    funcs_before = _test_funcs(folder / t, failing)
                    request_text = "\n".join(items.values()) or p.get("change") or p.get("request", "")
                    for rel in named[:4]:
                        if rel != t and named[0] == t and not judged:
                            judged = True
                            # each failing test on its own (task 57): one whose fix was tried (edits were sent) but came
                            # out the same is held back, so the code isn't bent to it (task 56); never one that uses the
                            # request's own words
                            funcs_after = _test_funcs(folder / t, failing)
                            held = [n for n in failing if n in funcs_before
                                    and _test_fix_missed(t, said, funcs_before[n], funcs_after.get(n, ""))
                                    and not _backed_by_request(funcs_before[n], request_text)
                                    and n not in stuck_tests and n not in wrong_tests]   # those have their own way
                            held_or_locked = held + [n for n in failing if (n in to_judge or n in wrong_tests)
                                                     and n not in held and word.get(n) != "both"]
                            if held:
                                smithy_diagnose.record(hist, "test_disagrees", test=t, tests=held)
                                notes.append(f"**`{t}`: {', '.join(held)} may disagree with the request.** A fix "
                                             "for the test was tried, but they came out the same, so the code wasn't "
                                             "changed to fit them this round. Check them against the request.")
                            left = [n for n in failing if n not in held_or_locked]
                            if failing and not left:
                                steps.info("%s: its fix was tried but the failing tests didn't change; the code isn't "
                                           "changed to fit them this round.", t)
                                break
                            if held:
                                steps.info("%s: %d failing test(s) held back (may disagree with the request); the "
                                           "code is fixed for the other %d.", t, len(held), len(left))
                            shown = "\n\n".join(funcs_after.get(n) or funcs_before.get(n, "") for n in left) or shown
                            if held:
                                wanted += ("\n\nDon't change the code to fit these tests, which may disagree with the "
                                           "request: " + ", ".join(held) + ".")
                        start = len(notes)
                        how = ("If a failing test's setup or the value it expects doesn't match what the change asks "
                               "for, correct the test to match the change (never to match the code, and never by "
                               "removing a check the change asks for). If the test is right, change nothing here."
                               if rel == t else
                               "Fix the cause in this file, so it does what the change asks for. Don't weaken or "
                               "remove the test, and don't bend the code to a test that disagrees with the change.")
                        asked = (f"{t} failed when it was run (in a throwaway Sandbox). Its last lines:\n{out}\n\n"
                                 + (f"The failing tests, as written in {t}:\n```python\n{shown}\n```\n\n" if shown else "")
                                 + how + wanted)
                        asked += unknown_key_hints(full, {r: written[r] for r in written if r != t}, {rel})
                        try:
                            fix(rel, asked, failing=failing if rel == t else (), same=same)
                        except worker_cloud.NoStrongModel as e:
                            if strong is None:
                                raise
                            # the stronger-models round found none free: the round goes on with the usual models
                            # instead of failing the task (task 68)
                            worker_shared.MIN_MODEL_B.reset(strong)
                            strong = None
                            steps.info("No stronger model is free right now (%s); this round goes on with the usual "
                                       "models.", e)
                            smithy_diagnose.record(hist, "escalation_dropped", why=str(e)[:300])
                            fix(rel, asked, failing=failing if rel == t else (), same=same)
                        if rel == t:
                            said = " ".join(notes[start:])
                        elif empty_fix(" ".join(notes[start:])):      # a code file left alone while its tests fail
                            refusals.append(f"{rel}: {NO_EDITS}")
                if all((folder / r).exists() and (folder / r).read_bytes() == b for r, b in before.items()):
                    if refusals and rnd + 1 < fix_rounds:
                        refused_last, reuse = "; ".join(refusals), True
                        steps.info("No edit was kept this round (%s); the next round asks again, told why "
                                   "(the files are the same, so the tests aren't run again).", refused_last[:300])
                        smithy_diagnose.record(hist, "refused_round", why=refused_last[:300])
                        continue
                    steps.info("No fix changed a file, so the last test run stands (not run again).")
                    break                    # no Sandbox run again on the same files (task 55)
                refused_last = ""
                problems, checked = all_problems(same=same)
                if blocks_tests(problems):
                    break
        except (BudgetOut, TooLongForLocal) as e:
            stopped = str(e)
        except worker_cloud.NoStrongModel as e:          # any other step: the checks stop, the draft is kept
            stopped = str(e)
        finally:
            if strong is not None:
                worker_shared.MIN_MODEL_B.reset(strong)
    return sandbox, stopped, problems, checked, aside


def _verify_build(ctx, job_id: int, p: dict, desc: str, plan: dict, folder: Path, written: dict[str, str],
                  cap: int, only: dict[int, str] | None = None,
                  rounds: int | None = None) -> tuple[list[str], str, list[str]]:
    """Check the build before its README, and keep fixing until it checks clean (nothing passes as complete
    until it does). Each round: the numbered changes checked off, then compile / parse;
    edits for whatever failed; up to `build_check_rounds` rounds (default 3).
    Returns (notes for the result, the truth for the README, what's still wrong: empty = checks clean)."""
    notes = []
    started = time.monotonic()
    at_start = dict(written)
    code = [r for r in written if not r.lower().endswith(".md")]
    rounds = max(1, int(rounds or ctx.cfg.get("build_check_rounds", 3)))
    # `only`: one stage's changes (a staged build checks each stage before the next)
    # a first build's numbered list is checked off too (task 37)
    items = (only if only is not None else numbered_items(p.get("change", "")) if p.get("parent_id")
             else numbered_items(p.get("request", "")))
    # the README is written after this check (and told what's true), so its item isn't ticked here
    # ... and every change of a request whose list of files that change is README.md alone (task 109)
    by_list = set(readme_items(p)) if only is None else set()
    items = {n: t for n, t in items.items() if not _readme_item(t) and n not in by_list}
    # a change only the correcting step can make (its heading names only the request's own test file): not checked in
    # a stage, which runs before that step, and checked once on the whole version, never again in a fix round, which
    # can't touch that file (task 90)
    late_tests = {n for n, t in items.items() if late_item(t) == "tests"}
    if only is not None:
        items = {n: t for n, t in items.items() if n not in late_tests}
    first_ticks: dict[int, tuple[str, str]] = {}
    use_list = len(items) >= (1 if only is not None else 2)
    stdlib_only = bool(_STDLIB_ONLY.search(p.get("request", "")))
    net_ok = net_ok_for(p.get("request", "") + "\n" + p.get("change", ""))    # the safety gate: network only if asked
    wants_tests = only is None and bool(_WANTS_TESTS.search(p.get("request", "") + "\n" + p.get("change", "")))
    # the version this one was built from, to see what changed since (task 59)
    earlier = (_parent_build(int(p["parent_id"])) or {}).get("folder") if p.get("parent_id") else None
    # the tests that were failing before this task, so ones nobody asked about don't take every fix round (task 72)
    # an adopted parent has no Sandbox run: the nearest earlier version that has one says what was failing (fix 9a)
    tested = tested_version(SMITHY.results_dir, int(p["parent_id"])) if earlier is not None else None
    old_fails = smithy_baseline.last_failures(smithy_diagnose.read(
        SMITHY.results_dir / f"{tested:05d}-history.jsonl")) if tested is not None else None
    old_tests = smithy_baseline.tests_in(earlier, smithy_sandbox.is_test) if old_fails else {}
    old_at = earlier_fail_lines(SMITHY.results_dir, tested, earlier) if old_fails else {}
    if only is None and tested is not None and tested != int(p["parent_id"]):
        notes.append(f"**Failing before this task:** task {p['parent_id']} was built outside The Smithy and has no Sandbox "
                     f"run of its own, so the tests failing before it are taken from task {tested}'s last run.")
    onward: set[str] = set()                           # of those set aside, the ones failing further on than before
    aside: set[str] = set()                            # of the last run's failing tests, the ones set aside

    _full = _vb__full

    _fail_at = functools.partial(_vb__fail_at, _full=_full, folder=folder)

    _set_aside = functools.partial(_vb__set_aside, _fail_at=_fail_at, _full=_full, folder=folder, old_at=old_at,
        old_fails=old_fails, old_tests=old_tests, onward=onward, p=p)

    _only_aside = functools.partial(_vb__only_aside, _full=_full)

    _own_problems = functools.partial(_vb__own_problems, code=code, earlier=earlier, folder=folder, net_ok=net_ok,
        stdlib_only=stdlib_only)

    _writer_problems = functools.partial(_vb__writer_problems, _own_problems=_own_problems, written=written)

    _without_off_tests = functools.partial(_vb__without_off_tests, notes=notes, written=written)

    _adds_problems = functools.partial(_vb__adds_problems, code=code, earlier=earlier, folder=folder, net_ok=net_ok,
        stdlib_only=stdlib_only)

    smithy_diagnose.know_tests({n for t in (written, {} if earlier is None else {
        f.name: f.read_text(encoding="utf-8-sig", errors="replace") for f in Path(earlier).rglob("*.py")})
        for r, body in t.items() if _is_test(r) for n in _func_nodes(body)})
    request_text = "\n".join(items.values()) or p.get("change") or p.get("request", "")
    # the strategic self-checks: each round measured against the yardstick written with the plan
    course = smithy_course.Course((smithy_course.load(SMITHY.results_dir, job_id) if job_id else None)
                                  or smithy_course.yardstick(p, plan, p.get("request", ""), earlier, None))
    stuck_tests: set[str] = set()    # tests that failed in several Sandbox runs in a row: test fixes leave them be
    # the request's own tests the request itself asks to change: only the guarded step before the fix rounds corrects
    # them, and the judge is told (fix rounds change one only when it's judged wrong, with a review)
    retest = request_retests(p.get("change") or p.get("request", ""))
    asked_tokens = {a or b for a, b in re.findall(r"\"([^\"\n]{2,80})\"|`([^`\n]{2,80})`", request_text)}
    request_words = set(re.findall(r"[a-z_][a-z0-9_]*", request_text.lower()))

    _bends_test = functools.partial(_vb__bends_test, _own_problems=_own_problems, asked_tokens=asked_tokens,
        request_words=request_words, stuck_tests=stuck_tests)

    wrong_tests: set[str] = set()                     # the tests judged wrong (the judging below)

    _weaker_correction = functools.partial(_vb__weaker_correction, ctx=ctx, request_text=request_text,
        wrong_tests=wrong_tests)

    _request_tests_kept = functools.partial(_vb__request_tests_kept, _own_problems=_own_problems,
        wrong_tests=wrong_tests)

    _test_rules_kept = functools.partial(_vb__test_rules_kept, earlier=earlier, p=p)

    refused = functools.partial(_vb_refused, _adds_problems=_adds_problems, _bends_test=_bends_test,
        _request_tests_kept=_request_tests_kept, _test_rules_kept=_test_rules_kept,
        _weaker_correction=_weaker_correction)

    keep_allowed = functools.partial(_vb_keep_allowed, _own_problems=_own_problems, refused=refused,
        stuck_tests=stuck_tests, wrong_tests=wrong_tests)

    _ask_again = _vb__ask_again

    refusals: list[str] = []                   # files whose edits were refused twice this round, and why


    moved_in = functools.partial(_vb_moved_in, folder=folder, notes=notes, refused=refused, written=written)

    _rewrite_whole = functools.partial(_vb__rewrite_whole, _adds_problems=_adds_problems, _bends_test=_bends_test,
        cap=cap, ctx=ctx, desc=desc, folder=folder, job_id=job_id, p=p, plan=plan, stdlib_only=stdlib_only,
        written=written)

    check_log = SMITHY.results_dir / f"{job_id:05d}-checklist.txt" if job_id else None

    found_path = SMITHY.results_dir / f"{job_id:05d}-missing.json" if job_id else None
    done_path = SMITHY.results_dir / f"{job_id:05d}-done.json" if job_id else None
    # self-diagnosis: what each round found, kept across runs; names and counts only
    hist = SMITHY.results_dir / f"{job_id:05d}-history.jsonl" if job_id and only is None else None
    fix = functools.partial(_vb_fix, _ask_again=_ask_again, _rewrite_whole=_rewrite_whole, cap=cap, code=code,
        course=course, ctx=ctx, desc=desc, folder=folder, hist=hist, job_id=job_id, keep_allowed=keep_allowed,
        moved_in=moved_in, notes=notes, p=p, plan=plan, refusals=refusals, refused=refused, written=written)
    smithy_diagnose.record(hist, "run", code=smithy_diagnose.commit(Path(__file__).parent),
                           backend=str(getattr(getattr(ctx, "backend", None), "name", "")))
    # a test that keeps failing is judged by The Smithy itself against the request (judge_test): "test" = the test
    # is wrong and is corrected to the request, "code" = the test is right and the code is fixed for it (the test
    # stays locked against edits). Never left to the person using it (the user's rule). A judgment holds for the
    # task; when the test still fails twice after it, it's judged once more, and that one is final.
    verdicts = decisions(job_id) if job_id else {}
    word: dict[str, str] = {}
    to_judge: set[str] = set()                         # locked, and not (or no longer) verdicts
    given_tests = smithy_given.test_names(p)

    relock = functools.partial(_vb_relock, given_tests=given_tests, hist=hist, stuck_tests=stuck_tests,
        to_judge=to_judge, verdicts=verdicts, word=word, wrong_tests=wrong_tests)
    relock()                                           # from earlier runs
    for t, d in sorted(verdicts.items()):
        who = "You decided" if d.get("by") == "person" else "The Smithy verdicts"
        notes.append(f"**{who} `{t}`:** " + ("the test is wrong, so it's corrected to match the request and the "
                                              "code isn't changed to fit it" if d["side"] == "test" else
                                              "the test and the code are both wrong, so the test is corrected to the "
                                              "request and the code is fixed to it" if d["side"] == "both" else
                                              "the test is right, so the code is fixed for it")
                     + (f" ({d['why']})" if d.get("why") else "") + ".")

    # things in the change that can't both be true: said at the start, before tests lock one side in
    if only is None and use_list and job_id and ctx.cfg.get("conflict_check"):
        clash = request_conflicts(ctx, job_id, "\n".join(items.values()))
        if clash:
            steps.info("The request has %d thing(s) that don't fit together; they're noted in the result.", len(clash))
            notes.append("**Things in the request that don't fit together** (a fix can't satisfy both sides; say "
                         "which one is meant in a follow-up):\n- " + "\n- ".join(clash))
            smithy_diagnose.record(hist, "conflicts", items=clash)
    # the tests written from the request (REQUEST_TESTS): once per build, by a strong model, before the checks;
    # the fix rounds never change them, except a test judged wrong (judge_test)
    if only is None and use_list and wants_tests and ctx.cfg.get("sandbox_tests") \
            and ctx.cfg.get("request_tests", True) and not smithy_given.has_tests(p):   # given tests are the yardstick
        target = inside(folder, REQUEST_TESTS)
        # an earlier version or run wrote it (a follow-up's folder holds the earlier version's files, and a
        # continued run reads them all into `written`): kept as it is, with tests added for new checks (task 67)
        if REQUEST_TESTS in written or target.exists():
            written[REQUEST_TESTS] = written.get(REQUEST_TESTS) or target.read_text(encoding="utf-8-sig",
                                                                                   errors="replace")
            if REQUEST_TESTS not in code:
                code.append(REQUEST_TESTS)
            fake = never_fail(written[REQUEST_TESTS])  # less any test that could never fail (task 60)
            if fake:
                written[REQUEST_TESTS] = drop_tests(written[REQUEST_TESTS], fake)
                target.write_text(written[REQUEST_TESTS], encoding="utf-8")
                notes.append(f"`{REQUEST_TESTS}`: {len(fake)} test{'s' if len(fake) != 1 else ''} that could never "
                             f"fail left out ({', '.join(fake)}).")
            # a follow-up's file holds the earlier request's tests: tests are written for the checks it doesn't quote
            if re.search(rf"(?m)^class RequestTestsT{job_id}\b", written[REQUEST_TESTS]) and _own_problems(REQUEST_TESTS):
                # tests added earlier that can't run (a call missing arguments, a repeated import): written again
                written[REQUEST_TESTS] = remove_added_tests(written[REQUEST_TESTS], job_id)
                target.write_text(written[REQUEST_TESTS], encoding="utf-8")
                steps.info("The request tests added earlier had build problems; they're written again.")
            new_checks = [c for c in uncovered_checks(_request_checks(items), written[REQUEST_TESTS])
                          if not is_run_check(c)]             # answered from the Sandbox runs, in the result
            if new_checks and not any(f"test_t{job_id}_" in n for n in re.findall(r"def (test_\w+)", written[REQUEST_TESTS])):
                steps.info("Writing tests in %s for the %d checks no test there quotes.", REQUEST_TESTS, len(new_checks))
                try:
                    with worker_shared.strong_models(float(ctx.cfg.get("rewrite_min_model_b", 70) or 0)):
                        more = _strip_outer_fence(ctx.chat(_request_tests_messages(items, written, new_checks, job_id),
                                                           8000), False)
                    ast.parse(more)
                    if "unittest" not in more or not re.search(r"(?m)^\s+def test_\w+", more):
                        raise ValueError("it came back with no unittest tests")
                    merged = add_request_tests(written[REQUEST_TESTS], more)
                    ast.parse(merged)
                    before = written[REQUEST_TESTS]
                    target.write_text(merged, encoding="utf-8")
                    bad = _writer_problems(merged, f"test_t{job_id}_")
                    if bad:                        # called wrongly: written again once, with the problems named
                        steps.info("The added tests call the code wrongly (%d problem(s)); writing them again once.",
                                   len(bad))
                        try:
                            with worker_shared.strong_models(float(ctx.cfg.get("rewrite_min_model_b", 70) or 0)):
                                again = _strip_outer_fence(ctx.chat(
                                    _request_tests_messages(items, written, new_checks, job_id)
                                    + [{"role": "assistant", "content": more},
                                       {"role": "user", "content": "The build check found these problems in the whole "
                                        "file:\n- " + "\n- ".join(bad[:15]) + "\n\nWrite your part again with them "
                                        "fixed: call each function with the arguments its outline shows. Reply with "
                                        "the file only."}], 8000), False)
                            ast.parse(again)
                            retry = add_request_tests(before, again)
                            ast.parse(retry)
                            target.write_text(retry, encoding="utf-8")
                            if len(_writer_problems(retry, f"test_t{job_id}_")) < len(bad):
                                more, merged = again, retry
                        except (BudgetOut, TooLongForLocal):
                            raise
                        except (worker_cloud.NoStrongModel, SyntaxError, ValueError, RuntimeError):
                            pass
                    target.write_text(before, encoding="utf-8")
                    more, merged = _without_off_tests(more, merged, f"test_t{job_id}_")
                except (BudgetOut, TooLongForLocal):
                    raise
                except (worker_cloud.NoStrongModel, SyntaxError, ValueError, RuntimeError) as e:
                    steps.info("The new request tests weren't written: %s.", e)
                    notes.append(f"**`{REQUEST_TESTS}` has no tests for {len(new_checks)} of this request's checks** "
                                 f"({e}); they're asked for again on the next run.")
                else:
                    target.write_text(merged, encoding="utf-8")
                    written[REQUEST_TESTS] = merged
                    notes.append(f"`{REQUEST_TESTS}`: {len(re.findall(r'(?m)^\s+def test_t' + str(job_id) + '_', more))} "
                                 f"tests added for the {len(new_checks)} checks of this request that no test there "
                                 "quoted; the earlier tests stay.")
                    smithy_diagnose.record(hist, "request_tests_added", checks=len(new_checks))
            # the request says its own tests are wrong: those that failed in the earlier version (or the ones it names)
            # are corrected ONCE here, by a strong model with the request in hand, before any fix round (task 70)
            said = retest_sentences(p.get("change") or p.get("request", ""))
            done_before = any(r.get("kind") == "request_tests_corrected" for r in smithy_diagnose.read(hist))
            if said and not done_before:
                own = set(_func_nodes(written[REQUEST_TESTS])) - {
                    n for n in _func_nodes(written[REQUEST_TESTS]) if n.startswith(f"test_t{job_id}_")}
                wanted = (retest - {"*"}) if retest - {"*"} else (
                    parent_failing(SMITHY.results_dir, int(p["parent_id"])) or set() if p.get("parent_id") else set())
                todo = sorted(n for n in wanted & own if n.startswith("test"))
                if todo:
                    steps.info("The request says its own tests are wrong: correcting %d of them once, before the "
                               "fix rounds (%s).", len(todo), ", ".join(todo[:6]) + (", ..." if len(todo) > 6 else ""))
                    # an edit a stage made to these tests first is undone: they're judged against the earlier version's
                    # (restore_named_tests; task 90)
                    if earlier is not None and (earlier / REQUEST_TESTS).is_file():
                        put_back, back = restore_named_tests(written[REQUEST_TESTS], (earlier / REQUEST_TESTS).read_text(
                            encoding="utf-8-sig", errors="replace"), todo)
                        if back:
                            target.write_text(put_back, encoding="utf-8")
                            written[REQUEST_TESTS] = put_back
                            steps.info("%s: put back as the earlier version had %s, before correcting: %s.",
                                       REQUEST_TESTS, "them" if len(back) != 1 else "it", ", ".join(back))
                            notes.append(f"`{REQUEST_TESTS}`: {', '.join(back)} put back as the earlier version had "
                                         f"{'them' if len(back) != 1 else 'it'} before the correcting step (an earlier "
                                         "step had changed them; the request corrects them in their own step).")
                    before = written[REQUEST_TESTS]
                    nodes = _func_nodes(before)
                    # what the request's own words say exactly is made by code, with no model (task 90)
                    by_code = {}
                    for n in todo:
                        old_n = textwrap.dedent(ast.get_source_segment(before, nodes[n], padded=True) or "") \
                            if n in nodes else ""
                        made = old_n and (only_swap_by_code(said, n, old_n) or own_folder_by_code(said, n, old_n))
                        if made:
                            by_code[n] = made
                    if by_code:
                        steps.info("Corrected by code, as the request's words say exactly (no model): %s.",
                                   ", ".join(sorted(by_code)))
                    ask_todo = [n for n in todo if n not in by_code]
                    src = "\n\n".join(textwrap.dedent(ast.get_source_segment(before, nodes[n]) or "") for n in ask_todo)
                    reply = ""
                    try:
                        if ask_todo:
                            with worker_shared.strong_models(float(ctx.cfg.get("rewrite_min_model_b", 70) or 0)):
                                reply = ctx.chat(_correct_tests_messages(p.get("change") or p.get("request", ""), said,
                                                                         src, written), 8000)
                    except (BudgetOut, TooLongForLocal):
                        raise
                    except (worker_cloud.NoStrongModel, RuntimeError, ValueError) as e:
                        reply = ""
                        steps.info("The request's own tests weren't corrected: %s.", e)
                    if reply:                          # kept for tracing a refusal (task 72)
                        with open(SMITHY.results_dir / f"{job_id:05d}-corrections.txt", "a", encoding="utf-8") as fh:
                            fh.write(f"--- {time.strftime('%Y-%m-%d %H:%M')} {', '.join(sorted(ask_todo))}\n{reply}\n")
                    funcs, imports = corrected_by_name(reply, ask_todo)
                    # a test that came back under another name, or against a "becomes" of the request, is asked for
                    # once more, by its exact name and with the reason (task 85)
                    def ask_again(why: dict[str, str]) -> str:
                        steps.info("Asking once more for %d correction(s): %s.", len(why),
                                   "; ".join(f"{n}: {w}" for n, w in sorted(why.items()))[:300])
                        with worker_shared.strong_models(float(ctx.cfg.get("rewrite_min_model_b", 70) or 0)):
                            second = ctx.chat(_correct_tests_messages(p.get("change") or p.get("request", ""), said,
                                                                      src, written)
                                              + [{"role": "assistant", "content": reply},
                                                 {"role": "user", "content": again_text(why)}], 8000)
                        if second:
                            with open(SMITHY.results_dir / f"{job_id:05d}-corrections.txt", "a", encoding="utf-8") as fh:
                                fh.write(f"--- {time.strftime('%Y-%m-%d %H:%M')} again: {', '.join(sorted(why))}\n"
                                         f"{second}\n")
                        return second

                    if reply:
                        funcs, imports = corrections_again(funcs, imports, ask_todo, said, before, ask_again)
                    funcs = {**funcs, **by_code}
                    imports = imports + [i for i in ("import os", "import tempfile") if by_code and i not in imports]

                    problems_of = functools.partial(_vb_problems_of, _own_problems=_own_problems, target=target)

                    def reviewed(name: str, old_src: str, new_src: str) -> str:
                        return not_a_correction(said, name, old_src, new_src) or review_change(
                            ctx, p.get("change") or p.get("request", ""), name, old_src, new_src)

                    try:
                        after, kept_c, refused_c = keep_good_corrections(before, funcs, imports, problems_of, reviewed)
                    except (BudgetOut, TooLongForLocal) as e:      # out of room to review: none of them, never unreviewed
                        after, kept_c, refused_c = before, [], [f"all of them (couldn't be reviewed: {e})"]
                    except SyntaxError:
                        after, kept_c, refused_c = before, [], ["all of them (the file didn't parse)"]
                    target.write_text(after, encoding="utf-8")
                    written[REQUEST_TESTS] = after
                    swaps = sorted(n for n in kept_c if n in nodes and n not in by_code and funcs.get(n) == swap_by_code(
                        said, n, textwrap.dedent(ast.get_source_segment(before, nodes[n], padded=True) or "")))
                    made = sorted(n for n in kept_c if n in by_code)
                    if made:
                        notes.append(f"`{REQUEST_TESTS}`: {', '.join(made)}: corrected by The Smithy's code, no model, "
                                     "as the request's words about them say exactly (a value that becomes another with "
                                     "nothing else changed, or the test run inside its own temporary folder).")
                    if swaps:
                        notes.append(f"`{REQUEST_TESTS}`: {', '.join(swaps)}: the request's \"becomes\" was made by "
                                     "The Smithy's code in the old test, after the model missed it twice.")
                    if kept_c:
                        notes.append(f"`{REQUEST_TESTS}`: corrected {', '.join(sorted(kept_c))} once, before the fix "
                                     "rounds, because the request says its own tests are wrong: "
                                     + "; ".join(f'"{s[:160]}"' for s in said[:2]))
                    if refused_c or len(funcs) < len(todo):
                        notes.append(f"`{REQUEST_TESTS}`: not corrected: " + ", ".join(
                            refused_c + [f"{n} (no correction came back under its name)"
                                         for n in todo if n not in funcs]))
                    smithy_diagnose.record(hist, "request_tests_corrected", tests=sorted(kept_c),
                                           refused=refused_c[:20], asked=todo)
        elif (checks_asked := _request_checks(items)):
            steps.info("Writing %s: one test for each of the request's %d checks and rules.", REQUEST_TESTS,
                       len(checks_asked))
            try:
                with worker_shared.strong_models(float(ctx.cfg.get("rewrite_min_model_b", 70) or 0)):
                    body = _strip_outer_fence(ctx.chat(_request_tests_messages(items, written, checks_asked), 8000),
                                              False)
                ast.parse(body)
                if "unittest" not in body or not re.search(r"(?m)^\s+def test_\w+", body):
                    raise ValueError("it came back with no unittest tests")
            except (BudgetOut, TooLongForLocal):
                raise
            except (worker_cloud.NoStrongModel, SyntaxError, ValueError, RuntimeError) as e:
                steps.info("%s wasn't written: %s.", REQUEST_TESTS, e)
                notes.append(f"**`{REQUEST_TESTS}` wasn't written** ({e}), so only the build's own tests ran.")
            else:
                target.write_text(body, encoding="utf-8")
                written[REQUEST_TESTS] = body
                code.append(REQUEST_TESTS)
                # checked before it's locked: one that calls the code wrongly is written again once (task 60)
                bad = _writer_problems(body)
                if bad:
                    steps.info("%s calls the code wrongly (%d problem(s)); writing it again once.", REQUEST_TESTS,
                               len(bad))
                    try:
                        with worker_shared.strong_models(float(ctx.cfg.get("rewrite_min_model_b", 70) or 0)):
                            again = _strip_outer_fence(ctx.chat(
                                _request_tests_messages(items, written, checks_asked)
                                + [{"role": "assistant", "content": body},
                                   {"role": "user", "content": "The build check found these problems in it:\n- "
                                    + "\n- ".join(bad[:15]) + "\n\nWrite the whole file again with them fixed: "
                                    "call each function with the arguments its outline shows. Reply with the file "
                                    "only."}], 8000), False)
                        ast.parse(again)
                        target.write_text(again, encoding="utf-8")
                        if len(_writer_problems(again)) < len(bad):
                            body = written[REQUEST_TESTS] = again
                        else:
                            target.write_text(body, encoding="utf-8")
                    except (BudgetOut, TooLongForLocal):
                        raise
                    except (worker_cloud.NoStrongModel, SyntaxError, ValueError, RuntimeError):
                        target.write_text(body, encoding="utf-8")
                try:
                    body, _ = _without_off_tests(body, body)
                    written[REQUEST_TESTS] = body
                    target.write_text(body, encoding="utf-8")
                except (SyntaxError, ValueError) as e:   # none worth keeping: said, and the file stays for the checks to see
                    notes.append(f"**`{REQUEST_TESTS}`:** {e}.")
                fake = never_fail(body)
                if fake:                                 # a test that checks nothing isn't a test (task 60)
                    body = written[REQUEST_TESTS] = drop_tests(body, fake)
                    target.write_text(body, encoding="utf-8")
                    notes.append(f"`{REQUEST_TESTS}`: {len(fake)} test{'s' if len(fake) != 1 else ''} that could "
                                 f"never fail left out ({', '.join(fake)}).")
                n_tests = len(re.findall(r"(?m)^\s+def test_\w+", body))
                notes.append(f"`{REQUEST_TESTS}`: {n_tests} tests written from the request's {len(checks_asked)} "
                             "checks and rules; the fix rounds don't change them.")
                smithy_diagnose.record(hist, "request_tests", tests=n_tests, checks=len(checks_asked))

    put_back_said: set[str] = set()

    put_back_locked = functools.partial(_vb_put_back_locked, earlier=earlier, folder=folder, hist=hist, notes=notes,
        p=p, put_back_said=put_back_said, written=written)



    given_problems: list[str] = []
    same = {f["path"] for f in (plan or {}).get("files", []) if f.get("change") == "same"}
    dead: list[str] = []                       # unused imports/variables: never a build problem on their own
    all_problems = functools.partial(_vb_all_problems, code=code, course=course, dead=dead, earlier=earlier,
        folder=folder, given_problems=given_problems, items=items, net_ok=net_ok, p=p, stdlib_only=stdlib_only,
        written=written)
    check = functools.partial(_vb_check, all_problems=all_problems, cap=cap, check_log=check_log, ctx=ctx, desc=desc,
        done_path=done_path, earlier=earlier, first_ticks=first_ticks, found_path=found_path, hist=hist, items=items,
        late_tests=late_tests, p=p, plan=plan, put_back_locked=put_back_locked, use_list=use_list, written=written)

    # the files the request keeps as they are: no fix picks one; never the stuck tests' set (bugfix 2026-12-09-2205)
    kept_files = set(kept_by_request(plan or {}, str(p.get("change") or "")))

    files_for = functools.partial(_vb_files_for, code=code, items=items, kept_files=kept_files, p=p, plan=plan)

    if use_list:
        steps.info("Checking the %d changes asked for%s against the files.", len(items), smithy_sandbox.about())
    # a limit reached part way (the task's cloud tokens, a step too long for this PC) ends the checks,
    # not the task: what's true so far is reported, NOT COMPLETE (task 38)
    stopped, no_room, ticks, check_rounds, problems, checked = _vb_check_rounds(all_problems=all_problems, check=check,
        code=code, course=course, ctx=ctx, dead=dead, files_for=files_for, fix=fix, folder=folder, hist=hist,
        items=items, job_id=job_id, late_tests=late_tests, notes=notes, rounds=rounds, same=same, use_list=use_list,
        written=written, wrong_tests=wrong_tests)

    # a test judged wrong and corrected (in this run or an earlier one) is reviewed against the request by a strong
    # model, once per version of it: one that now checks less is put right before the tests run (task 60)
    if only is None and not stopped and any(smithy_sandbox.is_test(r) for r in code):
        try:
            for n, d in sorted(verdicts.items()):
                if d.get("side") not in ("test", "both"):
                    continue
                rel = next((r for r in code if _is_test(r) and n in _func_nodes(written.get(r, ""))), "")
                if not rel:
                    continue
                src = ast.unparse(_func_nodes(written[rel])[n])
                mark = hashlib.sha256(_norm(src).encode("utf-8")).hexdigest()[:16]
                if d.get("reviewed") == mark:
                    continue
                got = review_test(ctx, request_text, n, src, "", float(ctx.cfg.get("rewrite_min_model_b", 70) or 0))
                if got is None:
                    continue                             # no strong model free: reviewed on the next run
                d["reviewed"] = mark
                if job_id:
                    keep = decisions(job_id)
                    keep.setdefault(n, d)["reviewed"] = mark
                    decided_path(job_id).write_text(json.dumps(keep, indent=1), encoding="utf-8")
                if got[0] != "weaker":
                    continue
                steps.info("%s: its correction checks less than the request asks (%s); putting it right.", n,
                           got[1][:160])
                notes.append(f"**`{n}` was corrected earlier but checked less than the request asks** ({got[1]}); "
                             "it's put right before the tests run.")
                fix(rel, f"{n} was judged wrong against the request and corrected, but it now checks less than the "
                         f"request asks: {got[1]}\n\nPut that back: make {n} check everything the request asks of it. "
                         + CORRECT_RIGHT + "\n\nWhat the request asks:\n\n" + request_text[:6000], same=same)
            problems, checked = all_problems(same=same)
        except (BudgetOut, TooLongForLocal) as e:
            stopped = str(e)
            no_room = True

    # the tests, in a throwaway Windows Sandbox (smithy_sandbox; off unless sandbox_tests is on). Only for the
    # whole build, once it builds clean; a failure gets one fix round (sandbox_fix_rounds) and runs again.
    sandbox, stopped, problems, checked, aside = _vb_test_rounds(_fail_at=_fail_at, _full=_full,
        _only_aside=_only_aside, _set_aside=_set_aside, all_problems=all_problems, aside=aside, checked=checked,
        code=code, course=course, ctx=ctx, earlier=earlier, fix=fix, folder=folder, hist=hist, items=items,
        job_id=job_id, no_room=no_room, notes=notes, only=only, p=p, plan=plan, problems=problems,
        put_back_locked=put_back_locked, refusals=refusals, relock=relock, request_text=request_text, retest=retest,
        stopped=stopped, stuck_tests=stuck_tests, to_judge=to_judge, verdicts=verdicts, word=word, written=written,
        wrong_tests=wrong_tests)

    # a check whose own test failed in the Sandbox isn't met, whatever the checklist said before the run
    partly: dict[int, str] = {}                        # changes that are in the files, with only these checks not met
    if ticks and sandbox["status"] == "failed" and done_path is not None:
        try:
            said_done = json.loads(done_path.read_text(encoding="utf-8")).get("done", {})
        except (OSError, ValueError, AttributeError):
            said_done = {}
        for n, keys in checks_failed(said_done, written, failing_names(sandbox) - aside, job_id,
                                     {t for t, side in word.items() if side == "test"}).items():
            if ticks.get(n, ("",))[0] != "DONE":
                continue
            lettered = [k for k in keys if k in sub_points(items[n])]
            ticks[n] = ("MISSING", (f"{len(lettered)} of {len(sub_points(items[n]))} checks not shown to hold, because their tests "
                                    "failed in the Sandbox: " if lettered else "a rule's test failed in the Sandbox: ")
                        + "; ".join(f"({k}) {t}" for k, t in sorted(keys.items())))
            partly[n] = ", ".join(f"({k}) {t}" for k, t in sorted(keys.items()))
        failed_own = failing_names(sandbox) - aside - {t for t, side in word.items() if side == "test"}
        for n, (state, note) in list(ticks.items()):
            if state == "MISSING" and n not in partly and n in items:
                ticks[n] = (state, more_failed(note, n, len(sub_points(items[n])), {
                    t for t in failed_own if (x := re.match(rf"test_t{job_id}_{n}([a-z])(?:_|$)", t)) and x.group(1) in sub_points(items[n])}, job_id))
    # what's true now, for the result and the README
    left, truth = [], []
    if stopped:
        left.append("the checks stopped early (" + stopped.split(";")[0] + ")")
        notes.append(f"**The checks stopped early:** {stopped}.")
    not_done = [n for n, (s, _) in ticks.items() if s != "DONE"]
    if given_problems:                             # fix G1: the customer's, not this build's
        notes.append("**In the given files (the customer's; not changed, and not counted against this build):** "
                     + "; ".join(given_problems[:15]))
    if problems:
        left.append(f"{len(problems)} build problem{'s' if len(problems) != 1 else ''}")
        notes.append(f"**Build check ({'; '.join(checked)}): {len(problems)} problem"
                     f"{'s' if len(problems) != 1 else ''} left:** " + "; ".join(problems[:15]))
        truth.append("It does NOT build yet. The build check found:\n- " + "\n- ".join(problems[:15]))
    elif checked:
        notes.append(f"**Build check passed:** {'; '.join(checked)}. Nothing was run.")
        truth.append("Build check passed (" + "; ".join(checked) + "). Nothing has been run.")
    else:
        notes.append("**Build check:** none of these file types can be checked automatically here.")
    if dead:
        notes.append(f"**Unused code left ({len(dead)}; it doesn't stop the build):** " + "; ".join(dead[:10]))
    # say exactly what wasn't checked (review step 4): The Smithy runs nothing, so tests the request
    # wants passing haven't been shown to pass, and the build isn't complete
    tests = [r for r in code if re.match(r"(?i)^(?:test_\w*|\w*_test)\.py$", Path(r).name)]
    ran = sandbox["status"] in ("passed", "failed", "timeout")
    if aside:                                          # always listed, whatever else is true
        never = smithy_baseline.unproven(project_tasks(int(p["parent_id"])), aside)
        notes.append(smithy_baseline.note(aside, never, onward & aside, smithy_baseline.load_decisions(
            SMITHY.results_dir / REPEATS_FILE).get(str(_root_of(int(p["parent_id"]))), {})))
        truth.append("These tests were failing before this change and still fail; say so plainly: "
                     + ", ".join(sorted(aside)) + ".")
    if ran:
        said = ", ".join(f"`{t}` {s}" for t, s in sandbox["tests"].items())
        if sandbox["status"] == "passed":
            notes.append(f"**Tests passed in a throwaway Windows Sandbox** (networking off): {said}.")
            truth.append("Its tests were run in a throwaway Windows Sandbox and passed: " + said + ".")
        else:
            if not _only_aside(sandbox, aside=aside):
                left.append(f"its tests {'failed' if sandbox['status'] == 'failed' else 'ran out of time'} in the "
                            "Sandbox")
            notes.append(f"**Tests in a throwaway Windows Sandbox:** {said}. The last lines:\n\n"
                         + "\n\n".join(f"`{t}`:\n```\n{o}\n```" for t, o in sandbox["output"].items()
                                       if sandbox["tests"].get(t) != "passed"))
            truth.append("Its tests were run in a Sandbox and did NOT all pass: " + said + ". Say so plainly.")
            truth.append(failed_line(failing_names(sandbox), aside))
    elif sandbox["status"] in ("busy", "unavailable") and tests:
        notes.append(f"**Tests not run in the Sandbox:** {sandbox['why']}.")
    # why the Sandbox didn't run them, when it's on (task 60)
    held = blocks_tests(problems) if ctx.cfg.get("sandbox_tests") and only is None else []
    why_not = (f"{len(held)} build problem{'s' if len(held) != 1 else ''} stop them running ("
               + "; ".join(held[:3]) + ")" if held else
               "the checks stopped early" if stopped and ctx.cfg.get("sandbox_tests") else "")
    if ran:
        pass
    elif wants_tests:
        left.append(f"its tests weren't run ({why_not})" if why_not else
                    "its tests weren't run (The Smithy runs nothing; the request asks for them to pass)")
        notes.append("**Tests not run:** the request asks for "
                     + (", ".join(f"`{t}`" for t in tests) if tests else "its tests") + " to pass, and "
                     + (f"{why_not}, so the Sandbox didn't run them." if why_not else
                        "The Smithy never runs code, so that isn't shown."))
        truth.append("Its tests have NOT been run, so don't say they pass; say \"Tests not run yet\".")
    elif tests:
        notes.append("**Tests not run:** " + ", ".join(f"`{t}`" for t in tests)
                     + (f" ({why_not})." if why_not else " (The Smithy never runs code)."))
        truth.append("Its tests have NOT been run, so don't say they pass.")
    # checks about the test run itself ("no test that passed before fails now"): answered here, never as a test
    run_checks = [c for c in _request_checks(items) if is_run_check(c)] if items else []
    unmet: dict[int, int] = {}                         # checks about the run not answered "passed", by change
    if run_checks:
        then = parent_failing(SMITHY.results_dir, tested_version(SMITHY.results_dir, int(p["parent_id"]))) \
            if p.get("parent_id") else None
        counts = {t: int(m.group(1)) for t in sandbox.get("tests", {}) if (m := re.search(r"(?m)^Ran (\d+) tests? in", _full(sandbox, t)))}
        answers = run_check_answers(run_checks, failing_names(sandbox) if ran else set(), earlier, then, folder, ran, counts,
                                    "\n".join(_full(sandbox, t) for t in sandbox.get("tests", {})) if ran else "")
        notes.append("**Checks about the test run (answered by The Smithy from the Sandbox runs):**\n- "
                     + "\n- ".join(answers))
        for a in answers:
            m = re.match(r"(\d+)([a-z]) (\S+)", a)
            if m and m.group(3) != "passed" and m.group(2) in sub_points(items.get(int(m.group(1)), "")):
                unmet[int(m.group(1))] = unmet.get(int(m.group(1)), 0) + 1
        failed = [a.split(" ", 1)[0] for a in answers if " FAILED " in a]
        if failed:
            left.append(f"check{'s' if len(failed) != 1 else ''} {', '.join(failed)} failed in the Sandbox run")
        truth.append("These checks about the test run were answered by The Smithy, say them as written: "
                     + " | ".join(answers))
    if ticks:
        done = [n for n in ticks if n not in not_done]
        unread = [n for n in not_done if ticks[n][0] == "NOT SAID"]
        if unread:                                     # the checklist reads the request's words: noted (one gate)
            left.append(f"{NOTED}{len(unread)} of {len(ticks)} changes couldn't be checked "
                        f"({', '.join(map(str, unread))})")
        if len(unread) < len(not_done):
            left.append(f"{NOTED}{len(not_done) - len(unread)} of {len(ticks)} changes not done "
                        f"({', '.join(str(n) for n in not_done if n not in unread)})")
        notes.append(f"**Changes asked for:** {len(done)} of {len(ticks)} done"
                     + (". **Not done:** " + "; ".join(f"{n} ({ticks[n][1] or ('not checked: the checklist reply had no answer for it' if ticks[n][0] == 'NOT SAID' else ticks[n][0].lower())})" for n in not_done)
                        if not_done else "."))
        extra = unrequested_changes(str(p.get("request", "")) + "\n" + str(p.get("change", "")), plan)
        if extra:
            notes.append("**Changed, but the request doesn't name them:** " + ", ".join(f"`{x}`" for x in extra)
                         + ". Look at each: it should change only what a named file needs.")
        # a test file the request allows only given lines and new tests: its earlier lines changed (fix 9y)
        for rel, lines in past_allowed(whole_change(p), written, earlier).items():
            notes.append(f"**Past what the request allows in `{rel}`** (it allows the line it gives and new tests): "
                         f"{len(lines)} line{'s' if len(lines) != 1 else ''} of the earlier version changed or taken out: "
                         + "; ".join(f"`{x}`" for x in lines[:8]) + ". The request's owner decides whether they may.")
            left.append(f"{rel}: {len(lines)} earlier line{'s' if len(lines) != 1 else ''} changed past what the "
                        "request allows")
        truth.append(changes_truth(done, not_done, unread, items, partly))
        truth += [f"{_PARTLY} {n}: {partly[n]}." for n in not_done if n in partly]
    if hist is not None:
        smithy_diagnose.record(hist, "end", left=left, stopped=stopped[:160])
        found = smithy_diagnose.self_check(smithy_diagnose.read(hist), items)
        notes.append("**Self-check:** " + ("nothing found." if not found else "\n- " + "\n- ".join(found)))
        if found:
            steps.info("Self-check: %s", " | ".join(x[:140] for x in found))
    if only is None and plan and orders_entry(str(p.get("change") or p.get("request") or "")):
        new_entries = [r for r in written if re.match(r"(?i)bugfixes/[^/]+$", r) and not (earlier and (earlier / r).is_file())
                       and _BY_CODE not in written[r]]
        rel = f"bugfixes/task-{job_id}.md"
        if not new_entries:
            changed = sorted(r for r in written if r != rel and not (earlier and (earlier / r).is_file() and (
                earlier / r).read_text(encoding="utf-8-sig", errors="replace") == written[r]))
            body = entry_by_code(job_id, items, ticks, changed, ran, sorted(failing_names(sandbox)) if ran else [], aside, partly)
            path = inside(folder, rel)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8")
            written[rel] = body
            if not any(f["path"] == rel for f in plan.get("files", [])):
                plan.setdefault("files", []).append({"path": rel, "purpose": "the bugfixes entry this change orders, written by code",
                                                     "change": "new"})
                _keep_plan(job_id, plan)
            notes.append(f"**The bugfixes entry the request orders wasn't written, so `{rel}` was made by code from what the checks "
                         "found.** It says what was asked and what was shown, not why the code was changed.")
    if only is None and plan:                            # the bugfixes entries this version wrote say only what's true
        short = [re.sub(r"^#+\s*", "", items[n].split("\n")[0])[:120] for n in not_done if n in items]
        for f in plan.get("files", []):
            rel = f["path"]
            if not rel.lower().startswith("bugfixes/") or rel not in written or (earlier and (earlier / rel).is_file()) \
                    or _BY_CODE in written[rel]:
                continue                                 # only an entry new in this version, and not one made by code
            new = corrected_paper(written[rel], ran, len(failing_names(sandbox)) if ran else 0, short)
            if new != written[rel]:
                inside(folder, rel).write_text(new, encoding="utf-8")
                written[rel] = new
                notes.append(f"`{rel}`: it claimed more than the checks found, so what they found is said in it")
    if only is None:
        notes.append(_course_result(ctx, job_id, course, earlier, written, sandbox, hist, stopped, ticks))
        work = smithy_course.work_done(ticks, {n: len(sub_points(items[n])) for n in ticks if n in items}, unmet, ran)
        notes.append(_benchmarks(job_id, hist, problems, sandbox, deciding(left), time.monotonic() - started, course,
                                 work))
    steps.info("Checks clean." if not deciding(left) else "Still not clean after %d round%s: %s.", *(
        () if not deciding(left) else (check_rounds, "" if check_rounds == 1 else "s", "; ".join(deciding(left)))))
    if noted(left):
        steps.info("Noted by the checks (they don't decide): %s.", "; ".join(noted(left)))
    return true_notes(notes, at_start, written, job_id), "\n".join(truth), left


_TEST_CLAIM = re.compile(r"(?i)\b(?:ran|(?:was|were|been)\s+(?:run|executed))\b[^.\n]*\b(?:tests?|suites?)\b"
                         r"|\b(?:tests?|suites?)\b[^.\n]*\b(?:was|were|been)\s+(?:run|executed)\b"
                         r"|\b(?:tests?|suites?)\b[^.\n]*\b(?:pass(?:es|ed)?|succeed(?:s|ed)?)\b|\bpassing tests?\b"
                         r"|\b(?:verified|confirmed|checked|tested) (?:that|by)\b")


_UNCLAIMED = re.compile(r"(?i)\b(?:not|never|no|haven't|hasn't|weren't|wasn't|isn't|aren't|should|must|will|if|when|python|"
                        r"command|expect(?:ed)?)\b")


def claims_tests(text: str) -> bool:
    """A paper of the draft says its tests were run or pass, or that something was verified (a line that says they weren't,
    that tells how to run them, or what should happen, doesn't)."""
    fenced = re.sub(r"(?s)```.*?(?:```|\Z)", "", text)
    return any(_TEST_CLAIM.search(s) and not _UNCLAIMED.search(s)
               for line in fenced.splitlines() for s in re.split(r"(?<=[.;])\s+", re.sub(r"`[^`\n]*`", "x", line)))


_TESTED_HEAD = re.compile(r"(?i)^(?:#+\s*)?(?:[-*]\s+)?(?:\*\*)?(?:tested|tests? run|verified|verification|test results?)"
                          r"(?:\*\*)?\s*(?::\s*(?:\*\*)?|(?=$))(.*)$")


_NEXT_HEAD = re.compile(r"^(?:#+\s|\*\*[A-Z]|[A-Z][\w '/-]{0,40}:(?:\s|$))")


_SAYS_NOT_RUN = re.compile(r"(?i)(?:\b(?:not|nothing|none|no tests?|never)|n['’]t)\b.{0,40}\b(?:run|ran|tested|executed|verified)\b"
                           r"|\bun(?:tested|verified)\b")


_NO_TEST = "no test was run for this version"


_NOT_A_RUN = re.compile(r"(?i)^\s*(?:[-*]\s+)?(?:\*\*)?(?:fix(?:ed)?|cause|noticed|changed?)\b|\bpass(?:es|ed)?\s+(?:a|an|the|its|their|it)\b")


def _tested_end(lines: list[str], i: int, said: str) -> int:
    """Where an entry's "Tested:" part, begun at line i, ends: at the next heading; for a bullet, at the next bullet of its own
    depth or less; for one that says it on its own line, at the next empty line."""
    bullet = re.match(r"(\s*)[-*]\s+(?=\S)", lines[i]) if not lines[i].lstrip().startswith("**") else None
    for j in range(i + 1, len(lines)):
        if _NEXT_HEAD.match(lines[j]):
            return j
        if bullet:
            b = re.match(r"(\s*)(?:[-*]|\d+[.)])\s", lines[j])
            if b and len(b.group(1)) <= len(bullet.group(1)) or lines[j].strip() and not b and not lines[j].startswith((" ", "\t")) \
                    and not lines[j - 1].strip():
                return j
        elif said.strip() and not lines[j].strip() and not re.match(r"\s*(?:[-*]|\d+[.)])\s", (lines[j + 1:] or [""])[0]):
            return j
    return len(lines)


def without_test_claims(text: str) -> str:
    """A bugfixes entry of a version whose tests never ran, without what it says of tests: its "Tested:" part says that none
    was run, and a sentence that claims a run or a pass elsewhere is taken out (task 82). Code blocks, and what says
    plainly that nothing was run, stay."""
    out, skip, fenced = [], 0, False
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.lstrip().startswith("```"):
            fenced = not fenced
        m = None if fenced or i < skip else _TESTED_HEAD.match(line)
        if m:
            end = _tested_end(lines, i, m.group(1))
            part = "\n".join(lines[i + 1:end]).strip() + " " + m.group(1)
            if part.strip() and not _SAYS_NOT_RUN.search(part) or claims_tests(part):
                bullet = re.match(r"\s*[-*]\s+(?=\S)", line) if not line.startswith("**") else None
                out += [bullet.group(0) + "Tested: " + _NO_TEST + "."] if bullet else \
                    ["Tested: " + _NO_TEST + "."] + ([""] if end < len(lines) and lines[end].strip() else [])
                skip = end
                continue
        if i < skip:
            continue
        if not fenced and claims_tests(line):
            # not what the entry says of the fix itself, or "the tests pass a token to it"
            kept = [s for s in re.split(r"(?<=[.;])\s+", line) if not claims_tests(s) or _NOT_A_RUN.search(s)]
            if not kept or not re.search(r"\w", " ".join(kept)):
                continue
            line = " ".join(kept)
        out.append(line)
    return "\n".join(out).rstrip() + "\n"


_FAILED_LINE = "Failing when run:"


_PARTLY = "Only partly missing: change"


def failed_line(failing: set[str], aside: set[str]) -> str:
    """The line the README is told, and checked by: how many tests fail, and which of them are new in this version."""
    new = sorted(set(failing) - set(aside))
    return (f"{_FAILED_LINE} {len(failing)} test{'s' if len(failing) != 1 else ''}; new in this version ({len(new)}): "
            + (", ".join(new) or "none") + ".")


_PASS_CLAIM = re.compile(r"(?i)\*{0,2}\bPASS(?:ED)?\b\*{0,2}\s+for\s+(?:the|all)\b|\ball\s+(?:the\s+)?(?:other\s+)?tests?\s+\*{0,2}"
                         r"(?:must\s+pass|pass(?:es|ed)?|are\s+passing|should\s+pass)\b")


def claims_pass(text: str) -> bool:
    """A README that says what its tests show ("PASS for the 44 tests", "all other tests must pass"), outside code blocks."""
    return any(_PASS_CLAIM.search(s) and not re.search(r"(?i)\b(?:not all|if|when|once|until|unless|before you)\b", s)
               for s in re.split(r"(?<=[.;])\s+|\n", re.sub(r"(?s)```.*?(?:```|\Z)", "", text)))


def corrected_paper(text: str, ran: bool, failing: int, not_done: list[str], top: bool = False) -> str:
    """A bugfixes entry (or, with `top`, a README) with what the checks found said in it, when it claims more: written by
    code, no model, and taken out again when it's no longer so (task 81)."""
    said_before = re.search(rf"(?ms)^(?:> )?{re.escape(_CORRECTED)}.*?(?:\n\s*\n|\Z)", text)
    text = re.sub(rf"(?ms)^(?:> )?{re.escape(_CORRECTED)}.*?(?:\n\s*\n|\Z)", "", text)
    said = []
    clean = text if ran or top else without_test_claims(text)
    if clean.rstrip().splitlines() == text.rstrip().splitlines():      # (line ends aside)
        clean = text
    if not ran and (claims_tests(text) or clean != text or not top and said_before and _NO_TEST in said_before.group(0).lower()):
        said.append(f"{_NO_TEST}, so nothing here about tests run, passing or verified has been shown")
        text = clean
    elif failing and (claims_tests(text) or claims_pass(text)):
        said.append(f"{failing} test{'s' if failing != 1 else ''} failed when they were run")
    if not_done and not top:
        said.append("not done: " + "; ".join(not_done))
    if not said:
        return text
    line = f"{_CORRECTED} " + ". ".join(x[:1].upper() + x[1:] for x in said) + "."
    if not top:
        return text.rstrip() + "\n\n" + line + "\n"
    head, _, rest = text.partition("\n") if text.lstrip().startswith("#") else ("", "", text)
    return (head + "\n\n" if head else "") + "> " + line + "\n\n" + rest.lstrip("\n")


def _keep_plan(job_id: int, plan: dict) -> None:
    """The saved plan with this one's files (a file made by code goes along into the next version)."""
    path = SMITHY.results_dir / f"{job_id:05d}-plan.json"
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        saved["plan"] = plan
        path.write_text(json.dumps(saved, indent=2, ensure_ascii=False), encoding="utf-8")
    except (OSError, ValueError, TypeError, KeyError):
        pass


def true_notes(notes: list[str], at_start: dict[str, str], written: dict[str, str], job_id: int) -> list[str]:
    """The notes, checked against the files as they ended (task 80). A note that's still true is left as it is; none is
    dropped."""
    out = []
    for note in notes:
        if m := re.match(rf"`{re.escape(REQUEST_TESTS)}`: (\d+) tests? added for the \d+ checks?", note):
            had, now = int(m.group(1)), len(re.findall(rf"(?m)^\s+(?:async )?def test_t{job_id}_", written.get(REQUEST_TESTS, "")))
            if now < had:
                note = (f"`{REQUEST_TESTS}`: {had} test{'s were' if had != 1 else ' was'} added for this request's checks, "
                        f"but {'none of them is' if not now else f'only {now} of them are'} in the file now: a later check "
                        "took the rest out.")
        elif (m := re.match(r"`([^`\n]+)`: changed by \d+ edits?;", note)) and m.group(1) in at_start \
                and at_start[m.group(1)] == written.get(m.group(1)):
            note += " (undone since: the file ended as it was before these checks)"
        out.append(note)
    return out


def changes_truth(done: list[int], not_done: list[int], unread: list[int], items: dict[int, str],
                  partly: dict[int, str]) -> str:
    """What the README is told about the numbered changes. One the checklist never answered is unknown, not "NOT done"
    (task 116)."""
    head = lambda n: items[n].split("\n")[0][:160]
    missing = [n for n in not_done if n not in unread]
    text = "Of the numbered changes asked for, these are DONE: " + (", ".join(map(str, done)) or "none") + "."
    if missing:
        text += (" These are NOT done, so don't describe them as done; list them under \"Not done yet\": "
                 + "; ".join(head(n) + (
                     f" [this one is in the files and its other checks were found met; only this isn't: {partly[n]}. Say "
                     "just that; never describe it as not started or not fixed at all]" if n in partly else "")
                     for n in missing))
    if unread:
        text += (" These could not be checked either way (the checker gave no answer): " + "; ".join(map(head, unread))
                 + ". Describe them from the files; never say they are missing, unwritten or not done.")
    return text


def _parent_build(parent_id: int) -> dict | None:
    """An earlier build's plan, files and README (for a new version)."""
    row = SMITHY.get(parent_id)
    if row is None or not row["artifact"] or not Path(row["artifact"]).is_dir():
        return None
    folder = Path(row["artifact"])
    plan_path = SMITHY.results_dir / f"{row['id']:05d}-plan.json"
    try:
        saved = json.loads(plan_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    readme = folder / "README.md"
    return {"row": row, "folder": folder, "plan": saved["plan"], "desc": saved.get("desc", ""),
            "params": json.loads(row["params"] or "{}"),
            "readme": readme.read_text(encoding="utf-8", errors="replace") if readme.exists() else ""}


def _root_of(job_id: int) -> int:
    """The first task of a project's chain of versions (a follow-up's params hold its parent)."""
    seen, cur = set(), int(job_id)
    while cur not in seen:
        seen.add(cur)
        row = SMITHY.get(cur)
        pid = json.loads(row["params"] or "{}").get("parent_id") if row is not None else None
        if not pid:
            break
        cur = int(pid)
    return cur


def stalled(hist: Path | None, cfg: dict) -> str:
    """'' while the Sandbox runs still get better, else why the run stops, in plain words: stall_rounds (default
    smithy_diagnose.STALL_ROUNDS; 0 = off) runs in a row haven't beaten the best one, so the fixes aren't reaching
    the cause and more rounds only spend tokens. What keeps failing, and what the judges said, goes in the result."""
    limit = int(cfg.get("stall_rounds", smithy_diagnose.STALL_ROUNDS) or 0)
    if limit <= 0:
        return ""
    events = smithy_diagnose.read(hist)
    n = smithy_diagnose.rounds_without_gain(events)
    if n < limit:
        return ""
    runs = [e for e in events if e.get("kind") == "sandbox" and e.get("status") in ("passed", "failed")]
    counts = ", ".join(("couldn't load" if e.get("unloaded") else str(smithy_diagnose.run_score(e)[-1])
                        + (f" ({e['passed']} passing)" if e.get("passed") else "")) for e in runs[-(n + 1):])
    return (f"{n} test runs in a row didn't beat the best one (failing checks: {counts}), so the fixes aren't "
            "reaching the cause; the best round's files are kept. A smaller follow-up aimed at the tests still "
            "failing will do better than more of the same (stall_rounds; continue --force runs it again anyway)")


def over_time(hist: Path | None, cfg: dict, now: float | None = None) -> str:
    """'' while this run of the task is within run_hours_max (default 4; 0 = off), else why it stops, in plain
    words. The run starts at the history's last "run" line (task 67)."""
    hours = float(cfg.get("run_hours_max", 4) or 0)
    if hours <= 0:
        return ""
    starts = [e.get("ts", 0) for e in smithy_diagnose.read(hist) if e.get("kind") == "run"]
    if not starts:
        return ""
    spent = ((now or time.time()) - starts[-1]) / 3600
    if spent < hours:
        return ""
    return (f"this run went over its time limit of {hours:g} hours (run_hours_max); the files so far are kept, "
            "and a smaller follow-up will do better than more of the same")


def _course_undo(before: dict[str, str], written: dict[str, str], folder: Path) -> list[str]:
    """Put a round's files back as they were before it (in `written` and on disk); the files put back."""
    back = []
    for rel in list(written):
        if rel not in before:
            try:
                inside(folder, rel).unlink()
            except OSError:
                pass
            del written[rel]
            back.append(rel)
        elif written[rel] != before[rel]:
            inside(folder, rel).write_text(before[rel], encoding="utf-8")
            written[rel] = before[rel]
            back.append(rel)
    return back


def _course_round(course, stage: str, before: dict[str, str], written: dict[str, str], folder: Path,
                  free_tests: set[str], hist: Path | None) -> bool:
    """A fix round's self-check, in code: drift undoes the round and tells the next one why (True); on course says
    so in one plain line (False)."""
    if before == written:
        return False
    why = smithy_course.round_drift(course.yard, before, written, set(free_tests))
    # a file the request keeps went along with the round's other fixes: that file goes back, and the rest is judged
    # without it (task 83)
    kept = {r for r in course.yard.get("keep", []) if r in before and r in written and written[r] != before[r]
            and PurePosixPath(r).name != REQUEST_TESTS}
    if why and kept:
        rest = smithy_course.round_drift(course.yard, before, {r: before[r] if r in kept else t for r, t in written.items()},
                                         set(free_tests))
        if not rest and any(written[r] != before.get(r) for r in written if r not in kept):
            back = _course_undo({r: before[r] for r in kept}, sub := {r: written[r] for r in kept}, folder)
            written.update(sub)
            line = course.drift(stage, why, undone=False, put_back=sorted(back))
            steps.info("%s", line)
            smithy_diagnose.record(hist, "course_drift", stage=stage, why=[w[:200] for w in why[:4]], files=sorted(back))
            return False
    if why:
        back = _course_undo(before, written, folder)
        line = course.drift(stage, why, undone=True)
        steps.info("%s", line)
        smithy_diagnose.record(hist, "course_drift", stage=stage, why=[w[:200] for w in why[:4]], files=back)
        return True
    grew = smithy_course.growth_note(before, written)
    steps.info("%s", course.on_course(stage, grew))
    return False


def _course_whole(course, earlier: Path | None, written: dict[str, str], folder: Path, free_tests: set[str],
                  hist: Path | None) -> bool:
    """Before the Sandbox run: the whole build against the earlier version (what the program could already do).
    Drift: a file the request keeps as it is goes back to the earlier version's; the rest is told to the fix rounds
    and counted (True)."""
    stage = "before the test run"
    if earlier is None or not Path(earlier).is_dir():
        steps.info("%s", course.on_course(stage, "a first version, so there's no earlier ground to hold yet"))
        return False
    before = {}
    for rel in written:
        f = Path(earlier) / rel
        if f.is_file():
            before[rel] = f.read_text(encoding="utf-8-sig", errors="replace")
    after = {r: t for r, t in written.items() if r in before}
    why = smithy_course.round_drift(course.yard, before, after, set(free_tests))
    if not why:
        steps.info("%s", course.on_course(stage))
        return False
    keep = set(course.yard.get("keep", []))
    # test_request.py: the tests that were there go back as they were, those added this task stay (task 80)
    rt = next((r for r in keep if PurePosixPath(r).name == REQUEST_TESTS and r in before and r in written), None)
    if rt:
        keep.discard(rt)
        free = set(course.yard.get("retests", [])) | set(free_tests)
        if smithy_course.altered_code(before[rt], written[rt], free):
            was = _func_nodes(before[rt])
            here = _func_nodes(written[rt])
            fixed = written[rt]
            turned = {n: textwrap.dedent(_source_with_decorators(before[rt], was[n])) for n in was
                      if n in here and n not in free and ast.dump(was[n]) != ast.dump(here[n])}
            try:
                fixed = replace_funcs(fixed, turned) if turned else fixed
                still = smithy_course.altered_code(before[rt], fixed, free)
            except (SyntaxError, ValueError):
                still = ["it"]
            if still:
                keep.add(rt)                           # a lost test, or lines outside the tests: the earlier file again
            elif fixed != written[rt]:
                inside(folder, rt).write_text(fixed, encoding="utf-8")
                written[rt] = fixed
                steps.info("%s: %s put back as the earlier version had it; the tests added this task stay.", rt,
                           ", ".join(sorted(turned)))
    back = _course_undo({r: before[r] for r in written if r in keep and r in before},
                        {r: written[r] for r in written if r in keep and r in before}, folder)
    for r in back:
        written[r] = before[r]
    line = course.drift(stage, why, undone=False)
    if back:
        line += " Put back as the earlier version had " + ("them" if len(back) > 1 else "it") + ": " + ", ".join(back) + "."
        course.lines[-1] = line
    steps.info("%s", line)
    smithy_diagnose.record(hist, "course_drift", stage=stage, why=[w[:200] for w in why[:4]], files=back)
    return True


def _course_result(ctx, job_id: int, course, earlier: Path | None, written: dict[str, str], sandbox: dict,
                   hist: Path | None, stopped: str, ticks: dict | None = None) -> str:
    """The last checkpoint, before the result: whether the changes asked for are in, by code, not by a model's word
    (task 80); only then a short model check of everything this task changed against the
    project's purpose (a note only), and the task's self-check lines for the person."""
    before = {}
    if earlier is not None and Path(earlier).is_dir():
        for rel in written:
            f = Path(earlier) / rel
            if f.is_file():
                before[rel] = f.read_text(encoding="utf-8-sig", errors="replace")
    state, why = ("unanswered", "")
    missing = sorted(n for n, (s, _) in (ticks or {}).items() if s != "DONE")
    if missing:
        state, why = "not done", (f"{len(missing)} of the {len(ticks)} changes asked for "
                                  f"{'is' if len(missing) == 1 else 'are'} not in the files yet "
                                  f"({', '.join(map(str, missing))})")
    elif earlier is not None and not ticks and before and all(written[r] == t for r, t in before.items()) \
            and set(written) <= set(before):
        state, why = "nothing changed", ""
    elif job_id and not stopped:
        state, why = smithy_course.model_check(ctx, course.yard, "What this task changed",
                                               smithy_course.changes_summary(
                                                   before, written, given=set(course.yard.get("given", ()))))
    course.checkpoints += 1
    by = "by code" if state in ("not done", "nothing changed") else "a short model check, a note only"
    course.note(f"Self-check before the result ({by}): {state}" + (f": {why}" if why else ""))
    steps.info("%s", course.lines[-1])
    smithy_diagnose.record(hist, "course_end", state=state, drifts=course.drifts, undone=course.undone)
    held = course.yard.get("held_tests", [])
    fails = failing_names(sandbox) if sandbox.get("status") in ("passed", "failed") else None
    if held and fails is not None:
        lost = sorted(set(held) & fails)
        ground = (f"{len(held) - len(lost)} of the {len(held)} tests the earlier version passed still pass"
                  + (f"; these don't: {', '.join(lost[:8])}" if lost else ""))
    elif held:
        ground = f"the {len(held)} tests the earlier version passed weren't run this time"
    else:
        ground = "a first version, or the earlier version's test run isn't known: no earlier ground to compare"
    return ("**Self-checks (the long-term course):** " + ground + f"; {course.drifts} drift"
            + ("s" if course.drifts != 1 else "") + f", {course.undone} round" + ("s" if course.undone != 1 else "")
            + " undone.\n- " + "\n- ".join(course.lines[-12:]))


# -- the best round, and the earlier version's passing tests: a worse round never stands (task 67)
def failing_names(sandbox: dict) -> set[str]:
    """The tests that failed in a Sandbox run, by name (the test file's name when no name could be read)."""
    return {name for t, st in sandbox.get("tests", {}).items() if st != "passed"
            for name in (smithy_diagnose.assertions(sandbox.get("full", {}).get(t, sandbox.get("output", {}).get(t, "")))
                         or {t: ""})}


def keeps_enough(old: str, body: str) -> bool:
    """A whole rewrite is kept only when it's at least 80% of the old file (half for a file under 2,000 characters):
    "keeping what works" doesn't cut a third of a file (task 92)."""
    a, b = len((old or "").strip()), len((body or "").strip())
    return b >= (a // 2 if a < 2000 else a * 4 // 5)


def files_failing(sandbox: dict) -> int:
    """How many test files didn't pass in a Sandbox run."""
    return sum(st != "passed" for st in sandbox.get("tests", {}).values())


def save_best(base: Path, job_id: int, folder: Path, rels: list[str], failing: int, lost: int = 0, unloaded: int = 0,
              files: int = 0, passed: int = 0) -> None:
    """The files of the best round so far, kept in `<id>-best` beside the task's results. In best.json: `failing` is
    the failing checks, `files_failing` the test files, `unloaded` the test files that couldn't load."""
    best = base / f"{job_id:05d}-best"
    shutil.rmtree(best, ignore_errors=True)
    for rel in rels:
        src = folder / rel
        if src.is_file():
            (best / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, best / rel)
    best.mkdir(parents=True, exist_ok=True)
    (best / "best.json").write_text(json.dumps({"failing": failing, "files_failing": files, "unloaded": unloaded,
                                                "lost": lost, "passed": passed, "at": time.time()}), encoding="utf-8")


def load_best(base: Path, job_id: int) -> tuple[int, Path] | None:
    best = base / f"{job_id:05d}-best"
    try:
        return int(json.loads((best / "best.json").read_text(encoding="utf-8"))["failing"]), best
    except (OSError, ValueError, KeyError, TypeError):
        return None


def best_unloaded(base: Path, job_id: int) -> int:
    """How many test files couldn't load in the best round (0 when not saved: older best rounds)."""
    try:
        return int(json.loads((base / f"{job_id:05d}-best" / "best.json").read_text(encoding="utf-8")).get("unloaded", 0))
    except (OSError, ValueError, TypeError, AttributeError):
        return 0


def best_lost(base: Path, job_id: int) -> int:
    """How many of the earlier version's passing tests the best round failed (0 when not saved: older best rounds)."""
    try:
        return int(json.loads((base / f"{job_id:05d}-best" / "best.json").read_text(encoding="utf-8")).get("lost", 0))
    except (OSError, ValueError, TypeError, AttributeError):
        return 0


def against_best(base: Path, job_id: int, unloaded: int, lost: int, failing: int, passed: int) -> int:
    """How a round compares with the best one saved: -1 better (or there is none), 0 the same, 1 worse. Files that
    couldn't load first, then the earlier version's tests it lost, then `smithy_diagnose.rank_of`."""
    best = load_best(base, job_id)
    if best is None:
        return -1
    try:
        was = int(json.loads((best[1] / "best.json").read_text(encoding="utf-8"))["passed"])
    except (OSError, ValueError, KeyError, TypeError):
        was = passed = 0                              # a best round saved before passes were kept: failures only
    now = smithy_diagnose.rank_of(unloaded, failing, passed)
    then = smithy_diagnose.rank_of(best_unloaded(base, job_id), best[0], was)
    a, b = (now[0], lost, *now[1:]), (then[0], best_lost(base, job_id), *then[1:])
    return (a > b) - (a < b)


def restore_best(best: Path, folder: Path, rels: list[str]) -> list[str]:
    """Put the best round's files back (only those that differ now); the names put back."""
    back = []
    for rel in rels:
        src = best / rel
        if src.is_file() and (not (folder / rel).is_file() or (folder / rel).read_bytes() != src.read_bytes()):
            shutil.copyfile(src, folder / rel)
            back.append(rel)
    return back


def protected_tests(parent_folder: Path | None, failing_then: set[str] | None) -> set[str]:
    """The test functions of the earlier version that passed at its last Sandbox run: its test files' test_ names
    less those that failed then. Empty when that run isn't known (nothing is protected on a guess)."""
    if parent_folder is None or failing_then is None or not Path(parent_folder).is_dir():
        return set()
    names: set[str] = set()
    for f in Path(parent_folder).rglob("*.py"):
        if smithy_sandbox.is_test(f.name):
            try:
                names |= {n.name for n in ast.walk(ast.parse(f.read_text(encoding="utf-8", errors="replace")))
                          if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test")}
            except SyntaxError:
                continue
    return names - failing_then


def tested_version(base: Path, parent_id: int) -> int:
    """The task whose last Sandbox run says what was failing before a follow-up of `parent_id`: the parent itself, or,
    when the parent was adopted (built outside The Smithy: smithy_adopt.py, no Sandbox run of its own), the nearest
    earlier version that has one (task 94)."""
    seen, pid = set(), int(parent_id)
    while pid and pid not in seen:
        seen.add(pid)
        if any(e.get("kind") == "sandbox" for e in smithy_diagnose.read(base / f"{pid:05d}-history.jsonl")):
            return pid
        row = SMITHY.get(pid)
        params = json.loads(row["params"] or "{}") if row else {}
        if "adopted" not in params or not params.get("parent_id"):
            break
        pid = int(params["parent_id"])
    return int(parent_id)


def parent_failing(base: Path, parent_id: int) -> set[str] | None:
    """The tests that failed at the earlier task's last Sandbox run (None if it had none)."""
    runs = [e for e in smithy_diagnose.read(base / f"{parent_id:05d}-history.jsonl") if e.get("kind") == "sandbox"]
    return set(runs[-1].get("failing") or []) if runs else None


def earlier_fail_lines(base: Path, parent_id: int, folder: Path | None) -> dict[str, int]:
    """{test: which of its own lines failed} at the earlier task's last Sandbox run: from its history, or (a task from before
    the history kept it) from the report its result quotes."""
    runs = [e for e in smithy_diagnose.read(base / f"{parent_id:05d}-history.jsonl") if e.get("kind") == "sandbox"]
    if runs and isinstance(runs[-1].get("at"), dict):
        return {k: v for k, v in runs[-1]["at"].items() if isinstance(v, int)}
    lines = smithy_baseline.test_lines(folder, smithy_sandbox.is_test)
    for name in ("followup", "build", "project"):
        try:
            text = (base / f"{parent_id:05d}-{name}.md").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        return smithy_baseline.fail_lines(text.split("**Tests in a throwaway Windows Sandbox:**")[-1], lines)
    return {}


def named_in_words(text: str, rels: list[str], least: int = 5) -> set[str]:
    """The files whose own distinctive name-word is in the text: "the confusion detector" names
    academy_confusion.py. Words every file shares ("academy") and short ones don't count (task 68)."""
    parts = {r: set(re.findall(r"[a-z]+", Path(r).stem.lower())) for r in rels}
    shared = set.intersection(*parts.values()) if len(parts) > 1 else set()
    words = set(re.findall(r"[a-z]+", text.lower()))
    return {r for r, ws in parts.items() if any(len(w) >= least and w not in shared and w in words for w in ws)}


def regression_files(folder: Path, earlier: Path, rels: list[str], named: set[str]) -> list[str]:
    """The code files this version changed that the request doesn't name, to go back to the earlier version's."""
    out = []
    for rel in rels:
        old, new = Path(earlier) / rel, folder / rel
        if rel not in named and not smithy_langs.is_test(rel) and old.is_file() and new.is_file() \
                and old.read_bytes() != new.read_bytes():
            out.append(rel)
    return out
