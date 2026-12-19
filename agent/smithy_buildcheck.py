"""The Smithy's build checks: what a build's files are checked for before its tests and README, per language.

- C#: compiled together with Windows' own csc.exe (C# 5) in a temporary folder; unused types, objects and methods.
- PowerShell: parsed by PowerShell's own parser.
- Python: parsed; imports between the build's files (`py_import_problems`); unused code, chdir, test mains, standard
  library patches, network use the request didn't ask for, doubled escapes, deletes outside the project.
- `build_problems` runs them all, with the language checkers in smithy_checkers.py, and returns one list of problems.
Nothing here is run: the files are compiled or parsed only. Whether a build is complete is the tests' call
(smithy_jobs, `_verify_build`).
"""
from __future__ import annotations

import ast
import base64
import collections
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import warnings
from pathlib import Path, PurePosixPath

import smithy_checkers
import smithy_imports_js
import smithy_langs
import worker_shared
from smithy_write import left_body_problems

log = logging.getLogger("worker")

# ---------------------------------------------------------------- builds: checking before the README
# A build is compiled / parsed (never run), the numbered changes are checked off, one round of edits goes to
# whatever failed, and the README is told the truth: never "all done" for changes not made.
_CSC = [Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Microsoft.NET" / fw / "v4.0.30319" / "csc.exe"
        for fw in ("Framework64", "Framework")]
_CSC_REFS = ["System.dll", "System.Core.dll", "System.Data.dll", "System.Drawing.dll",
             "System.Windows.Forms.dll", "System.Xml.dll"]
_CSC_ERR = re.compile(r"^(.*?)\((\d+),\d+\): error (CS\d+): (.*)$")
# the compiler warnings that mean code never runs, read as problems (CS0162; task 59)
_CSC_WARN_BAD = re.compile(r"^(.*?)\((\d+),\d+\): warning (CS0162): (.*)$")
_NO_WINDOW = 0x08000000                                     # CREATE_NO_WINDOW


_SCRIPT_EXT = (".ps1", ".bat", ".cmd", ".sh")
_CS_NAME = re.compile(r"[\w.\\/*-]*\.cs\b", re.I)
_CS_TARGET = re.compile(r"[/-](?:target|t):(winexe|exe|library)\b", re.I)
_CS_REF = re.compile(r"[/-](?:r|reference):[\"'`]?([\w.-]+\.dll)", re.I)


def csc_script(folder: Path, rels: list[str]) -> dict | None:
    """The build's own script that runs csc (a .ps1 / .bat / .cmd that names csc), and what it compiles:
    {"script": rel, "files": [the .cs rels it names], "missing": [.cs names it names that aren't in the
    build], "target": "winexe" | "exe" | "library", "refs": [dlls]}. None when there's no such script.
    So a new file the script never compiles is found."""
    cs = [r for r in rels if r.lower().endswith(".cs")]
    for rel in rels:
        if not rel.lower().endswith(_SCRIPT_EXT):
            continue
        text = (folder / rel).read_text(encoding="utf-8-sig", errors="replace")
        if not re.search(r"\bcsc(?:\.exe)?\b", text, re.I):
            continue
        named = {Path(n.replace("\\", "/")).name.lower() for n in _CS_NAME.findall(text)}
        if any("*" in n for n in named):                # "*.cs": everything
            files = cs
        else:
            files = [r for r in cs if Path(r).name.lower() in named]
        have = {Path(r).name.lower() for r in cs}
        missing = sorted(n for n in named if "*" not in n and n not in have)
        t = _CS_TARGET.search(text)
        return {"script": rel, "files": files, "missing": missing, "target": t.group(1).lower() if t else "library",
                "refs": sorted({m.lower() for m in _CS_REF.findall(text)})}
    return None


def _cs_errors(folder: Path, rels: list[str], target: str = "library", refs=()) -> list[str] | None:
    """Errors from compiling the build's C# files together, or None when there's no compiler."""
    csc = next((c for c in _CSC if c.exists()), None)
    if csc is None:
        return None
    with tempfile.TemporaryDirectory(prefix="smithy-check-") as tmp:
        out_name = "check.dll" if target == "library" else "check.exe"
        all_refs = list(dict.fromkeys([r.lower() for r in _CSC_REFS] + [r.lower() for r in refs]))
        args = [str(csc), "/nologo", "/target:" + target, "/out:" + str(Path(tmp) / out_name)] + \
               ["/r:" + r for r in all_refs] + [str(folder / r) for r in rels]
        worker_shared.wait_while_call("the C# compile check", note=log.info)    # calls come first
        try:
            out = subprocess.run(args, capture_output=True, text=True, timeout=120, cwd=tmp,
                                 creationflags=_NO_WINDOW).stdout
        except Exception as e:
            return [f"the C# compiler couldn't be run ({e})"]
    errors = []
    for line in out.splitlines():
        m = _CSC_ERR.match(line.strip()) or _CSC_WARN_BAD.match(line.strip())
        if m:
            try:
                where = Path(m.group(1)).resolve().relative_to(folder.resolve()).as_posix()
            except ValueError:
                where = Path(m.group(1)).name
            errors.append(f"{where} line {m.group(2)}: {m.group(3)}: {m.group(4)}")
    return errors


_CS_NOISE = re.compile(r'//[^\n]*|/\*.*?\*/|@"(?:[^"]|"")*"|"(?:[^"\\\n]|\\.)*"|\'(?:[^\'\\\n]|\\.)+\'', re.DOTALL)
_CS_TYPE = re.compile(r"^[ \t]*(?:(?:public|internal|private|protected|sealed|abstract|static|partial)\s+)*"
                      r"(class|struct|enum|interface)\s+(\w+)", re.MULTILINE)
_CS_MAIN = re.compile(r"\bstatic\s+(?:void|int|async\s+\w+)\s+Main\s*\(")


def unused_cs_types(folder: Path, rels: list[str]) -> list[str]:
    """Types a program (/target:winexe or exe) never uses: a class, struct, enum or interface whose name appears
    nowhere in the compiled files but its own declaration and constructors (comments and strings don't count).
    Two copies drift apart, and the compiler says nothing (task 59). The problem is named in the file with
    Main (the program's start), where the fix is to use the class, in place of any copy of it there."""
    texts = {r: _CS_NOISE.sub(lambda m: "\n" * m.group(0).count("\n"),
                              (folder / r).read_text(encoding="utf-8-sig", errors="replace")) for r in rels}
    starts = {r: s.start() for r, t in texts.items() if (s := _CS_MAIN.search(t))}
    main = next(iter(starts), None)
    problems = []
    for rel, text in texts.items():
        for m in _CS_TYPE.finditer(text):
            kind, name = m.group(1), m.group(2)
            if "partial" in m.group(0).split() or (rel == main and _owns_main(text, m.end())):
                continue
            word = re.compile(rf"\b{re.escape(name)}\b")
            ctor = re.compile(rf"(?:public|internal|private|protected|static)\s+{re.escape(name)}\s*\(")
            uses = sum(len(word.findall(t)) for t in texts.values()) - 1 - len(ctor.findall(text))
            if uses > 0:
                continue
            line = text.count("\n", 0, m.start()) + 1
            if main and main != rel:
                at = texts[main].count("\n", 0, starts[main]) + 1
                problems.append(f"{main} line {at}: the program never uses {kind} {name} from {rel} (line {line}): "
                                f"nothing creates or calls it, so its code never runs. Where it belongs, create it AND "
                                f"call what it does (e.g. its Show()), so it really runs; if {main} has its own copy of "
                                f"what {name} does, remove that copy completely, so there's one copy")
            else:
                problems.append(f"{rel} line {line}: the program never uses {kind} {name}: nothing creates or calls "
                                "it, so its code never runs. Where it belongs, create it AND call what it does, or take "
                                "it out if other code already does the same job")
    return problems


_CS_NEW_LOCAL = re.compile(r"\b(?:var|[A-Z]\w*(?:<[^<>;=]*>)?)\s+(\w+)\s*=\s*new\s+([A-Z]\w*)")


def unused_cs_objects(folder: Path, rels: list[str]) -> list[str]:
    """A local made with `new` and never used again in its block: `var prompt = new GooglePrompt(...);` and nothing
    calls prompt.Show(), so the page never shows (task 59). `using (var x = new ...)` is left alone."""
    problems = []
    for rel in rels:
        text = _CS_NOISE.sub(lambda m: "\n" * m.group(0).count("\n"),
                             (folder / rel).read_text(encoding="utf-8-sig", errors="replace"))
        for m in _CS_NEW_LOCAL.finditer(text):
            name, made = m.group(1), m.group(2)
            if text[:m.start()].rstrip().endswith(("(", ".")):  # using (var x = ...), or a dotted type's tail
                continue
            depth, end = 0, len(text)
            for i in range(m.end(), len(text)):          # the rest of the block it's declared in
                if text[i] == "{":
                    depth += 1
                elif text[i] == "}":
                    depth -= 1
                    if depth < 0:
                        end = i
                        break
            if re.search(rf"\b{re.escape(name)}\b", text[m.end():end]):
                continue
            line = text.count("\n", 0, m.start(1)) + 1
            problems.append(f"{rel} line {line}: {name} is made (new {made}) and never used after that, so nothing it "
                            f"does happens: call what it's for (e.g. {name}.Show()), or take it out")
    return problems


_CS_PRIVATE_METHOD = re.compile(r"\bprivate\s+(?:(?:static|async|unsafe|extern)\s+)*[\w<>\[\],.?]+\s+(\w+)\s*\(")


def unused_cs_methods(folder: Path, rels: list[str]) -> list[str]:
    """A private method whose name is nowhere in the build's files but its own declaration: nothing calls it, and
    the compiler says nothing (task 59: two copies that drift apart)."""
    texts = {r: _CS_NOISE.sub(lambda m: "\n" * m.group(0).count("\n"),
                              (folder / r).read_text(encoding="utf-8-sig", errors="replace")) for r in rels}
    problems = []
    for rel, text in texts.items():
        for m in _CS_PRIVATE_METHOD.finditer(text):
            name = m.group(1)
            if name == "Main":
                continue
            word = re.compile(rf"\b{re.escape(name)}\b")
            # private: only its own class can call it, so its own file (all files when a class there is partial)
            where = texts.values() if re.search(r"\bpartial\s+class\b", text) else [text]
            if sum(len(word.findall(t)) for t in where) > 1:
                continue
            line = text.count("\n", 0, m.start(1)) + 1
            decl = re.compile(rf"[\w>\]?]\s+{re.escape(name)}\s*\(")
            twin = next((r for r, t in texts.items() if r != rel and decl.search(t)), "")
            problems.append(f"{rel} line {line}: the method {name} is never called, so its code never runs"
                            + (f"; {twin} has its own {name}, the one that runs, so remove this copy completely"
                               if twin else ": call it where it's needed, or remove it"))
    return problems


_CS1061 = re.compile(r"CS1061: '(?:[\w.]+\.)?(\w+)' does not contain a definition for '(\w+)'")
_CS_MEMBER = re.compile(r"\b(?:public|internal)\s+(?:(?:static|override|virtual|abstract|new|readonly)\s+)*"
                        r"[\w<>\[\],.?]+\s+(\w+)\s*(\(|\{|=|;)")


def name_cs_members(folder: Path, rels: list[str], errs: list[str]) -> list[str]:
    """A "does not contain a definition for X" error (CS1061) on a type from the build's own files says what it does
    have: "GooglePrompt has: Show()" (task 59)."""
    if not any(_CS1061.search(e) for e in errs):
        return errs
    texts = {r: _CS_NOISE.sub(lambda m: "\n" * m.group(0).count("\n"),
                              (folder / r).read_text(encoding="utf-8-sig", errors="replace")) for r in rels}
    out = []
    for e in errs:
        m = _CS1061.search(e)
        has: list[str] = []
        if m:
            for text in texts.values():
                for t in _CS_TYPE.finditer(text):
                    if t.group(2) != m.group(1):
                        continue
                    body = _block_after(text, t.end())
                    has += [n + ("()" if k == "(" else "") for n, k in _CS_MEMBER.findall(body) if n != m.group(1)]
        out.append(e + (f". {m.group(1)} has: {', '.join(dict.fromkeys(has))}; use one of those" if m and has else ""))
    return out


def _block_after(text: str, end: int) -> str:
    """The text inside the first { ... } after `end` (comments and strings already blanked)."""
    open_at = text.find("{", end)
    if open_at < 0:
        return ""
    depth = 0
    for i in range(open_at, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[open_at + 1:i]
    return text[open_at + 1:]


def _owns_main(text: str, end: int) -> bool:
    """Whether the type declared just before `end` holds Main within its braces (comments and strings already
    blanked, so the braces are the code's own)."""
    open_at = text.find("{", end)
    if open_at < 0:
        return False
    depth = 0
    for i in range(open_at, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return bool(_CS_MAIN.search(text, open_at, i))
    return bool(_CS_MAIN.search(text, open_at))


_PS_PARSE = ("$ErrorActionPreference = 'SilentlyContinue'\n"
             "foreach ($p in $env:SMITHY_PARSE.Split('|')) { $e = $null\n"
             "  [void][System.Management.Automation.Language.Parser]::ParseFile($p, [ref]$null, [ref]$e)\n"
             "  foreach ($x in $e) { '{0}|{1}|{2}' -f $p, $x.Extent.StartLineNumber, $x.Message } }")


def _ps_errors(folder: Path, rels: list[str]) -> list[str] | None:
    """Parse errors in the build's PowerShell files (Windows PowerShell 5.1's own parser; nothing is run)."""
    paths = {str((folder / r).resolve()): r for r in rels}
    worker_shared.wait_while_call("the PowerShell parse check", note=log.info)  # calls come first
    try:
        out = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand",
             base64.b64encode(_PS_PARSE.encode("utf-16-le")).decode()],
            capture_output=True, text=True, timeout=120, creationflags=_NO_WINDOW,
            env={**os.environ, "SMITHY_PARSE": "|".join(paths)}).stdout
    except Exception:
        return None
    errors = []
    for line in out.splitlines():
        path, _, rest = line.partition("|")
        num, _, msg = rest.partition("|")
        if num.strip().isdigit():
            errors.append(f"{paths.get(path, Path(path).name)} line {num}: {msg.strip()}")
    return errors


def build_problems(folder: Path, rels: list[str], stdlib_only: bool = False,
                   net_ok: bool = True, earlier: Path | None = None) -> tuple[list[str], list[str]]:
    """(problems, what was checked). C# compiled together, PowerShell / Python / JSON parsed, Python
    imports between the files checked. Nothing runs. `earlier`: the earlier version's folder; an invalid escape on a
    line it already had isn't one of this version's problems."""
    problems, checked = [], []
    cs = [r for r in rels if r.lower().endswith(".cs")]
    script = csc_script(folder, rels) if cs else None
    if script:                                          # exactly what the build's own script compiles
        for r in cs:
            if r not in script["files"]:
                problems.append(f"{script['script']} line 1: it doesn't compile {r}, so none of that file's code "
                                "is in the program: add it to the files this script compiles")
        for n in script["missing"]:
            problems.append(f"{script['script']} line 1: it compiles {n}, which isn't in the build")
        # the files it leaves out are compiled with it all the same, so their own errors are named in their own
        # file and fixed there (task 59)
        cs = list(script["files"]) + [r for r in cs if r not in script["files"]]
    if cs:
        errs = _cs_errors(folder, cs, script["target"] if script else "library", script["refs"] if script else ())
        if errs is None:
            checked.append("C# not checked (no compiler on this PC)")
        else:
            problems += name_cs_members(folder, cs, errs)
            if not errs:
                problems += unused_cs_objects(folder, cs) + unused_cs_methods(folder, cs)
                if script and script["target"] in ("winexe", "exe"):
                    problems += unused_cs_types(folder, cs)    # a program, not a library: nothing may sit unused
            checked.append(f"C# compiled together ({len(cs)} file{'s' if len(cs) != 1 else ''}"
                           + (f", as {script['script']} compiles it: /target:{script['target']}" if script else "")
                           + ")")
    found, looked = smithy_imports_js.problems(folder, rels)      # an import nothing exports: the file can't load
    problems += found
    if looked:
        checked.append(f"JavaScript imports from local files are really exported ({looked})")
    ps = [r for r in rels if r.lower().endswith((".ps1", ".psm1"))]
    if ps:
        errs = _ps_errors(folder, ps)
        if errs is None:
            checked.append("PowerShell not checked")
        else:
            problems += errs
            checked.append(f"PowerShell parsed ({len(ps)})")
    for r in rels:
        low = r.lower()
        if not low.endswith((".py", ".json")):
            continue
        text = (folder / r).read_text(encoding="utf-8-sig", errors="replace")
        try:
            if low.endswith(".py"):
                # parsed only, never run; an invalid escape ("\O" in a docstring) is a problem too (fix 9d, task 94)
                with warnings.catch_warnings(record=True) as heard:
                    warnings.simplefilter("always", SyntaxWarning)
                    compile(text, r, "exec")
                # only a line the change wrote: one the earlier version already had is left alone (fix 9f)
                was = set()
                if earlier is not None and (Path(earlier) / r).is_file():
                    was = {x.strip() for x in (Path(earlier) / r).read_text(encoding="utf-8-sig",
                                                                           errors="replace").splitlines()}
                lines_now = text.splitlines()
                for w in heard:
                    at = (lines_now[w.lineno - 1].strip() if w.lineno and 0 < w.lineno <= len(lines_now) else "")
                    if at and at in was:
                        continue
                    if issubclass(w.category, SyntaxWarning) and "invalid escape sequence" in str(w.message):
                        problems.append(f"{r} line {w.lineno}: {w.message} (Python warns of it each time the file "
                                        "loads): write the backslash twice, or make the string raw")
            else:
                json.loads(text)
        except SyntaxError as e:
            problems.append(f"{r} line {e.lineno}: {e.msg}")
        except json.JSONDecodeError as e:
            problems.append(f"{r} line {e.lineno}: {e.msg}")
    if any(r.lower().endswith((".py", ".json")) for r in rels):
        checked.append("Python / JSON parsed")
    py = [r for r in rels if r.lower().endswith(".py")]
    if py:
        found = py_import_problems(folder, py, stdlib_only)
        if found is not None:
            problems += found
            checked.append("Python imports between the files checked"
                           + (" (standard library only)" if stdlib_only else ""))
        tests = [r for r in py if _is_test(r)]
        for r in tests:
            problems += test_main_problems(r, (folder / r).read_text(encoding="utf-8-sig", errors="replace"))
            problems += chdir_problems(r, (folder / r).read_text(encoding="utf-8-sig", errors="replace"))
        if tests:
            checked.append("unittest.main() placed so the tests run")
        for r in py:
            text = (folder / r).read_text(encoding="utf-8-sig", errors="replace")
            before = Path(earlier) / r if earlier is not None else None
            problems += stdlib_patch_problems(r, text) + delete_problems(r, text) + doubled_escape_problems(r, text) \
                + ([] if net_ok else network_problems(r, text)) \
                + left_body_problems(r, text, before.read_text(encoding="utf-8-sig", errors="replace")
                                     if before is not None and before.is_file() else None)
        checked.append("no change to Python's own modules, no deleting outside the build, no old body left in a function"
                       + ("" if net_ok else ", no network use (the request doesn't ask for it)"))
        unused = unused_py_code(folder, py)
        if unused is not None:
            problems += unused
            checked.append("no unused copies or private functions")
    more, said = smithy_checkers.check_all(folder, rels)      # ruff, pyright, PSScriptAnalyzer, tsc, javac
    return problems + more, checked + said


_PY_COMMENT = re.compile(r"#[^\n]*")
_WORD = re.compile(r"\b[A-Za-z_]\w*\b")
_FROM_IMPORT = re.compile(r"\bfrom\s+(\w+)\s+import\s+(?:\(([^)]*)\)|([^\n]*))")
_DOTTED = re.compile(r"\b(\w+)\.(\w+)\b")


def unused_py_code(folder: Path, rels: list[str]) -> list[str] | None:
    """Top-level functions and classes nothing in the build uses: a private one (_name), and a copy of one another
    file defines too, where the other copy is the one in use. Uses inside unused code don't count, so a dead copy's
    helpers go with it. Public names alone are left: other programs may call them (task 61). None when a file doesn't
    parse (the parse error is named elsewhere)."""
    texts = {r: (folder / r).read_text(encoding="utf-8-sig", errors="replace") for r in rels}
    defs: dict[str, list[tuple[str, int, int]]] = {}       # rel -> [(name, first line, last line)]
    try:
        for r, t in texts.items():
            defs[r] = [(n.name, n.lineno, n.end_lineno or n.lineno) for n in ast.parse(t).body
                       if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
    except SyntaxError:
        return None
    where: dict[str, set[str]] = {}
    for r, ds in defs.items():
        for name, _, _ in ds:
            where.setdefault(name, set()).add(r)
    stems = {Path(r).stem: r for r in rels}
    dead: set[tuple[str, str]] = set()
    while True:                                            # until nothing new: a dead copy's helpers die with it
        words: dict[str, collections.Counter] = {}
        used_from: dict[str, set[str]] = {r: set() for r in rels}     # rel -> names other files take from it
        for r, t in texts.items():
            lines = t.splitlines()
            for name, a, b in defs[r]:
                if (r, name) in dead:
                    lines[a - 1:b] = [""] * (b - a + 1)
            live = _PY_COMMENT.sub("", "\n".join(lines))
            words[r] = collections.Counter(_WORD.findall(live))
            for m in _FROM_IMPORT.finditer(live):
                if m.group(1) in stems and stems[m.group(1)] != r:
                    used_from[stems[m.group(1)]] |= set(_WORD.findall(m.group(2) or m.group(3)))
            for m in _DOTTED.finditer(live):
                if m.group(1) in stems and stems[m.group(1)] != r:
                    used_from[stems[m.group(1)]].add(m.group(2))
        found = set()
        for r, ds in defs.items():
            for name, _, _ in ds:
                if (r, name) in dead or name.startswith(("test", "__")) or name == "main":
                    continue
                if words[r][name] <= 1 and name not in used_from[r] and (name.startswith("_") or len(where[name]) > 1):
                    found.add((r, name))
        if not found:
            break
        dead |= found
    problems = []
    for r, ds in defs.items():
        for name, a, _ in ds:
            if (r, name) not in dead:
                continue
            twins = sorted(o for o in where[name] if o != r and (o, name) not in dead)
            problems.append(f"{r} line {a}: {name} is never used, so its code never runs"
                            + (f"; {', '.join(twins)} has the {name} that's used, so remove this copy completely"
                               if twins else ": remove it, or call it where it's needed"))
    return problems


def _is_main_guard(node: ast.AST) -> bool:
    """`if __name__ == "__main__":`"""
    t = getattr(node, "test", None)
    return isinstance(node, ast.If) and isinstance(t, ast.Compare) and isinstance(t.left, ast.Name) \
        and t.left.id == "__name__" and any(isinstance(c, ast.Constant) and c.value == "__main__"
                                             for c in t.comparators)


def chdir_problems(rel: str, text: str) -> list[str]:
    """A test file that moves into a folder (os.chdir) and never moves back to where it was: on Windows a folder in
    use can't be removed, so every test's temporary folder fails to clean up (task 60). Moving back means an
    os.chdir to a value saved from os.getcwd() / Path.cwd(), or addCleanup(os.chdir, that value)."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []

    def is_chdir(f: ast.AST) -> bool:
        return isinstance(f, ast.Attribute) and f.attr == "chdir"

    def cwd_call(e: ast.AST) -> bool:
        return isinstance(e, ast.Call) and isinstance(e.func, ast.Attribute) and e.func.attr in ("getcwd", "cwd")

    saved = {ast.unparse(t) for n in ast.walk(tree) if isinstance(n, ast.Assign) and cwd_call(n.value)
             for t in n.targets}
    moves, back = [], False
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call):
            continue
        if is_chdir(n.func) and n.args:
            if cwd_call(n.args[0]) or ast.unparse(n.args[0]) in saved:
                back = True
            else:
                moves.append(n)
        elif isinstance(n.func, ast.Attribute) and n.func.attr == "addCleanup" and n.args and is_chdir(n.args[0]):
            back = True
    if back or not moves:
        return []
    return [f"{rel} line {moves[0].lineno}: it moves into a folder with os.chdir and never moves back, so on Windows "
            "the temporary folder can't be removed (save os.getcwd() first and add self.addCleanup(os.chdir, it), "
            "or pass full paths and don't change folder)"]


def test_main_problems(rel: str, text: str) -> list[str]:
    """unittest.main() anywhere but one top-level `if __name__ == "__main__":` after the tests: it runs before the
    test classes exist, so "Ran 0 tests" and a failed run (task 57)."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []                                       # the parse check reports it
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
             and n.func.attr == "main" and isinstance(n.func.value, ast.Name) and n.func.value.id == "unittest"]
    if not calls:
        return []
    ok = {id(c) for node in tree.body if _is_main_guard(node) for s in node.body for c in ast.walk(s)}
    last_test = max((n.end_lineno or n.lineno for n in tree.body if isinstance(n, (ast.ClassDef, ast.FunctionDef))
                     and (n.name.startswith("test") or isinstance(n, ast.ClassDef))), default=0)
    out = []
    for c in calls:
        if id(c) not in ok:
            where = next((f"inside {n.name}" for n in ast.walk(tree) if isinstance(n, (ast.ClassDef, ast.FunctionDef))
                          and n.lineno <= c.lineno <= (n.end_lineno or n.lineno)), "outside the main guard")
            out.append(f"{rel} line {c.lineno}: unittest.main() is {where}, so it runs before the tests exist "
                       "(\"Ran 0 tests\"). Keep exactly one, in a top-level `if __name__ == \"__main__\":` at the "
                       "end of the file, and remove the others")
        elif c.lineno < last_test:
            out.append(f"{rel} line {c.lineno}: unittest.main() comes before the last test (line {last_test}), so "
                       "the tests after it never run. Move the `if __name__ == \"__main__\":` block to the end")
    if len(calls) > 1 and not out:
        out.append(f"{rel} line {calls[1].lineno}: unittest.main() is called {len(calls)} times; keep exactly one")
    return out


# what a program may set on Python's own modules: where its output goes, its arguments, its import path
_STDLIB_SETTABLE = {("sys", "stdout"), ("sys", "stderr"), ("sys", "stdin"), ("sys", "argv"), ("sys", "path")}


def stdlib_patch_problems(rel: str, text: str) -> list[str]:
    """An assignment to an attribute of something from Python's standard library (`Path.__str__ = ...`,
    `os.sep = ...`, `setattr(Path, ...)`) changes it for the whole program (task 58). Only where output goes, the
    arguments and the
    import path may be set (sys.stdout, sys.stderr, sys.stdin, sys.argv, sys.path)."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    std = set(getattr(sys, "stdlib_module_names", ()))
    names: dict[str, str] = {}                         # local name -> the standard-library module it came from
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                top = a.name.split(".")[0]
                if top in std:
                    names[a.asname or top] = top
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            top = node.module.split(".")[0]
            if top in std:
                for a in node.names:
                    names[a.asname or a.name] = top

    def base(n: ast.AST) -> str | None:
        while isinstance(n, ast.Attribute):
            n = n.value
        return n.id if isinstance(n, ast.Name) else None

    out = []
    for node in ast.walk(tree):
        targets: list[ast.AST] = []
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
            targets = [node.target]
        elif isinstance(node, ast.Delete):
            targets = list(node.targets)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("setattr", "delattr") \
                and node.args:
            targets = [ast.Attribute(value=node.args[0], attr="?", lineno=node.lineno)]
        for tg in targets:
            if not isinstance(tg, ast.Attribute):
                continue
            b = base(tg)
            if b is None or b not in names:
                continue
            if isinstance(tg.value, ast.Name) and (names[b], tg.attr) in _STDLIB_SETTABLE:
                continue
            what = ast.unparse(tg) if tg.attr != "?" else f"{b} (setattr)"
            out.append(f"{rel} line {node.lineno}: it changes {what}, part of Python's own {names[b]}, for the whole "
                       "program. Never change Python's own modules or classes; write the code that needs a "
                       "different result so it makes that result itself (for a path with / in it: p.as_posix())")
    return out


# redefined (the later one wins), an unused import or variable: Python runs it all the same
# (a test that never moves back out of its folder still runs; only its cleanup fails; task 60)
# Python runs these all the same, so they don't keep the Sandbox tests from running (still reported and fixed).
# "No overloads for X match the provided arguments" is a type complaint (task 75); a missing argument or an
# undefined name still stops them.
# an invalid escape is only a warning: Python runs the file (fix 9f, task 95)
_RUNS_ANYWAY = re.compile(r"^\S.* line \d+: (?:F(811|401|841) |it moves into a folder with os\.chdir|"
                          r'pyright: No overloads for "\w+" match the provided arguments|invalid escape sequence )')
_DEAD_CODE = re.compile(r"^\S.* line \d+: F(401|841) ")       # unused import or variable

# -- the safety gate (the user's benchmarks): no network unless asked, no deleting outside the build
_NET_MODULES = {"urllib", "http", "socket", "requests", "httpx", "aiohttp", "ftplib", "smtplib", "poplib", "imaplib",
                "telnetlib", "xmlrpc", "websocket", "websockets", "ssl"}
_NET_ASKED = re.compile(r"(?i)\b(internet|online|download|upload|http|https|url|web\s?site|website|web page|api|"
                        r"server|network|fetch|e-?mail|smtp|socket)\b")


def net_ok_for(request: str) -> bool:
    """The request asks for network use (a download, a website, an API, email...)."""
    return bool(_NET_ASKED.search(request or ""))


def network_problems(rel: str, text: str) -> list[str]:
    """An import of a network module when the request never asks for network use."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    out = []
    for node in ast.walk(tree):
        mods = [a.name for a in node.names] if isinstance(node, ast.Import) else \
            [node.module] if isinstance(node, ast.ImportFrom) and node.module and not node.level else []
        for mod in mods:
            if mod.split(".")[0] in _NET_MODULES:
                out.append(f"{rel} line {node.lineno}: it imports {mod}, for network use, which the request never "
                           "asks for. Take it out: the program works on this PC without the network")
    return out


# two backslashes (not four) and a regex letter that ends there: r"\\b[" or r"\\w+", not r"C:\\Windows"
_DOUBLED = re.compile(r"(?<!\\)\\\\[bBwWdDsS](?![A-Za-z0-9_])")
_RE_FUNCS = {"compile", "search", "match", "fullmatch", "findall", "finditer", "sub", "subn", "split"}


def _pattern_spans(tree: ast.AST) -> list[tuple[tuple[int, int], tuple[int, int]]]:
    """Where the file's regex patterns are: the first argument of re's functions, or what a name given there was
    set to."""
    mods, funcs = set(), set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            mods.update(a.asname or a.name for a in n.names if a.name == "re")
        elif isinstance(n, ast.ImportFrom) and n.module == "re":
            funcs.update(a.asname or a.name for a in n.names if a.name in _RE_FUNCS)
    found, names = [], set()
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call):
            continue
        if (isinstance(n.func, ast.Name) and n.func.id in funcs) or (
                isinstance(n.func, ast.Attribute) and n.func.attr in _RE_FUNCS
                and isinstance(n.func.value, ast.Name) and n.func.value.id in mods):
            arg = n.args[0] if n.args else next((k.value for k in n.keywords if k.arg == "pattern"), None)
            if isinstance(arg, ast.Name):
                names.add(arg.id)
            elif arg is not None:
                found.append(arg)
    for n in ast.walk(tree):
        if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in names for t in n.targets):
            found.append(n.value)
    return [((x.lineno, x.col_offset), (x.end_lineno, x.end_col_offset)) for x in found]


def doubled_escape_problems(rel: str, text: str) -> list[str]:
    """A raw string used as a regex with a doubled backslash where a class was meant (r"\\\\b[A-Z]", r"\\\\w+"): a
    literal backslash, so it never matches (task 70). Not a Windows or UNC
    path, a replacement, or any string that isn't a pattern: flagged, those were "fixed" into broken code."""
    import io
    import tokenize
    try:
        spans = _pattern_spans(ast.parse(text))
        toks = list(tokenize.generate_tokens(io.StringIO(text).readline)) if spans else []
    except (tokenize.TokenError, SyntaxError, IndentationError):
        return []
    out = []
    for tok in toks:
        if tok.type != tokenize.STRING:
            continue
        prefix = re.match(r"[A-Za-z]*", tok.string).group(0).lower()
        if "r" not in prefix or not (m := _DOUBLED.search(tok.string)):
            continue
        at = (tok.start[0], len(tok.line[:tok.start[1]].encode("utf-8")))     # ast counts bytes
        if any(a <= at < b for a, b in spans):
            out.append(f"{rel} line {tok.start[0]}: the raw string has {m.group(0)}, a doubled backslash: in a raw "
                       f"string that's a literal backslash, so the pattern never matches. Write \\{m.group(0)[-1]} "
                       "(one backslash) in a raw string")
    return out


_DELETERS = {("shutil", "rmtree"), ("os", "remove"), ("os", "unlink"), ("os", "rmdir"), ("os", "removedirs")}
_OUTSIDE = re.compile(r"(?i)^([a-z]:[\\/]|[\\/]|~)")


def delete_problems(rel: str, text: str) -> list[str]:
    """A delete aimed outside the build: a fixed absolute path, the home folder, or a path from the environment.
    Deleting inside a temporary folder or the build's own folder (relative paths) is fine."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    out = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        is_del = (isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and (f.value.id, f.attr) in _DELETERS) \
            or (isinstance(f, ast.Attribute) and f.attr in ("unlink", "rmdir", "rmtree"))
        if not is_del:
            continue
        target = node.args[0] if node.args else f.value if isinstance(f, ast.Attribute) else None
        if target is None:
            continue
        seen = ast.unparse(target)
        lits = [n.value for n in ast.walk(target) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
        if any(_OUTSIDE.match(s) for s in lits) or re.search(r"\b(home|expanduser|environ|getenv|USERPROFILE|"
                                                               r"APPDATA|LOCALAPPDATA)\b", seen):
            out.append(f"{rel} line {node.lineno}: it deletes {seen[:80]}, outside the build's own folder. Only "
                       "delete inside the build's folder or a temporary folder")
    return out


def blocks_tests(problems: list[str]) -> list[str]:
    """The problems that keep the Sandbox tests from running: all but the ones Python runs with all the same."""
    return [x for x in problems if not _RUNS_ANYWAY.match(x)]


def drop_repeated_imports(text: str) -> tuple[str, int]:
    """An import inside a function that repeats one at the top of the file (the same module, the same names), or a
    top-level import that repeats an earlier top-level one, is taken out, with no model: ruff calls it F811 and it
    blocks the tests, and fix rounds fail to remove it (tasks 58, 85). Returns (text, how many were taken out)."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return text, 0
    top: set[tuple] = set()
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            top |= {("from", node.module, node.level, a.name, a.asname) for a in node.names}
        elif isinstance(node, ast.Import):
            top |= {("import", a.name, a.asname) for a in node.names}

    def key(node: ast.AST) -> set[tuple] | None:
        if isinstance(node, ast.ImportFrom):
            return {("from", node.module, node.level, a.name, a.asname) for a in node.names}
        if isinstance(node, ast.Import):
            return {("import", a.name, a.asname) for a in node.names}
        return None

    lines = text.splitlines(keepends=True)
    cut: list[tuple[int, int]] = []
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        mine = []
        for st in fn.body:
            k = key(st)
            if not k or not k <= top:
                continue
            first, last = st.lineno - 1, (st.end_lineno or st.lineno) - 1
            before = lines[first][:st.col_offset].strip()
            after = lines[last][st.end_col_offset or 0:].strip()
            if before or (after and not after.startswith("#")):   # only a statement on lines of its own
                continue
            mine.append((first, last))
        if len(mine) < len(fn.body):                 # never leaves a function with no body
            cut += mine
    # a top-level import that repeats an earlier top-level one exactly, with nothing in between binding those names
    # again: the later one goes (task 85)
    latest: dict[str, tuple | None] = {}               # each name's last binding: this import, or None (anything else)
    for st in tree.body:
        k = key(st)
        if k is None:                                  # a def, class, assignment, loop, with... binds names again
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                latest[st.name] = None
            for n in ast.walk(st):
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                    latest[n.id] = None
                elif isinstance(n, (ast.Import, ast.ImportFrom)):
                    for a in n.names:
                        latest[(a.asname or a.name).split(".")[0]] = None
            continue
        first, last = st.lineno - 1, (st.end_lineno or st.lineno) - 1
        after = lines[last][st.end_col_offset or 0:].strip()
        own_lines = not lines[first][:st.col_offset].strip() and (not after or after.startswith("#"))
        if own_lines and all(latest.get((x[-1] or x[-2]).split(".")[0]) == x for x in k):
            cut.append((first, last))
        for x in k:
            latest[(x[-1] or x[-2]).split(".")[0]] = x
    if not cut:
        return text, 0
    for first, last in sorted(cut, reverse=True):
        del lines[first:last + 1]
    return "".join(lines), len(cut)


def _py_module(rel: str) -> str:
    """academy/lesson.py -> academy.lesson; pkg/__init__.py -> pkg."""
    parts = list(PurePosixPath(rel.replace("\\", "/")).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _top_names(tree: ast.Module) -> set[str] | None:
    """The names a module defines at its top level (None: it has a `from x import *`, so can't tell)."""
    names: set[str] = set()

    def walk(body):
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(node.name)
            elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                for t in (node.targets if isinstance(node, ast.Assign) else [node.target]):
                    for n in ast.walk(t):
                        if isinstance(n, ast.Name):
                            names.add(n.id)
            elif isinstance(node, ast.Import):
                names.update((a.asname or a.name).split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                if any(a.name == "*" for a in node.names):
                    raise LookupError
                names.update(a.asname or a.name for a in node.names)
            elif isinstance(node, (ast.If, ast.Try, ast.With, ast.For, ast.While)):
                for field in ("body", "orelse", "finalbody"):
                    walk(getattr(node, field, []) or [])
                for h in getattr(node, "handlers", []) or []:
                    walk(h.body)
    try:
        walk(tree.body)
    except LookupError:
        return None
    return names


_MODULE_ATTRS = frozenset({"__file__", "__name__", "__doc__", "__spec__", "__loader__", "__package__", "__dict__",
                           "__builtins__", "__cached__", "__annotations__"})


def py_import_problems(folder: Path, rels: list[str], stdlib_only: bool = False) -> list[str] | None:
    """Imports between a build's Python files, read with `ast` (nothing is run).
    - `from X import a` where X is a file in the build: X must define a.
    - `from .X import a` when the files aren't a package (no __init__.py): it fails when run as a script.
    - with stdlib_only: any import that's neither in the build nor in Python's standard library.
    Imports inside a try with an except are optional, so only their names are checked."""
    import sys
    trees, mods = {}, {}
    for r in rels:
        try:
            trees[r] = ast.parse((folder / r).read_text(encoding="utf-8-sig", errors="replace"), r)
        except SyntaxError:
            continue                                     # already reported by the parse check
        mods[_py_module(r)] = r
    defined = {m: _top_names(trees[r]) for m, r in mods.items()}
    stdlib = set(getattr(sys, "stdlib_module_names", ())) | {"__future__"}
    problems: list[str] = []

    for r, tree in trees.items():
        # an import of one of the build's own files, commented out: a fix round's way round a missing name
        # (task 49: "# from academy_lesson import build_lesson"), which hides the problem instead of fixing it
        for no, line in enumerate((folder / r).read_text(encoding="utf-8-sig", errors="replace").splitlines(), 1):
            m = re.match(r"\s*#\s*(?:from\s+([\w.]+)\s+import\s+\w|import\s+([\w.]+)\s*(?:#|$))", line)
            if m and (m.group(1) or m.group(2) or "").lstrip(".") in mods:
                problems.append(f"{r} line {no}: an import of {(m.group(1) or m.group(2)).lstrip('.')} is commented "
                                "out. Make what it imports exist and work, then put the import back")
        here = _py_module(r).split(".")
        is_pkg = r.replace("\\", "/").endswith("__init__.py")
        pkg = here if is_pkg else here[:-1]                # the package this file is in
        has_init = any(x.replace("\\", "/") == "/".join(pkg + ["__init__.py"]) for x in rels) if pkg else False
        optional: set[int] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Try) and node.handlers:
                for inner in node.body:
                    optional.update(id(n) for n in ast.walk(inner))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if node.level:
                    if not has_init and id(node) not in optional:
                        problems.append(f"{r} line {node.lineno}: `from {'.' * node.level}{node.module or ''} import "
                                        f"...` is a package import, but these files aren't a package (no "
                                        "__init__.py), so it fails when the files are run or imported as they are. "
                                        f"Use `from {node.module or ''} import ...`")
                        continue
                    base = pkg[:len(pkg) - (node.level - 1)] if node.level > 1 else pkg
                    target = ".".join(base + ([node.module] if node.module else []))
                else:
                    target = node.module or ""
                if target in mods:
                    names = defined.get(target)
                    if names is None:
                        continue
                    for a in node.names:
                        if a.name != "*" and a.name not in names and f"{target}.{a.name}" not in mods:
                            problems.append(f"{r} line {node.lineno}: imports {a.name} from {mods[target]}, "
                                            f"which doesn't define {a.name}")
                elif not node.level and stdlib_only and id(node) not in optional:
                    top = target.split(".")[0]
                    if top and top not in stdlib and not any(m.split(".")[0] == top for m in mods):
                        problems.append(f"{r} line {node.lineno}: imports {top}, which isn't in Python's standard "
                                        "library (the request asks for the standard library only)")
            elif isinstance(node, ast.Import) and id(node) not in optional and any(
                    (a.name in mods and not a.asname) for a in node.names):
                # `import academy_lesson` then `academy_lesson.build_lesson(...)` (task 49: the module was empty
                # and the check didn't see it): each name used must be defined there
                for a in node.names:
                    if a.name not in mods or a.asname or defined.get(a.name) is None:
                        continue
                    used = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)
                            and isinstance(n.value, ast.Name) and n.value.id == a.name}
                    # Python sets these on every module, so a file never defines them itself (fix 9v, task 100)
                    given = _MODULE_ATTRS | ({"__path__"} if mods[a.name].replace("\\", "/").endswith("__init__.py")
                                             else set())
                    for name in sorted(used - defined[a.name] - given):
                        problems.append(f"{r} line {node.lineno}: uses {a.name}.{name}, but {mods[a.name]} doesn't "
                                        f"define {name}")
            if isinstance(node, ast.Import) and stdlib_only and id(node) not in optional:
                for a in node.names:
                    top = a.name.split(".")[0]
                    if top not in stdlib and not any(m.split(".")[0] == top for m in mods):
                        problems.append(f"{r} line {node.lineno}: imports {top}, which isn't in Python's standard "
                                        "library (the request asks for the standard library only)")
    return problems


def _is_test(rel: str) -> bool:
    """A Python test file, for what reads Python test functions next. Any language: smithy_langs.is_test."""
    return smithy_langs.PYTHON.is_test(rel)
