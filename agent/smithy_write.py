"""The Smithy's write stage: asking a model for a whole file or for edits, and applying the edits.

- `_file_messages` asks for one whole file; `_edit_messages` asks for edits to a long one (EDIT_FORMAT).
- `apply_edits` puts each edit in at the one place its old text occurs, or says why it couldn't.
- The guards after an edit: quoted text kept, no new misspellings, paths kept on the program's own base folder, no
  function left half-written, nothing used elsewhere taken away (`dropped_uses`), no new unused names.
- `_edit_file` runs one round of edits on a file, with one retry for missed edits.
Nothing here decides whether a build is complete: that is the tests' job (smithy_jobs, `_verify_build`).
"""
from __future__ import annotations

import ast
import difflib
import json
import logging
import re
import textwrap
import time
from pathlib import Path, PurePosixPath

import smithy_diagnose
import worker_cloud
import worker_shared
from smithy_prompts import JOOMLA, SYSTEM
from worker_queue import SMITHY
from worker_shared import redact

log = logging.getLogger("worker")
steps = logging.getLogger("worker.step")     # plain step lines (Progress window, Othos's Task Mode)

# the file types whose blocks are marked with braces (an edit's indentation isn't checked in these)
_BRACES = {".cs", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".php", ".ps1", ".psm1", ".css", ".scss", ".java", ".c", ".h"}

def _signatures(text: str) -> dict[str, tuple[set[str], bool]] | None:
    """Module-level functions (and classes, by their __init__) -> (parameter names, takes **kwargs); None when the
    text doesn't parse."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return None
    out: dict[str, tuple[set[str], bool]] = {}
    for n in tree.body:
        f = n
        if isinstance(n, ast.ClassDef):
            f = next((b for b in n.body if isinstance(b, (ast.FunctionDef, ast.AsyncFunctionDef))
                      and b.name == "__init__"), None)
            if f is None:
                out[n.name] = (set(), True)                 # no __init__ of its own: nothing to check
                continue
        elif not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        a = f.args
        out[n.name] = ({x.arg for x in a.posonlyargs + a.args + a.kwonlyargs}, a.kwarg is not None)
    return out


def _calls_into(text: str, stem: str) -> list[tuple[str, set[str], int]]:
    """Calls in `text` to functions of the module `stem` (from stem import f / import stem; stem.f(...)):
    (function name, keyword names passed, line)."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    names: dict[str, str] = {}                              # local name -> the function's name in stem
    mods: set[str] = set()                                  # local names of the module itself
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and n.module == stem and not n.level:
            for al in n.names:
                names[al.asname or al.name] = al.name
        elif isinstance(n, ast.Import):
            for al in n.names:
                if al.name == stem:
                    mods.add(al.asname or al.name)
    out = []
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call):
            continue
        fn = None
        if isinstance(n.func, ast.Name) and n.func.id in names:
            fn = names[n.func.id]
        elif isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name) and n.func.value.id in mods:
            fn = n.func.attr
        if fn:
            out.append((fn, {k.arg for k in n.keywords if k.arg}, n.lineno))
    return out


def dropped_uses(rel: str, old: str, new: str, others: dict[str, str]) -> list[str]:
    """What an edit to the Python file `rel` takes away that another file still uses: a function it imports that's
    gone, or a parameter it passes by name that the function no longer takes (none: []). Only what changed counts:
    a call that was already wrong before the edit isn't blamed on it (task 69)."""
    if new == old or not rel.lower().endswith(".py"):
        return []
    before, after = _signatures(old), _signatures(new)
    if before is None or after is None:
        return []                                           # the parse check speaks for a file that doesn't parse
    stem = PurePosixPath(rel).with_suffix("").as_posix().replace("/", ".")
    found: dict[str, list[int]] = {}                       # what's taken away, in which file -> its lines
    for other, text in sorted(others.items()):
        if other == rel or not other.lower().endswith(".py"):
            continue
        for fn, kws, line in _calls_into(text, stem):
            if fn not in before:
                continue
            if fn not in after:
                found.setdefault(f"{fn}() is gone, but {other} calls it", []).append(line)
                continue
            had, had_kw = before[fn]
            has, has_kw = after[fn]
            lost = sorted(k for k in kws if (k in had or had_kw) and k not in has and not has_kw)
            if lost:
                found.setdefault(f"{fn}() no longer takes {', '.join(lost)}, but {other} passes "
                                 + ("it" if len(lost) == 1 else "them"), []).append(line)
    return [f"{what} (line{'s' if len(ls) > 1 else ''} {', '.join(map(str, sorted(set(ls))[:6]))}"
            + (", ..." if len(set(ls)) > 6 else "") + ")" for what, ls in found.items()]


# Windows' own C# compiler (.NET Framework csc.exe, used by the Smithy's and Firestarter's apps) only
# knows C# 5.
CSHARP5 = (" It's compiled with the C# compiler that comes with Windows (.NET Framework csc.exe), which only "
           "knows C# 5: no $\"...\" strings (use string.Format or +), no ?. or ?? =, no => bodies on methods or "
           "properties, no nameof, no tuples, no out var, no using static.")
_WINDOWS_CSC = re.compile(r"csc(?:\.exe)?\b|\.NET Framework|Framework64|compiler that comes with Windows", re.I)


def stable_start(paths, plan: dict) -> list[str]:
    """`paths` with the files this version leaves as they are first, then the files it changes, each group in the
    order given (the order they were written, which only grows). A step's start is then the same from one step to the
    next up to the first file that changes, which a provider's prompt cache and this PC's server can reuse."""
    changed = {f.get("path") for f in plan.get("files", []) if f.get("change") not in ("same", None)}
    return sorted(paths, key=lambda r: r in changed)


def _file_messages(p: dict, desc: str, plan: dict, rel: str, written: dict[str, str], budget: int,
                   old: str | None) -> list[dict]:
    flavour = ("\n\n" + JOOMLA) if p.get("joomla") else ""
    listing = "\n".join(f"- {f['path']}: {f['purpose']}" for f in plan["files"])
    purpose = next((f["purpose"] for f in plan["files"] if f["path"] == rel), "")
    md = rel.lower().endswith(".md")
    context, used = {}, 0
    for path, body in reversed(list(written.items())):            # the most recent files first
        piece = f"--- {path} ---\n{body}"
        if used + len(piece) > budget:
            context[path] = f"--- {path} --- (written; too long to show here)"
            continue
        context[path] = piece
        used += len(piece)
    msgs = [{"role": "system", "content": SYSTEM + flavour},
            {"role": "user", "content": f"The project: {redact(p['request'])}\n\nThe design:\n{desc[:4000]}\n\n"
                                        f"All its files:\n{listing}"}]
    if context:
        msgs.append({"role": "user", "content": "Files already written:\n" + "\n\n".join(
            context[r] for r in stable_start(reversed(list(context)), plan))})
    if old is not None:
        msgs.append({"role": "user", "content": f"The earlier version of {rel}:\n{old[:budget // 2]}\n\n"
                                                f"The change wanted: {redact(p.get('change', ''))}"})
    msgs.append({"role": "user", "content":
                 f"Now write the complete file {rel} ({purpose})."
                 + (CSHARP5 if rel.lower().endswith(".cs") and _WINDOWS_CSC.search(
                     # the request, this version's change, the design, the earlier version of this file
                     # and the files written so far (a build script naming csc.exe): any of them
                     " ".join([str(p.get("request", "")), str(p.get("change", "")), desc, old or ""]
                              + list(written.values()))) else "") + " " +
                 ("Reply with only the file's text, no outer code fence." if md else
                  "Reply with only one fenced code block that holds the whole file, nothing before or after it.")})
    return msgs


# ---------------------------------------------------------------- builds: editing a long file
# A long file in a new version is changed by find/replace pairs that the Smithy applies itself, so
# lines the model wasn't asked to change can't change (a long file sent back whole comes back rewritten).
EDIT_FORMAT = ("Reply with only the edits, each one in exactly this form:\n"
               "<<<<<<< FIND\n(lines copied exactly from the current file, enough to be found only once)\n"
               "=======\n(the lines that replace them; nothing here deletes them)\n>>>>>>> REPLACE\n"
               "Copy the FIND lines character for character, with their indentation. Keep each edit small. "
               "To add new lines, FIND the line just before where they go and REPLACE it with that same line "
               "followed by the new ones. Don't send the whole file. If your answer has to be JSON, send "
               "{\"edits\": [{\"find\": ..., \"replace\": ...}]} with the same FIND and REPLACE text.")
_EDIT = re.compile(r"<<<<<<< FIND[ \t]*\n([\s\S]*?)\n=======[ \t]*\n([\s\S]*?)\n?>>>>>>> REPLACE")


# the edits as an answer shape (worker_shared.answer_shape): where the model is held to it, every answer is a
# list of find/replace pairs, never prose or a broken block (checkers plan phase 2)
EDITS_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["edits"],
                "properties": {"edits": {"type": "array", "items": {
                    "type": "object", "additionalProperties": False, "required": ["find", "replace"],
                    "properties": {"find": {"type": "string"}, "replace": {"type": "string"}}}}}}


def parse_edits(text: str) -> list[tuple[str, str]]:
    """The (find, replace) pairs in a reply, in order: {"edits": [...]} JSON, or FIND/REPLACE blocks."""
    t = text.strip()
    if t.startswith("{"):
        try:
            data = json.loads(t)
        except ValueError:
            data = None
        if isinstance(data, dict) and isinstance(data.get("edits"), list):
            return [(str(e["find"]).replace("\r\n", "\n"), str(e["replace"]).replace("\r\n", "\n"))
                    for e in data["edits"] if isinstance(e, dict) and "find" in e and "replace" in e
                    and str(e["find"]).strip()]
    return [(m.group(1), m.group(2)) for m in _EDIT.finditer(text.replace("\r\n", "\n"))]


_STRAY_OPEN = re.compile(r"\A\s*```[\w#+.-]*[ \t]*\n")
_STRAY_CLOSE = re.compile(r"\n[ \t]*```[ \t]*\s*\Z")


def stray_fence(rel: str, body: str) -> str:
    """A code file without a chat fence line left at its very start or end (task 130: the reply was cut off, so
    "```javascript" stayed as line 1; nothing loaded, and the errors pointed far from it). Markdown is left alone, and
    so is a ``` anywhere else: inside a string or a template literal it's the code's own."""
    if rel.lower().endswith(".md"):
        return body
    out = _STRAY_OPEN.sub("", body, count=1)
    end = _STRAY_CLOSE.search(out)
    if end and out[:end.start()].count("`") % 2 == 0:          # not the close of a template literal
        out = out[:end.start()] + "\n"
    return out


def fence_note(rel: str, reply: str, body: str) -> str:
    """What the result says when a reply's unclosed fence line was taken out of the file it became."""
    if rel.lower().endswith(".md") or reply.count("```") % 2 == 0 or body.count("```") >= reply.count("```"):
        return ""
    steps.info("%s: a stray ``` formatting line was taken out.", rel)
    return f"`{rel}`: a stray ``` formatting line was taken out"


def _unfence(part: str) -> str:
    """A ``` fence line wrapped around an edit's FIND or REPLACE, taken off (task 40)."""
    lines = part.split("\n")
    if lines and re.fullmatch(r"[ \t]*```[\w#+.-]*[ \t]*", lines[0]):
        lines = lines[1:]
        if lines and re.fullmatch(r"[ \t]*```[ \t]*", lines[-1]):
            lines = lines[:-1]
    return "\n".join(lines)


def _find_once(body: str, find: str) -> tuple[int, int] | str:
    """Where `find` is in `body`, as (start, end); or why it can't be used. Exact first; then line by
    line ignoring spaces at the ends of lines (models often get indentation or trailing spaces wrong).
    It has to be found exactly once."""
    if not find.strip():
        return "the FIND part is empty"
    if len(re.sub(r"[^A-Za-z0-9]", "", find)) < 3:              # e.g. a bare ``` fence as the anchor
        return "its FIND text is too short to be sure where it goes (include the line above it)"
    lines = body.split("\n")

    def twice(line_nums: list[int]) -> str:
        # say where each copy is, with the line above it, so the next try can pick the right one
        where = "; ".join(f"line {i + 1}, below \"{next((l.strip() for l in reversed(lines[:i]) if l.strip()), '')[:70]}\""
                          for i in line_nums[:4])
        return (f"its FIND text is in the file {len(line_nums)} times ({where}): start the FIND with the line "
                "above the one you mean")

    n = body.count(find)
    if n == 1:
        i = body.index(find)
        return i, i + len(find)
    if n > 1:
        return twice([body.count("\n", 0, m.start()) for m in re.finditer(re.escape(find), body)])
    want = [l.strip() for l in find.strip("\n").split("\n")]
    starts = [0]
    for l in lines:
        starts.append(starts[-1] + len(l) + 1)
    hits = [i for i in range(len(lines) - len(want) + 1)
            if all(lines[i + k].strip() == want[k] for k in range(len(want)))]
    if len(hits) == 1:
        i = hits[0]
        return starts[i], starts[i + len(want)] - 1                 # whole lines, without the last newline
    if len(hits) > 1:
        return twice(hits)
    if "[REDACTED]" in find:              # the model saw the file with a value hidden: match it as shown
        hits = [i for i in range(len(lines) - len(want) + 1)
                if all(redact(lines[i + k]).strip() == want[k] for k in range(len(want)))]
        if len(hits) == 1:
            i = hits[0]
            return starts[i], starts[i + len(want)] - 1
        if len(hits) > 1:
            return twice(hits)
    return "its FIND text isn't in the file"


def _reindent(repl: str, indent: str, first_has_it: bool) -> str:
    """REPLACE lines that came back at the left margin get the indentation of the line they replace
    (brace languages only).
    C# / C preprocessor lines (#if, #region) stay at the margin."""
    out = []
    for i, l in enumerate(repl.split("\n")):
        if l.strip() and not l[:1].isspace() and not l.startswith("#") and not (i == 0 and first_has_it):
            l = indent + l
        out.append(l)
    return "\n".join(out)


_ELSEWHERE = "its FIND text is from "
NEAR_LINES = 15


def _occurrences(body: str, find: str) -> list[tuple[int, int]]:
    """Every place `find` is in `body`, as (start, end): exact copies, else line by line ignoring spaces at the
    ends of lines (as _find_once matches)."""
    if body.count(find) > 1:
        return [(m.start(), m.end()) for m in re.finditer(re.escape(find), body)]
    lines = body.split("\n")
    want = [l.strip() for l in find.strip("\n").split("\n")]
    starts = [0]
    for l in lines:
        starts.append(starts[-1] + len(l) + 1)
    return [(starts[i], starts[i + len(want)] - 1) for i in range(len(lines) - len(want) + 1)
            if all(lines[i + k].strip() == want[k] for k in range(len(want)))]


_QUOTED = re.compile(r'"((?:[^"\\\n]|\\.){8,})"')
_QUOTE_WORD = re.compile(r"[\w\\/-]+(?:\.[\w\\/-]+)*")     # file names keep their dots, a sentence's end doesn't


def keep_quotes(find: str, repl: str, known: str) -> tuple[str, list[tuple[str, str]]]:
    """A quoted text the edit retyped with one word misspelt gets its original back: (REPLACE, [(new, old)])
    (task 59). Only one word changed, a
    small change to that word, and the new word in nothing the model was given (`known`: its messages), so a
    change the request asks for ("say start-othos.bat") is never undone."""
    if not known:
        return repl, []
    olds = _QUOTED.findall(find)
    put_back = []
    for new in dict.fromkeys(_QUOTED.findall(repl)):
        if new in olds:
            continue
        for old in olds:
            words = None if f'"{old}"' in repl else _misspelt(old, new, known)
            if words and repl.count(words[0]) == new.count(words[0]):     # used elsewhere in the edit: a rename
                repl = repl.replace(f'"{new}"', f'"{old}"')
                put_back.append(words)
                break
    return repl, put_back


def _misspelt(old: str, new: str, known: str) -> tuple[str, str] | None:
    """(new word, old word) when `new` is `old` with one word slightly changed into a word `known` doesn't have."""
    a, b = _QUOTE_WORD.findall(old), _QUOTE_WORD.findall(new)
    ops = [o for o in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes() if o[0] != "equal"]
    if len(ops) != 1 or ops[0][0] != "replace" or ops[0][2] - ops[0][1] != 1 or ops[0][4] - ops[0][3] != 1:
        return None
    was, now = a[ops[0][1]], b[ops[0][3]]
    if now.lower() == was.lower() or "$" in new:      # a capital, or a PowerShell variable renamed inside the quotes
        return None
    # a slip changes a letter or two; a word grown or cut at an end (sensitive -> insensitive, a folder put in
    # front) or only its punctuation changed (unknownterm -> unknown-term) is meant
    if (was in now or now in was or abs(len(now) - len(was)) > 2
            or re.sub(r"[\W_]", "", now).lower() == re.sub(r"[\W_]", "", was).lower()):
        return None
    if difflib.SequenceMatcher(None, was, now).ratio() >= 0.75 and now not in known and new.replace(now, was) == old:
        return now, was
    return None


def misspelt_since(folder: Path, before: Path, rels: list[str], asked: str) -> list[str]:
    """Quoted texts that, since the version this one was built from (`before`), have one word slightly changed
    into a word neither the request nor that version has: one an earlier run made, which the edit-time guard never
    saw (task 59)."""
    problems = []
    for rel in rels:
        old_path, new_path = before / rel, folder / rel
        if not old_path.is_file() or not new_path.is_file():
            continue
        old_text = old_path.read_text(encoding="utf-8-sig", errors="replace")
        new_text = new_path.read_text(encoding="utf-8-sig", errors="replace")
        olds = set(_QUOTED.findall(old_text))
        news = set(_QUOTED.findall(new_text))
        gone = [o for o in olds if o not in news]
        for m in _QUOTED.finditer(new_text):
            if m.group(1) in olds:
                continue
            words = next((w for o in gone if (w := _misspelt(o, m.group(1), asked + "\n" + old_text))), None)
            # a word the new code uses outside this text too is a rename, not a slip
            if words and new_text.count(words[0]) == m.group(1).count(words[0]):
                line = new_text.count("\n", 0, m.start()) + 1
                problems.append(f"{rel} line {line}: this quoted text says {words[0]}, which was {words[1]} in the "
                                f"version before, and nothing asks for {words[0]}: put {words[1]} back")
    return problems


_PATH_FROM = re.compile(r'\b(?:Path\.Combine|os\.path\.join|Join-Path)\(?\s*(\$?\w+)\s*,\s*["\']([^"\'\\/]+)["\']')


def paths_off_base(folder: Path, before: Path, rels: list[str], asked: str) -> list[str]:
    """A path the request names built from a folder that the version before only ever took through one subfolder
    (Path.Combine(targetFolder, "state") where the program's files are under targetFolder\\agent; task 59). Only for a
    first folder the request names in a path ("state\\..."), and never for one the version
    before used too."""
    used: dict[str, set[str]] = {}
    counts: dict[str, int] = {}
    for p in before.rglob("*"):
        if p.is_file() and p.suffix.lower() in (".cs", ".py", ".ps1", ".psm1"):
            for base, seg in _PATH_FROM.findall(p.read_text(encoding="utf-8-sig", errors="replace")):
                used.setdefault(base, set()).add(seg)
                counts[base] = counts.get(base, 0) + 1
    problems = []
    for rel in rels:
        path = folder / rel
        if not path.is_file() or path.suffix.lower() not in (".cs", ".py", ".ps1", ".psm1"):
            continue
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        for m in _PATH_FROM.finditer(text):
            base, seg = m.group(1), m.group(2)
            only = used.get(base, set())
            if (len(only) != 1 or counts[base] < 2 or seg in only
                    or not re.search(rf"(?<![\w-]){re.escape(seg)}[\\/]", asked)):
                continue
            sub = next(iter(only))
            line = text.count("\n", 0, m.start()) + 1
            problems.append(f"{rel} line {line}: {seg} is built straight from {base}, but the version before only "
                            f"ever took {base} through \"{sub}\" ({counts[base]} times), where the program's own files "
                            f"are: build the request's {seg}\\ path inside {base}\\{sub} the same way")
    return problems


def whole_function_end(body: str, a: int, b: int, repl: str) -> tuple[int, str] | None:
    """(where the old function ends, its name) when the FIND at body[a:b] is the start of a Python function (its def
    line, maybe its docstring) but not all of it, and the REPLACE is a whole function of the same name with a body of
    its own: the old body would stay below the new one. None otherwise (fix 9m, task 97). apply_edits refuses such an
    edit and asks again; it never widens the FIND to this end (fix 9p, task 99: a REPLACE that was only the new start
    looks the same)."""
    try:
        tree = ast.parse(body)
        new = ast.parse(textwrap.dedent(repl))
    except (SyntaxError, ValueError):
        return None
    starts = [0]
    for line in body.splitlines(keepends=True):
        starts.append(starts[-1] + len(line))

    def at(lineno: int, col: int = 0) -> int:
        return starts[lineno - 1] + col if 0 < lineno <= len(starts) - 1 else len(body)

    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        def_at, end = at(fn.lineno, fn.col_offset), at((fn.end_lineno or fn.lineno) + 1)
        if not (a <= def_at < b < end) or body[b:end].strip() == "":
            continue
        got = [n for n in new.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == fn.name]
        stmts = [s for s in (got[0].body if got else []) if not (isinstance(s, ast.Expr) and isinstance(
            getattr(s, "value", None), ast.Constant) and isinstance(s.value.value, str))]
        if not stmts:
            return None                                 # REPLACE is a new def line (and docstring) only: as asked
        try:                                            # the same code the FIND's own part has: def/docstring only
            part = ast.parse(textwrap.dedent(body[def_at - fn.col_offset:b]) + "\n")
            had = [s for s in part.body[0].body if not (isinstance(s, ast.Expr) and isinstance(
                getattr(s, "value", None), ast.Constant) and isinstance(s.value.value, str))] \
                if part.body and isinstance(part.body[0], (ast.FunctionDef, ast.AsyncFunctionDef)) else None
        except (SyntaxError, ValueError, IndexError):
            had = None
        if had is not None and [ast.dump(s) for s in had] == [ast.dump(s) for s in stmts]:
            return None
        # end at the old function's last character, its line break kept unless FIND took the line break too
        last = end - 1 if end > 0 and body[end - 1] == "\n" and not body[b - 1:b] == "\n" else end
        return last, fn.name
    return None


def left_body_problems(rel: str, text: str, earlier: str | None = None) -> list[str]:
    """A bare string after a function body's first statement: a docstring left behind when an edit replaced the start
    of the function and its old body stayed below the new one (fix 9m, task 97).
    One the earlier version's file has at the same place in the same function is left alone."""
    def strays(src: str) -> list[tuple[str, int, str]]:
        try:
            tree = ast.parse(src)
        except SyntaxError:
            return []
        out = []
        for fn in ast.walk(tree):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for s in fn.body[1:]:
                    if isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant) and isinstance(s.value.value, str) \
                            and "\n" in s.value.value.strip("\n"):
                        out.append((fn.name, s.lineno, s.value.value.strip()[:60]))
        return out
    old = {(n, t) for n, _, t in strays(earlier)} if earlier else set()
    return [f"{rel} line {ln}: a second docstring inside {name}() (\"{t[:40]}...\"): an edit replaced the start of "
            f"{name}() and left its old body below the new one; take out the old docstring and body"
            for name, ln, t in strays(text) if (name, t) not in old]


_F841 = re.compile(r"^(?P<rel>\S.*?) line (?P<line>\d+): F841 Local variable `(?P<var>[^`]+)`")


def _function_at(tree: ast.AST, line: int) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    """The innermost function holding `line`."""
    best = None
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and fn.lineno <= line <= (fn.end_lineno or 0) \
                and (best is None or fn.lineno >= best.lineno):
            best = fn
    return best


def lost_use(problem: str, text: str, earlier: str | None) -> bool:
    """True when an unused variable (F841) is one the earlier version's function of the same name used: the code
    that used it was lost, so it's a build problem, not a stray variable (fix 9q, task 99)."""
    m = _F841.match(problem)
    if not m or not earlier:
        return False
    try:
        new, old = ast.parse(text), ast.parse(earlier)
    except (SyntaxError, ValueError):
        return False
    fn = _function_at(new, int(m["line"]))
    if fn is None:
        return False
    was = [f for f in ast.walk(old) if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) and f.name == fn.name]
    return any(isinstance(n, ast.Name) and n.id == m["var"] and isinstance(n.ctx, ast.Load)
               for f in was for n in ast.walk(f))


_NO_UNUSED = re.compile(r"(?i)\bno unused variables?\b")


def new_unused(problem: str, text: str, earlier: str | None) -> bool:
    """True when an unused variable (F841) is new in this task: the earlier version's function of the same name never
    set it, or there was no such function or file (fix 9z, task 100)."""
    m = _F841.match(problem)
    if not m:
        return False
    try:
        fn = _function_at(ast.parse(text), int(m["line"]))
        old = ast.parse(earlier) if earlier else None
    except (SyntaxError, ValueError):
        return False
    if old is None or fn is None:
        return True
    was = [f for f in ast.walk(old) if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) and f.name == fn.name]
    return not any(isinstance(n, ast.Name) and n.id == m["var"] and isinstance(n.ctx, ast.Store)
                   for f in was for n in ast.walk(f))


def apply_edits(body: str, edits: list[tuple[str, str]], brace: bool = False,
                others: dict[str, str] | None = None,
                spread: list[tuple[int, int]] | None = None,
                near: list[int] | tuple = (), known: str = "") -> tuple[str, int, list[str]]:
    """`known`: the text the model was given; a quoted text an edit retyped with a word misspelt gets its
    original back (keep_quotes).
    `near`: the lines the problems being fixed name; a FIND that's in the file several times goes to the one
    copy within NEAR_LINES of such a line, when exactly one copy is (task 59).
    Apply the pairs in order. Returns (new body, how many applied, problems for the ones that weren't).
    A pair that can't be found exactly once is skipped, never guessed. brace: a brace language (C#, JS,
    PHP, PowerShell, CSS...), where lines that lost their indentation get it back. others: the build's other
    files; a FIND found in one of them (not here) is said to be from that file (task 57)."""
    done, problems = 0, []
    # only a file with something hidden from the model can lose a value to [REDACTED]; a file with none may
    # use the text itself (task 51)
    hidden = redact(body) != body
    for k, (find, repl) in enumerate(edits, 1):
        if hidden and "[REDACTED]" in repl:   # it would write [REDACTED] over a value the model wasn't shown
            first = next((l.strip() for l in find.split("\n") if l.strip()), "")[:80]
            problems.append(f"edit {k} (FIND starting \"{first}\"): its REPLACE has [REDACTED] in it, which would "
                            "overwrite a hidden value: leave the lines with [REDACTED] out of the edit")
            continue
        where = _find_once(body, find)
        if isinstance(where, str) and near and " times (" in where:
            close = [o for o in _occurrences(body, find)
                     if any(abs(body.count("\n", 0, o[0]) + 1 - n) <= NEAR_LINES for n in near)]
            if len(close) == 1:
                where = close[0]
        if isinstance(where, str) and spread and find.strip() and body.count(find) > 1:
            # the same lines in several failing tests that the fix is for: changed in each (task 60)
            at = [body.count("\n", 0, m.start()) + 1 for m in re.finditer(re.escape(find), body)]
            if all(any(a <= ln <= b for a, b in spread) for ln in at):
                body = body.replace(find, repl)
                done += 1
                continue
        if isinstance(where, str) and _unfence(find) != find and _unfence(find).strip():
            # the model wrapped its FIND in a ``` fence (task 40): try it without, and its REPLACE too
            unf = _find_once(body, _unfence(find))
            if not isinstance(unf, str):
                where, find, repl = unf, _unfence(find), _unfence(repl)
        if isinstance(where, str) and where.endswith("isn't in the file") and others:
            src = next((name for name, text in others.items()
                        if not isinstance(_find_once(text.replace("\r\n", "\n"), find), str)), "")
            if src:
                where = f"{_ELSEWHERE}{src}, not this file, so it isn't an edit for this file"
        if isinstance(where, str):
            first = next((l.strip() for l in find.split("\n") if l.strip()), "")[:80]
            problems.append(f"edit {k} (FIND starting \"{first}\"): {where}")
            continue
        a, b = where
        if not brace and (start_of := whole_function_end(body, a, b, repl)):
            # never widened to the old function's end (fix 9p, task 99). Whole function or only its start can't be
            # told apart: asked again.
            first = next((l.strip() for l in find.split("\n") if l.strip()), "")[:80]
            problems.append(f"edit {k} (FIND starting \"{first}\"): its FIND is only the start of {start_of[1]}() "
                            f"and its REPLACE has code of its own, so it's unclear whether the rest of the old "
                            f"{start_of[1]}() stays: to replace the whole function, put all of the old {start_of[1]}() "
                            f"in FIND; to change only some lines, give just those lines in FIND and REPLACE")
            steps.info("An edit's FIND was the start of %s() and its REPLACE had code: not applied, asked again.",
                       start_of[1])
            continue
        repl, put_back = keep_quotes(find, repl, known)
        for now, was in put_back:
            steps.info("An edit retyped a quoted text with %s for %s; the original is kept.", now, was)
        line_start = body.rfind("\n", 0, a) + 1
        if brace and repl.strip():
            line_end = body.find("\n", line_start)
            here = body[line_start:line_end if line_end >= 0 else len(body)]
            indent = here[:len(here) - len(here.lstrip())]
            if indent and not body[line_start:a].strip():
                # the first REPLACE line already sits after the file's own indentation when FIND began after it
                repl = _reindent(repl, indent, first_has_it=a > line_start)
        if not body[line_start:a].strip() and repl[:1] in (" ", "\t"):
            a = line_start              # FIND left out the indentation but REPLACE has it: don't double it
        if not repl and a == line_start and body[b:b + 1] == "\n":
            b += 1                      # deleting whole lines: take their line break too
        body = body[:a] + repl + body[b:]
        done += 1
    return body, done, problems


def _edit_messages(p: dict, desc: str, plan: dict, rel: str, written: dict[str, str], old: str,
                   what: str = "", cap: int = 8000) -> list[dict]:
    """`cap`: characters of each file already written to show (a README needs to see the code)."""
    flavour = ("\n\n" + JOOMLA) if p.get("joomla") else ""
    listing = "\n".join(f"- {f['path']}: {f['purpose']}" for f in plan["files"])
    others = "\n\n".join(f"--- {path} ---\n{written[path][:cap]}" + ("\n(... cut here)" if len(written[path]) > cap
                                                                    else "")
                         for path in stable_start(written, plan))
    csharp = CSHARP5 if rel.lower().endswith(".cs") and _WINDOWS_CSC.search(
        " ".join([str(p.get("request", "")), str(p.get("change", "")), desc, old] + list(written.values()))) else ""
    msgs = [{"role": "system", "content": SYSTEM + flavour},
            {"role": "user", "content": f"The project: {redact(p['request'])}\n\nThe design:\n{desc[:4000]}\n\n"
                                        f"All its files:\n{listing}"}]
    if others:
        msgs.append({"role": "user", "content": "Files already written for this version:\n" + others})
    msgs.append({"role": "user", "content": f"The current {rel} (the whole file):\n```\n{old}\n```"})
    msgs.append({"role": "user", "content": f"The change wanted: {redact(p.get('change', ''))}\n\n"
                                            + (what or f"Change {rel} only where the change needs it")
                                            + f"; every other line stays exactly as it is.{csharp}\n\n"
                                            f"Send edits for {rel} only: every FIND is copied from {rel} as shown "
                                            "above, never from another file (a change another file needs is asked "
                                            f"of that file separately).\n\n{EDIT_FORMAT}"})
    return msgs


def _sort_out_elsewhere(edits: list[tuple[str, str]], old: str, others: dict[str, str], movable: set[str],
                        elsewhere: dict[str, list[tuple[str, str]]]) -> list[tuple[str, str]]:
    """The edits for this file; each one whose FIND isn't in it but is in exactly one other file the build may
    change goes to `elsewhere[that file]` instead of being thrown away (task 58)."""
    mine = []
    body = old.replace("\r\n", "\n")
    for find, repl in edits:
        here = _find_once(body, find) if find.strip() else ""
        if isinstance(here, str) and here.endswith("isn't in the file"):
            homes = [r for r in sorted(movable) if r in others
                     and not isinstance(_find_once(others[r].replace("\r\n", "\n"), find), str)]
            if len(homes) == 1:
                elsewhere.setdefault(homes[0], []).append((find, repl))
                continue
        mine.append((find, repl))
    return mine


EXTRA_FIX_ROUNDS = 2     # more check rounds, one at a time, while each round puts something right
RETRY_WAIT_S = 65        # seconds a second try at missed edits waits for a strong model (a minute's limit clears)


def missed_edits_messages(msgs: list[dict], rel: str, body: str, edits: list[tuple[str, str]],
                          problems: list[str]) -> tuple[list[dict], list[tuple[str, str]]]:
    """(the second ask for edits that missed, the edits that are already in): the system message, the file once, as it is
    now, what was asked (the last message), and only the missed edits in full, so the file isn't there twice
    (task 80)."""
    nums = [int(m.group(1)) for x in problems if (m := re.match(r"edit (\d+)\b", x))]
    missed = [edits[k - 1] for k in nums if 0 < k <= len(edits)]
    shown = "\n\n".join(f"<<<<<<< FIND\n{f}\n=======\n{r}\n>>>>>>> REPLACE" for f, r in missed)
    return ([m for m in msgs[:-1] if m.get("role") == "system"]
            + [{"role": "user", "content": f"The current {rel} (the whole file, with the edits already in):\n```\n{body}\n```"},
               {"role": "user", "content": str(msgs[-1].get("content", "")) if msgs else ""},
               {"role": "user", "content":
                "You already answered that. These of your edits couldn't be applied, so they weren't:\n- "
                + "\n- ".join(problems) + "\n\nThey were:\n" + shown + "\n\nThe others are already in: don't send them again. "
                + (f"Edits whose FIND is from another file aren't for {rel}: drop them. "
                   if any(_ELSEWHERE in x for x in problems) else "")
                + f"Send only the missed edits for {rel} again, with the FIND lines copied exactly from it. " + EDIT_FORMAT}],
            [e for k, e in enumerate(edits, 1) if k not in nums])


def _record_edits(job_id: int, rel: str, ask: int, edits: list[tuple[str, str]], problems: list[str]) -> None:
    """Each FIND/REPLACE pair sent and what became of it, in the task's history, so a trace can see them (task 112)."""
    if job_id:
        smithy_diagnose.record(SMITHY.results_dir / f"{job_id:05d}-history.jsonl", "edits", file=rel, ask=ask,
                               edits=[[f[:600], r[:600]] for f, r in edits], problems=problems)


def _edit_file_once(ctx, job_id: int, msgs: list[dict], rel: str, old: str,
               none_ok: bool = True, others: dict[str, str] | None = None,
               movable: set[str] | None = None,
               elsewhere: dict[str, list[tuple[str, str]]] | None = None,
               spread: list[tuple[int, int]] | None = None,
               near: list[int] | tuple = ()) -> tuple[str, str]:
    """A long file changed by find/replace pairs. Returns (new body, a note for the result).
    No edits at all: the file is kept as it was (the plan can call a file "changed" that the change
    doesn't touch; task 18), or with none_ok=False, ValueError.
    `others`: the build's other files, so an edit whose FIND is from one of them is named as such.
    `movable` + `elsewhere`: an edit clearly for one of the `movable` files is put in `elsewhere` for the caller."""
    others = {k: v for k, v in (others or {}).items() if k != rel}
    steps.info("Editing %s: asking for the changes as edits.", rel)
    with worker_shared.answer_shape(EDITS_SCHEMA):
        reply = ctx.chat(msgs, 6000)
    edits = parse_edits(reply)
    if edits and movable and elsewhere is not None:
        edits = _sort_out_elsewhere(edits, old, others, movable - {rel}, elsewhere)
        if not edits:
            return old, f"`{rel}`: its edits were all for other files, so they went there"
    if not edits:
        if none_ok:
            log.info("build %d: %s, no edits sent; kept as it was", job_id, rel)
            steps.info("%s needs no change; kept exactly as it was.", rel)
            return old, f"`{rel}`: no edits sent, so kept exactly as it was"
        raise ValueError(f"the changes to {rel} didn't come back as edits I could apply")
    brace = Path(rel).suffix.lower() in _BRACES
    known = "\n".join(str(m.get("content", "")) for m in msgs)
    body, done, problems = apply_edits(old, edits, brace, others, spread, near, known)
    _record_edits(job_id, rel, 1, edits, problems)
    if problems:                                          # one more try for the ones that missed
        log.info("build %d: %s, %d of %d edits applied; asking again for %d", job_id, rel, done, len(edits),
                 len(problems))
        steps.info("%s: %d of %d edits went in; %d couldn't be found, asking again for %s.", rel, done, len(edits),
                   len(problems), "it" if len(problems) == 1 else "them")
        retry_msgs, landed = missed_edits_messages(msgs, rel, body, edits, problems)
        # the second try waits for a strong cloud model, never this PC's: a per-minute limit clears in about a minute
        # (task 60). Still none after the wait: the missed edits stay missed this round.
        again = ""
        min_b = float((getattr(ctx, "cfg", None) or {}).get("rewrite_min_model_b", 70) or 0)
        stop = getattr(ctx, "_should_stop", None)
        for wait in (0, RETRY_WAIT_S):
            if wait:
                steps.info("No strong model has room for the missed edits; waiting %d seconds for one.", wait)
                end = time.monotonic() + wait
                while time.monotonic() < end:
                    if stop:
                        stop(0)
                    time.sleep(1)
            try:
                with worker_shared.answer_shape(EDITS_SCHEMA), worker_shared.strong_models(min_b):
                    again = ctx.chat(retry_msgs, 6000)
                break
            except worker_cloud.NoStrongModel as e:
                log.info("build %d: %s, missed edits: %s", job_id, rel, e)
        if not again:
            steps.info("%s: no strong model was free for the missed edits; they're left for the next round.", rel)
        more = [e for e in parse_edits(again) if e not in landed]     # one already in is never put in twice
        if more and movable and elsewhere is not None:
            more = _sort_out_elsewhere(more, body, others, movable - {rel}, elsewhere)
        if more:                                       # no edits in the reply: the missed ones stay missed
            body, done2, problems = apply_edits(body, more, brace, others, spread, near, known)
            _record_edits(job_id, rel, 2, more, problems)
            done += done2
    note = f"`{rel}`: changed by {done} edit{'s' if done != 1 else ''}; every other line kept as it was"
    if stray_fence(rel, old) == old and (clean := stray_fence(rel, body)) != body:      # an edit brought one in
        body, note = clean, note + "; a stray ``` formatting line was taken out"
        steps.info("%s: a stray ``` formatting line was taken out.", rel)
    if problems:
        note += ". **Not applied (couldn't be found exactly once):** " + "; ".join(problems)
    log.info("build %d: %s, %d edits applied, %d not", job_id, rel, done, len(problems))
    steps.info("%s: %d edit%s in%s; every other line kept.", rel, done, "" if done == 1 else "s",
               f", {len(problems)} left out" if problems else "")
    return body, note


def _edit_file(ctx, job_id: int, msgs: list[dict], rel: str, old: str, none_ok: bool = True,
               others: dict[str, str] | None = None, callers: dict[str, str] | None = None,
               **kw) -> tuple[str, str]:
    """_edit_file_once, with one guard after it: edits that take away a function or a parameter another file still
    uses (dropped_uses) aren't kept; asked once more with what they took away, and if that's still so, the file
    stays as it was (task 69). `callers`: the files to look in (default: `others`); at build time the earlier
    version's files too, since the tests are written after the code."""
    body, note = _edit_file_once(ctx, job_id, msgs, rel, old, none_ok=none_ok, others=others, **kw)
    look = callers if callers is not None else (others or {})
    lost = dropped_uses(rel, old, body, look)
    if not lost:
        return body, note
    log.info("build %d: %s, edits take away what other files use: %s", job_id, rel, "; ".join(lost))
    steps.info("%s: the edits weren't kept, they take away what other files use (%s); asking again.", rel,
               "; ".join(lost[:3]))
    again = msgs + [{"role": "user", "content":
                     f"Your edits to {rel} were NOT kept: they take away what other files still use:\n- "
                     + "\n- ".join(lost) + "\n\nSome of those files can't be changed by a fix (the request's tests). "
                     "Send the edits again, keeping every function and parameter other files use; a new parameter "
                     "may be added, with a default. " + EDIT_FORMAT}]
    try:
        body2, note2 = _edit_file_once(ctx, job_id, again, rel, old, none_ok=True, others=others, **kw)
    except ValueError:
        body2, note2 = old, ""
    lost2 = dropped_uses(rel, old, body2, look)
    if not lost2:
        return body2, note2 + f" (the first edits took away what other files use: {'; '.join(lost)}; asked again)"
    log.info("build %d: %s, edits not kept twice: %s", job_id, rel, "; ".join(lost2))
    steps.info("%s: the edits weren't kept again (%s); the file stays as it was.", rel, "; ".join(lost2[:3]))
    return old, (f"`{rel}`: its edits were NOT kept: twice they took away what other files use "
                 f"({'; '.join(lost2)}), so it stays as it was")
