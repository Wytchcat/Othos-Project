"""The Smithy: are a README's examples true? Two checks after the README is written; neither ever decides anything
(the tests do): they add notes to the report and can't make a build NOT COMPLETE.

A. Reading (no model, no tokens): a JavaScript or Python example that calls a name one of the project's files offers
   without importing it; `%NAME%` in a PowerShell block; a copyright line nobody asked for. Code repairs what it can
   exactly. A README the request keeps, and any line copied from the request, only get a note.
B. Running: examples that import a project file, and single `node -e` / `python -c` commands, run in the throwaway
   Windows Sandbox (smithy_sandbox: networking off, no window). Only a fault of the example itself counts as broken;
   anything else is "not checked".
"""
from __future__ import annotations

import ast
import builtins
import logging
import posixpath
import re
import shutil
from pathlib import Path

import smithy_sandbox

log = logging.getLogger("worker")
steps = logging.getLogger("worker.step")

_FENCE = re.compile(r"^([ \t]*)(```+|~~~+)[ \t]*([\w+.-]*)")
_JS = {"javascript", "js", "mjs", "cjs", "node"}
_PY = {"python", "py", "python3"}
_PS = {"powershell", "ps1", "pwsh", "ps"}
_SHELL = _PS | {"", "bash", "sh", "shell", "cmd", "console"}
_JS_EXT = (".js", ".mjs", ".cjs")
_CODE_EXT = _JS_EXT + (".py",)


def blocks(lines: list[str]) -> list[tuple[int, int, str]]:
    """(first body line, line after the last body line, language) of each fenced code block."""
    out, i = [], 0
    while i < len(lines):
        m = _FENCE.match(lines[i])
        if not m:
            i += 1
            continue
        j = i + 1
        while j < len(lines) and not lines[j].strip().startswith(m.group(2)):
            j += 1
        out.append((i + 1, j, m.group(3).lower()))
        i = j + 1
    return out


def _body(lines: list[str], a: int, b: int) -> str:
    """A block's text with the fence's indentation taken off."""
    ind = len(lines[a - 1]) - len(lines[a - 1].lstrip())
    return "\n".join(x[ind:] if x[:ind].isspace() else x for x in lines[a:b])


# ---------------------------------------------------------------- A1: a name used and not imported

_JS_COMMENT_OR_TEXT = re.compile(r"""//[^\n]*|/\*.*?\*/|'(?:\\.|[^'\\\n])*'|"(?:\\.|[^"\\\n])*"|`(?:\\.|[^`\\])*`""",
                                 re.S)
_JS_IMPORTS = (re.compile(r"""^[ \t]*import\s*(?:[\w$]+\s*,\s*)?\{([^}]*)\}\s*from\s*['"](\.{1,2}/[^'"]+)['"]""", re.M),
               re.compile(r"""^[ \t]*(?:const|let|var)\s*\{([^}]*)\}\s*=\s*(?:require|await\s+import)\s*\(\s*"""
                          r"""['"](\.{1,2}/[^'"]+)['"]\s*\)""", re.M))


def _bare(code: str) -> str:
    """JavaScript without its comments and string contents."""
    return _JS_COMMENT_OR_TEXT.sub(lambda m: " " if m.group(0).startswith("/") else '""', code)


def _js_file(spec: str, files: dict[str, str]) -> str | None:
    rel = posixpath.normpath(spec)
    return next((rel + e for e in ("", *_JS_EXT) if rel + e in files), None)


def _js_offers(text: str) -> set[str]:
    code = re.sub(r"//[^\n]*|/\*.*?\*/", " ", text, flags=re.S)
    declared = r"\bexport\s+(?:async\s+)?(?:function\s*\*?|const|let|var|class)\s+([A-Za-z_$][\w$]*)"
    names = set(re.findall(declared, code))
    for inner in re.findall(r"\bexport\s*\{([^}]*)\}", code):
        names |= {x.split()[-1] for x in inner.split(",") if x.split()}
    names |= set(re.findall(r"\bexports\.([A-Za-z_$][\w$]*)\s*=(?!=)", code))
    for inner in re.findall(r"\bmodule\.exports\s*=\s*\{([^}]*)\}", code):
        names |= {x.split(":")[0].strip() for x in inner.split(",") if x.strip()}
    return names - {"default", ""}


def _js_own(code: str) -> set[str]:
    """The names an example imports or defines itself."""
    own = set(re.findall(r"\b(?:const|let|var|function\s*\*?|class)\s+([A-Za-z_$][\w$]*)", code))
    for inner in re.findall(r"\b(?:const|let|var)\s*[{\[]([^}\]=]*)[}\]]", code):
        own |= set(re.findall(r"[A-Za-z_$][\w$]*", inner))
    for inner in re.findall(r"\bimport\s+([^'\";]*?)\s+from\b", code):
        own |= set(re.findall(r"[A-Za-z_$][\w$]*", inner))
    for inner in re.findall(r"\(([^()]*)\)\s*=>|\bfunction\b[^(]*\(([^()]*)\)", code):
        own |= set(re.findall(r"[A-Za-z_$][\w$]*", " ".join(inner)))
    own |= set(re.findall(r"([A-Za-z_$][\w$]*)\s*=>", code))
    own |= set(re.findall(r"(?<![.\w$])([A-Za-z_$][\w$]*)\s*\([^()]*\)\s*\{", code))       # a method's definition
    return own


def _js_missing(code: str, files: dict[str, str]) -> list[tuple[re.Match, list[str]]]:
    """[(the import statement to add to, the names)] for names called but neither imported nor defined."""
    stmts = []
    for pattern in _JS_IMPORTS:
        for m in pattern.finditer(code):
            rel = _js_file(m.group(2), files)
            if rel:
                stmts.append((m, _js_offers(files[rel])))
    if not stmts:
        return []
    bare = _bare(code)
    own = _js_own(bare) | {w for m, _ in stmts for w in re.findall(r"[A-Za-z_$][\w$]*", m.group(1))}
    out: dict[int, tuple[re.Match, list[str]]] = {}
    offered = set().union(*(o for _, o in stmts))
    for name in sorted(offered - own, key=lambda n: (bare.find(n), n)):
        if not re.search(rf"(?<![.\w$]){re.escape(name)}\s*\(", bare):
            continue
        from_files = [m for m, o in stmts if name in o]
        if len(from_files) == 1:
            out.setdefault(from_files[0].start(), (from_files[0], []))[1].append(name)
    return [out[k] for k in sorted(out)]


def _py_modules(files: dict[str, str]) -> dict[str, str]:
    """{module name: file} for the project's Python files."""
    out = {}
    for rel in files:
        if rel.endswith(".py"):
            mod = rel[:-3].replace("/", ".")
            out[mod[:-9] if mod.endswith(".__init__") else mod] = rel
    return out


def _py_offers(text: str) -> set[str]:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return set()
    out = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            out |= {t.id for t in targets if isinstance(t, ast.Name)}
    return out


def _py_missing(code: str, files: dict[str, str]) -> list[tuple[ast.ImportFrom, list[str]]]:
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return []                                   # check B runs it and says so
    mods = _py_modules(files)
    stmts, own, called = [], set(dir(builtins)), []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if any(a.name == "*" for a in node.names):
                return []
            own |= {(a.asname or a.name).split(".")[0] for a in node.names}
            if isinstance(node, ast.ImportFrom) and not node.level and node.module in mods:
                stmts.append((node, _py_offers(files[mods[node.module]])))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            own.add(node.name)
        elif isinstance(node, ast.arg):
            own.add(node.arg)
        elif isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            own.add(node.id)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            called.append(node.func.id)
    out: dict[int, tuple[ast.ImportFrom, list[str]]] = {}
    for name in dict.fromkeys(called):
        from_files = [n for n, o in stmts if name in o]
        if name not in own and len(from_files) == 1:
            out.setdefault(from_files[0].lineno, (from_files[0], []))[1].append(name)
    return [out[k] for k in sorted(out)]


def _add_imports(lines: list[str], files: dict[str, str], copied: set[str], keep: bool) -> list[str]:
    """Check A1 on `lines`, changed in place; the notes."""
    notes = []
    for a, b, lang in reversed(blocks(lines)):
        if lang not in _JS | _PY:
            continue
        code = _body(lines, a, b)
        ind = len(lines[a - 1]) - len(lines[a - 1].lstrip())
        if lang in _JS:
            for m, names in reversed(_js_missing(code, files)):
                first, last = code.count("\n", 0, m.start()), code.count("\n", 0, m.end())
                said = ", ".join(f"`{n}`" for n in names)
                if keep or any(x.strip() in copied for x in code.split("\n")[first:last + 1]):
                    notes.append(f"the example calls {said} without importing it (line {a + first + 1}; left as it is)")
                    continue
                inner = m.group(1)
                tail = inner[len(inner.rstrip()):]
                new = inner.rstrip().rstrip(",") + ", " + ", ".join(names) + tail
                code = code[:m.start(1)] + new + code[m.end(1):]
                notes.append(f"added {said} to an example's import")
            lines[a:b] = [(" " * ind + x) if x else x for x in code.split("\n")]
        else:
            for node, names in reversed(_py_missing(code, files)):
                at = a + node.lineno - 1
                said = ", ".join(f"`{n}`" for n in names)
                m = re.match(r"^(.*?\bimport\b[^#]*?)(\s*\)?)(\s*#.*)?$", lines[at])
                if keep or lines[at].strip() in copied or node.lineno != node.end_lineno or not m or ";" in lines[at]:
                    notes.append(f"the example calls {said} without importing it (line {at + 1}; left as it is)")
                    continue
                lines[at] = m.group(1).rstrip().rstrip(",") + ", " + ", ".join(names) + m.group(2) + (m.group(3) or "")
                notes.append(f"added {said} to an example's import")
    return notes


# ---------------------------------------------------------------- A2: %NAME% in a PowerShell block

_VAR = re.compile(r"%([A-Za-z_][A-Za-z0-9_]{2,}(?:\(x86\))?)%")
_MEANT = re.compile(r"(?i)(?<![\w-])(?:cmd|schtasks)(?:\.exe)?(?![\w-])|ExpandEnvironmentVariables|--%")
_PIECE = re.compile(r"""("(?:`.|[^"`])*")|('(?:''|[^'])*')|(\s+#.*$)|([^\s;|(){}&<>,'"]+)|(.)""")


def _ps_line(line: str) -> str:
    """The line with each %NAME% written PowerShell's way; unchanged where it is meant as it stands."""
    if line.lstrip().startswith("#") or _MEANT.search(line) or not _VAR.search(line):
        return line
    held: list[str] = []

    def hold(m: re.Match) -> str:                 # (x86) would split the word it is in
        held.append(m.group(1))
        return f"\x00{len(held) - 1}\x00"

    def put(text: str) -> str:
        def one(m: re.Match) -> str:
            name, after = held[int(m.group(1))], text[m.end():m.end() + 1]
            braced = "(" in name or after == ":" or after.isalnum() or after == "_"
            return f"${{env:{name}}}" if braced else f"$env:{name}"
        return re.sub("\x00(\\d+)\x00", one, text)

    def back(text: str) -> str:
        return re.sub("\x00(\\d+)\x00", lambda m: f"%{held[int(m.group(1))]}%", text)

    out = []
    for m in _PIECE.finditer(_VAR.sub(hold, line)):
        double, single, comment, word, other = m.groups()
        if double:
            out.append(put(double))
        elif single or comment:
            out.append(back(m.group(0)))
        elif word and "\x00" in word:
            new = put(word)
            out.append(new if re.fullmatch(r"\$env:\w+|\$\{env:[^}]+\}", new) else f'"{new}"')
        else:
            out.append(word or other)
    return "".join(out)


def _ps_vars(lines: list[str], copied: set[str], keep: bool) -> list[str]:
    notes = []
    for a, b, lang in blocks(lines):
        if lang not in _PS:
            continue
        here = ""                                    # inside a here-string: it may be writing a .cmd file
        for i in range(a, b):
            if here:
                here = "" if lines[i].startswith(here) else here
                continue
            opened = re.search(r"@(['\"])\s*$", lines[i])
            if opened:
                here = opened.group(1) + "@"
            new = _ps_line(lines[i])
            if new == lines[i]:
                continue
            if keep or lines[i].strip() in copied:
                notes.append(f"line {i + 1} uses `%NAME%`, which PowerShell doesn't expand (left as it is)")
                continue
            lines[i] = new
            notes.append(f"line {i + 1}: `%NAME%` rewritten the PowerShell way (`{new.strip()[:80]}`)")
    return notes


# ---------------------------------------------------------------- A3: a copyright line nobody asked for

_COPYRIGHT = re.compile(r"(?i)©|\(c\)\s*(?:19|20)\d\d|^[\W_]*copyright\b|\bcopyright\s*(?:\(c\)|(?:19|20)\d\d|by\b)")


def _copyright(lines: list[str], asked: str, keep: bool) -> list[str]:
    """`asked`: the request and the earlier README. When either speaks of copyright, the lines are left alone."""
    if re.search(r"(?i)©|copyright", asked):
        return []
    code = {i for a, b, _ in blocks(lines) for i in range(a - 1, b + 1)}
    found = [i for i, x in enumerate(lines) if i not in code and _COPYRIGHT.search(x)
             and not x.lstrip().startswith("#")]
    notes = []
    for i in reversed(found):
        text = lines[i].strip()
        # only a short statement on its own is taken out; anything more might lose a credit or a sentence
        if keep or len(text) > 90 or text.startswith("|") or re.search(r"[.!?][*_]*\s+[*_]*[A-Z]", text):
            notes.append(f"line {i + 1} states a copyright the request doesn't ask for (left as it is)")
            continue
        del lines[i]
        notes.append(f"took out a copyright line nobody asked for (`{text[:80]}`)")
        head = next((j for j in range(i - 1, -1, -1) if lines[j].strip()), None)
        nxt = next((x for x in lines[i:] if x.strip()), "#")
        if head is not None and re.match(r"(?i)^#+\s*copyright\s*$", lines[head]) and nxt.startswith("#"):
            del lines[head:i]                        # its own heading, now empty
    return notes


def read_check(readme: str, files: dict[str, str], request: str = "", old_readme: str = "",
               keep: bool = False) -> tuple[str, list[str]]:
    """Check A: (the README, repaired where code can do it exactly; notes)."""
    lines = readme.split("\n")
    copied = {x.strip() for x in request.splitlines() if x.strip()}
    notes = _add_imports(lines, files, copied, keep)
    notes += _ps_vars(lines, copied, keep)
    notes += _copyright(lines, request + "\n" + old_readme, keep)
    return "\n".join(lines), notes


# ---------------------------------------------------------------- B: the examples, run

_COMMAND = re.compile(r"""^\s*(?:PS [^>]*>\s*|\$\s+|>\s*)?(node|python|py)(?:\.exe)?\s+(-e|-c|--eval)\s+"""
                      r"""(?:"([^"]*)"|'((?:''|[^'])*)')\s*$""")
_PLACEHOLDER = re.compile(r"""…|\.\.\.(?![\w\[({$])|\bpath[\\/]+to\b|['"][^'"\n]*<[\w -]+>[^'"\n]*['"]""")


def examples(readme: str, files: dict[str, str]) -> list[dict]:
    """[{line, ext, code, why_not, beside}] for what check B would run. `why_not`: why it isn't run."""
    lines = readme.split("\n")
    found = blocks(lines)
    fenced = {i for a, b, _ in found for i in range(a - 1, b + 1)}
    tops = {m.split(".")[0] for m in _py_modules(files)}
    out = []

    def beside(a: int, b: int) -> str:
        near = []
        for start, step in ((a - 2, -1), (b + 1, 1)):
            i = start
            while 0 <= i < len(lines) and i not in fenced and not lines[i].startswith("#") and abs(i - start) < 6:
                near.append(lines[i])
                i += step
        return "\n".join(near)

    def add(line: int, ext: str, code: str, a: int, b: int, why_not: str = "") -> None:
        if not why_not and _PLACEHOLDER.search(code):
            why_not = "it has a placeholder"
        out.append({"line": line, "ext": ext, "code": code, "why_not": why_not, "beside": beside(a, b)})

    for a, b, lang in found:
        code = _body(lines, a, b)
        if lang in _JS:
            if re.search(r"""(?:\bfrom\s*|\brequire\s*\(\s*|\bimport\s*\(?\s*)['"]\.{1,2}/""", code):
                old = "require(" in code and not re.search(r"^\s*(?:import|export)\b|\bawait\b", code, re.M)
                add(a + 1, ".cjs" if old else ".mjs", code, a, b)
        elif lang in _PY:
            named = re.findall(r"^\s*(?:from|import)\s+([A-Za-z_]\w*)", code, re.M)
            if tops.intersection(named):
                add(a + 1, ".py", code, a, b)
        elif lang in _SHELL:
            for i, text in enumerate(code.split("\n")):
                m = _COMMAND.match(text)
                if not m or (m.group(1) == "node") != (m.group(2) != "-c"):
                    continue
                double, single = m.group(3), m.group(4)
                body = double if double is not None else single.replace("''", "'")
                why = "the shell would change it first" if double is not None and re.search(r"[$`]", double) else ""
                add(a + 1 + i, ".cjs" if m.group(1) == "node" else ".py", body, a, b, why)
    return out


def broken(output: str, files: dict[str, str]) -> str:
    """The output's line that shows the example itself is wrong, or ""."""
    tops = {m.split(".")[0] for m in _py_modules(files)} | {r.split("/")[0] for r in files if r.endswith(".py")}
    for line in output.splitlines():
        if re.search(r"\bSyntaxError\b", line) and "JSON" not in line:
            return line.strip()[:160]
        if re.search(r"\bReferenceError: \S+ is not defined|\bNameError: name |does not provide an export named"
                     r"|ImportError: cannot import name|\bis not a function\b|object is not callable", line):
            return line.strip()[:160]
        m = re.search(r"Cannot find module '([^']+)'", line)
        if m and re.search(r"[\\/]|^\.", m.group(1)) and "node_modules" not in m.group(1):
            return line.strip()[:160]
        m = re.search(r"ModuleNotFoundError: No module named '([^'.]+)", line)
        if m and m.group(1) in tops:
            return line.strip()[:160]
    return ""


def other_values(beside: str, output: str) -> list[str]:
    """Where the text beside an example quotes name:'value' and it printed that name with another value."""
    out = []
    for name, _, value in re.findall(r"""\b([A-Za-z_]\w*)\s*:\s*(['"])([^'"\n]{1,60})\2""", beside):
        printed = re.findall(rf"""\b{name}['"]?\s*:\s*['"]([^'"\n]*)['"]""", output)
        if printed and value not in printed:
            out.append(f"the text beside it says `{name}: '{value}'`, but it printed `{name}: '{printed[0][:60]}'`")
    return list(dict.fromkeys(out))


def run_check(job_id: int, folder: Path, files: dict[str, str], readme: str, cfg: dict, results_dir: Path) -> list[str]:
    """Check B: notes. The examples run in a copy of the build, through the test runner, under test names of their own,
    so the build's own test results are never touched."""
    found = examples(readme, files)
    if not found:
        return []
    notes, todo = [], []
    for e in found:
        if e["why_not"]:
            notes.append(f"the example at line {e['line']}: not checked ({e['why_not']})")
        else:
            todo.append(e)
    if not todo:
        return notes
    copy = results_dir / "sandbox-runs" / f"{job_id:05d}-readme"
    shutil.rmtree(copy, ignore_errors=True)
    rels = []
    try:
        for rel in (p.relative_to(folder).as_posix() for p in sorted(folder.rglob("*")) if p.is_file()):
            if "__pycache__" in rel or rel.lower().endswith(".md") or smithy_sandbox.smithy_langs.is_test(rel):
                continue
            (copy / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(folder / rel, copy / rel)
            rels.append(rel)
        for n, e in enumerate(todo, 1):
            e["file"] = f"test_readme_example_{n}{e['ext']}"
            copy.mkdir(parents=True, exist_ok=True)
            (copy / e["file"]).write_text(e["code"] + "\n", encoding="utf-8")
            rels.append(e["file"])
        steps.info("Trying the README's example%s in the Sandbox.", "" if len(todo) == 1 else "s")
        sb = smithy_sandbox.run_tests(job_id, copy, rels, cfg, results_dir, None, 90)
    finally:
        shutil.rmtree(copy, ignore_errors=True)
    ran = 0
    for e in todo:
        where = f"the example at line {e['line']}"
        state = sb["tests"].get(e["file"], "not run")
        output = sb.get("full", {}).get(e["file"], "")
        why = broken(output, files) if state == "failed" else ""
        if why:
            notes.append(f"{where} fails: {why}")
        elif state != "passed":
            last = next((x.strip() for x in reversed(output.splitlines()) if x.strip()), "")
            reason = sb.get("why") or ("it ran too long" if state == "timeout" else last[:120] or "it didn't run")
            notes.append(f"{where}: not checked ({reason})")
        else:
            ran += 1
            notes += [f"{where}: {x}" for x in other_values(e["beside"], output)]
    if ran:
        notes.append(f"{ran} example{'s' if ran != 1 else ''} ran in the Sandbox")
    return notes


def check(job_id: int, folder: Path, cfg: dict, results_dir: Path, request: str = "", old_readme: str = "",
          keep: bool = False) -> list[str]:
    """Both checks on the draft's README.md (A repairs it, then B runs the repaired one). Returns the report's note
    lines; never raises for a fault of its own, since the build is finished either way."""
    readme = folder / "README.md"
    out = []
    try:
        files = {p.relative_to(folder).as_posix(): p.read_text(encoding="utf-8", errors="replace")
                 for p in sorted(folder.rglob("*")) if p.is_file() and p.suffix.lower() in _CODE_EXT}
        text = readme.read_text(encoding="utf-8", errors="replace")
        new, notes = read_check(text, files, request, old_readme, keep)
        if new != text:
            readme.write_text(new, encoding="utf-8")
        if notes:
            out.append("**README read:** " + "; ".join(notes))
        notes = run_check(job_id, folder, files, new, cfg, results_dir)
        if notes:
            out.append("**README examples:** " + "; ".join(notes))
    except Exception as e:                                                  # a note's fault never ends a build
        log.exception("build %d: the README check didn't finish", job_id)
        out.append(f"**README check:** didn't finish ({str(e)[:120]})")
    return out
