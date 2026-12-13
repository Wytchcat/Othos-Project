"""The Smithy: a build that starts from a request folder (changes A and B of
`Smithy plan 2026-11-29 - customer request folders and the chart rung.md`).

A request folder holds REQUEST.md (the request, word for word) and the customer's own files: data the program reads
and tests that decide when it's done. `smithy.py add build --from FOLDER` takes a copy of the folder into The Smithy's
drafts (`drafts\\smithy\\given\\...`) and records each file's SHA-256, so the worker never reads outside its own folders
and a later change to the folder can't slip in.

A. Every given file is **locked**: it is copied into the build's folder as it is, it is never planned, written or
   edited, and before each check, each test run and at the end it is compared with its copy and put back by code if
   it differs (said in the result). When the folder gives tests, no tests are written from the request: the given
   ones are the yardstick, and none of them is ever judged wrong.
B. A given **data** file (not code, not a test) goes to the model by its shape only: its first lines, its line count
   and its hash. The program and the tests read the whole file in the build's folder.
F. A given **code** file (not a test) over SHOW_CODE_WHOLE lines goes by its shape too (rung 1b): its size and
   hash, its first comments and imports, and each exported name with its signature and the comments above it. Tests
   are always whole (the model reads the yardstick it's held to), and so is a file the request lists under
   `## Read whole`.

Nothing here calls a model or runs anything.
"""
from __future__ import annotations

import hashlib
import re
import shutil
import time
from pathlib import Path, PurePosixPath

import smithy_langs

REQUEST_FILE = "REQUEST.md"
MAX_FILES = 200
MAX_BYTES = 5_000_000                  # one file
MAX_TOTAL = 20_000_000                 # the whole folder
SHOW_LINES = 20                        # a data file's first lines shown to the model
SHOW_WHOLE = 40                        # a data file this short is shown whole
SHOW_CODE_WHOLE = 80                   # a code file this short is shown whole
DATA_EXT = {".txt", ".csv", ".tsv", ".dat", ".json", ".xml", ".yaml", ".yml", ".ini", ".tab"}
CODE_EXT = {".js", ".mjs", ".cjs", ".py"}
# never taken from a request folder (the same kinds of names worker_files keeps private)
_PRIVATE = re.compile(r"(?i)(^|/)(\.env[^/]*|\.git(/|$)|state/|brain/|profile\.md$|personal\.json$|"
                      r"[^/]*(secret|password|passwd|credential|token|apikey|api_key|private[_-]?key)[^/]*$|"
                      r"[^/]*\.(pem|key|pfx|p12|kdbx|sqlite|db)$|id_rsa[^/]*$)")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def is_test(rel: str) -> bool:
    """A test file in any language The Smithy knows: the one rule (smithy_langs), so a test is never given but not run."""
    return smithy_langs.is_test(rel)


def is_data(rel: str) -> bool:
    return not is_test(rel) and PurePosixPath(rel).suffix.lower() in DATA_EXT


def is_code(rel: str) -> bool:
    return not is_test(rel) and PurePosixPath(rel).suffix.lower() in CODE_EXT


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "request"


def read_folder(folder: Path) -> tuple[str, dict[str, bytes]]:
    """REQUEST.md's text and every other file of the folder, by its path inside it (forward slashes). Refused, with
    the reason, for a missing REQUEST.md, a link, a private name, a file that isn't UTF-8 text, or too much."""
    folder = Path(folder)
    if not folder.is_dir():
        raise ValueError(f"no such folder: {folder}")
    req = folder / REQUEST_FILE
    if not req.is_file():
        raise ValueError(f"the folder has no {REQUEST_FILE}")
    files: dict[str, bytes] = {}
    total = 0
    for x in sorted(folder.rglob("*")):
        rel = x.relative_to(folder).as_posix()
        if x.is_symlink():
            raise ValueError(f"{rel} is a link; a request folder holds only plain files")
        if x.is_dir() or rel == REQUEST_FILE or any(p == "__pycache__" for p in rel.split("/")):
            continue
        if _PRIVATE.search(rel):
            raise ValueError(f"{rel} has a private name; it's never taken into a build")
        data = x.read_bytes()
        if len(data) > MAX_BYTES:
            raise ValueError(f"{rel} is {len(data):,} bytes, over {MAX_BYTES:,}")
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError(f"{rel} isn't UTF-8 text; only text files can be given") from None
        total += len(data)
        files[rel] = data
    if len(files) > MAX_FILES:
        raise ValueError(f"the folder has {len(files)} files, over {MAX_FILES}")
    if total > MAX_TOTAL:
        raise ValueError(f"the folder holds {total:,} bytes, over {MAX_TOTAL:,}")
    text = req.read_bytes().decode("utf-8-sig")
    if not text.strip():
        raise ValueError(f"{REQUEST_FILE} is empty")
    return text, files


def given_block(files: dict[str, bytes]) -> str:
    """The lines added to the request, so every step knows which files are given and locked."""
    if not files:
        return ""
    lines = ["", "", "## Given files (locked: copied into the build as they are; never planned, written or changed)"]
    for rel, data in sorted(files.items()):
        kind = "test" if is_test(rel) else "data" if is_data(rel) else "file"
        n = len(data.decode("utf-8").splitlines())
        lines.append(f"- `{rel}` ({kind}, {n} lines)")
    if any(is_test(r) for r in files):
        lines.append("The given tests decide when the build is done; no other tests are written from this request.")
    return "\n".join(lines) + "\n"


def from_folder(folder: Path, drafts: Path, now: float | None = None) -> dict:
    """The params of a build from a request folder: its request (REQUEST.md plus the given-files block), the copy taken
    now under `drafts/given/` and each given file's SHA-256."""
    text, files = read_folder(folder)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
    copy = Path(drafts) / "given" / f"{stamp}-{_slug(Path(folder).name)}"
    if copy.exists():
        raise ValueError(f"{copy} already exists; try again in a second")
    for rel, data in files.items():
        target = copy / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    (copy / REQUEST_FILE).parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(Path(folder) / REQUEST_FILE, copy / REQUEST_FILE)
    return {"request": text.rstrip() + given_block(files), "path": "",
            "given_dir": str(copy), "given": {rel: sha256(data) for rel, data in sorted(files.items())},
            "given_from": str(Path(folder))}


KEYS = ("given", "given_dir", "given_from")


def carry(src: dict, dst: dict) -> dict:
    """`dst` with `src`'s given-file keys (a plan's yes and a revised plan keep them)."""
    for k in KEYS:
        if src.get(k):
            dst[k] = src[k]
    return dst


def checked(p: dict, drafts: Path) -> dict:
    """The given-file keys of a task's params, checked again before it runs: the copy must be under
    `drafts/given/`, and every path a plain relative one with a SHA-256. {} when there are none."""
    if not p.get("given"):
        return {}
    root = (Path(drafts) / "given").resolve()
    where = Path(str(p.get("given_dir") or "")).resolve()
    if root not in where.parents:
        raise ValueError("the given files' copy isn't in The Smithy's drafts\\smithy\\given folder")
    files = p["given"]
    if not isinstance(files, dict) or len(files) > MAX_FILES:
        raise ValueError("the given files' list can't be read")
    for rel, h in files.items():
        pp = PurePosixPath(str(rel))
        if pp.is_absolute() or ".." in pp.parts or "\\" in str(rel) or ":" in str(rel) or _PRIVATE.search(str(rel)) \
                or not re.fullmatch(r"[0-9a-f]{64}", str(h)):
            raise ValueError(f"the given file {rel!r} can't be taken")
    return {"given": dict(files), "given_dir": str(where), "given_from": str(p.get("given_from", ""))[:500]}


def given(p: dict) -> dict[str, str]:
    """{path: sha256} of a build's given files ({} for an ordinary build)."""
    return dict(p.get("given") or {})


def place(folder: Path, p: dict) -> dict[str, str]:
    """Copies every given file into the build's folder (checked against its hash) and returns their texts. A copy that
    no longer matches what was queued stops the build."""
    out: dict[str, str] = {}
    src = Path(p.get("given_dir") or "")
    for rel, want in given(p).items():
        data = (src / rel).read_bytes() if (src / rel).is_file() else None
        if data is None or sha256(data) != want:
            raise ValueError(f"the given file {rel} changed or went missing after the build was queued "
                             f"({src}); queue it again from the request folder")
        target = Path(folder) / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.is_file() or target.read_bytes() != data:
            target.write_bytes(data)
        out[rel] = data.decode("utf-8")
    return out


def put_back(folder: Path, p: dict, written: dict[str, str]) -> list[str]:
    """Every given file in the build's folder that differs from its copy (or is gone) is written back; `written` gets the
    given text again. Returns the files put back, in order."""
    back: list[str] = []
    src = Path(p.get("given_dir") or "")
    for rel in given(p):
        data = (src / rel).read_bytes()
        target = Path(folder) / rel
        text = data.decode("utf-8")
        if not target.is_file() or target.read_bytes() != data:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            back.append(rel)
        written[rel] = text
    return back


def _plain(rel: str) -> bool:
    pp = PurePosixPath(rel)
    return bool(rel) and not (pp.is_absolute() or ".." in pp.parts or "\\" in rel or ":" in rel or _PRIVATE.search(rel))


_GEN_HEAD = re.compile(r"(?mi)^#{1,6}[ \t]*Generated files\b[^\n]*$")
_GEN_LINE = re.compile(r"^\s*(?:[-*]\s+)?`?([^`\s]+?)`?\s*<-\s*`?([^`\s]+?)`?\s*$")


def generated(request: str, given_files=()) -> tuple[dict[str, str], list[str]]:
    """C2 (rung 1b): {generated file: its generator} from the request's `## Generated files` section, one
    `path <- generator` line each, and what is wrong with it. A generated file is made by its generator (a JavaScript
    program the build writes) inside the Sandbox, before the tests; the model never writes it."""
    head = _GEN_HEAD.search(request or "")
    if not head:
        return {}, []
    section = re.split(r"(?m)^#{1,6}[ \t]", request[head.end():], maxsplit=1)[0]
    made: dict[str, str] = {}
    bad: list[str] = []
    for line in filter(str.strip, section.splitlines()):
        m = _GEN_LINE.match(line)
        path, gen = m.groups() if m else ("", "")
        why = ("isn't `path <- generator`" if not m else
               "has a path outside the build (or a private one)" if not (_plain(path) and _plain(gen)) else
               "has a generator that isn't a .js, .mjs or .cjs program" if PurePosixPath(gen).suffix.lower() not in CODE_EXT - {".py"} else
               "names a given file, which is locked" if path in given_files or gen == path else
               "names a file twice" if path in made else "")
        if why:
            bad.append(f"the line {line.strip()[:80]!r} {why}")
        else:
            made[path] = gen
    return made, bad


def generated_for(p: dict) -> tuple[dict[str, str], list[str]]:
    return generated(str(p.get("request", "")), given(p))


def generated_kw(p: dict) -> dict:
    """The keyword for the Sandbox run: {"generated": {...}} when the request has generated files, else nothing (an
    ordinary build calls the run exactly as before)."""
    made = generated_for(p)[0]
    return {"generated": made} if made else {}


def generated_problems(p: dict, written: dict[str, str]) -> list[str]:
    """Build problems of a request's generated files: a section that can't be read, a generator the build doesn't have."""
    made, bad = generated_for(p)
    return ([f"the request's `Generated files` section: {x}" for x in bad]
            + [f"{gen}: the request says `{path}` is made by it, but the build has no {gen} (the generator is a "
               "program file of the build)" for path, gen in made.items() if gen not in written])


def drop_generated(folder: Path, p: dict, written: dict[str, str]) -> list[str]:
    """A generated file the model wrote anyway is taken out of the build (the Sandbox makes it)."""
    out = []
    for rel in generated_for(p)[0]:
        if rel in written:
            written.pop(rel)
            (Path(folder) / rel).unlink(missing_ok=True)
            out.append(rel)
    return out


def generated_lines(folder: Path, p: dict) -> list[str]:
    """For the result: each generated file, its generator and its hash, or that the Sandbox didn't make it."""
    out = []
    for rel, gen in generated_for(p)[0].items():
        f = Path(folder) / rel
        out.append(f"**Generated by the Sandbox from `{gen}`:** `{rel}` {sha256(f.read_bytes())[:16]} (not written by the "
                   "model, not scanned as its code)" if f.is_file() else
                   f"**Not generated:** `{rel}` (the Sandbox test run didn't make it from `{gen}`)")
    return out


def drop_from_plan(files: list[dict], p: dict) -> tuple[list[dict], list[str]]:
    """The plan without the given files (copied in, never written) and the generated ones (made in the Sandbox)."""
    have = set(given(p)) | set(generated_for(p)[0])
    keep = [f for f in files if PurePosixPath(str(f.get("path", ""))).as_posix() not in have]
    return keep, sorted(str(f.get("path")) for f in files if f not in keep)


def has_tests(p: dict) -> bool:
    return any(is_test(r) for r in given(p))


def test_names(p: dict) -> set[str]:
    """The test functions of the given tests (`def test_...` in .py, `check('...'` names aren't functions)."""
    names: set[str] = set()
    src = Path(p.get("given_dir") or "")
    for rel in given(p):
        if is_test(rel) and rel.endswith(".py") and (src / rel).is_file():
            names |= set(re.findall(r"(?m)^\s*def (test_\w+)", (src / rel).read_text(encoding="utf-8")))
    return names


def shape(rel: str, text: str, sha: str = "") -> str:
    """What the model is shown of a given data file: its first lines, its size and hash (whole when it's short)."""
    lines = text.splitlines()
    if len(lines) <= SHOW_WHOLE:
        return text
    head = "\n".join(lines[:SHOW_LINES])
    return (f"(given data, locked: {len(lines)} lines{', sha256 ' + sha[:16] if sha else ''}; only the first "
            f"{SHOW_LINES} are shown here. The whole file is in the build's folder at `{rel}`, for the code and the "
            f"tests to read; never copy its values into the code.)\n{head}\n(... {len(lines) - SHOW_LINES} more lines)")


def _js_states(text: str) -> list[str]:
    """What each line of a JavaScript file starts inside: "code", "block" (a /* */ comment) or "text" (a string or
    template). A small scanner, not a parser: a regular expression holding a quote can mislead it."""
    states, state, i, n = ["code"], "code", 0, len(text)
    while i < n:
        c, nxt = text[i], text[i + 1:i + 2]
        if c == "\n":
            if state in ("line", "'", '"'):
                state = "code"
            states.append({"block": "block", "`": "text"}.get(state, "code"))
        elif state == "code":
            if c + nxt == "//":
                state = "line"
            elif c + nxt == "/*":
                state, i = "block", i + 1
            elif c in "'\"`":
                state = c
        elif state == "block" and c + nxt == "*/":
            state, i = "code", i + 1
        elif state in ("'", '"', "`") and c == "\\":
            i += 1
        elif state in ("'", '"', "`") and c == state:
            state = "code"
        i += 1
    return states


_COMMENT = re.compile(r"\s*(//|/\*|\*)")


def _js_outline(text: str) -> str:
    """A JavaScript file's first comments, its import lines, and each export's signature line with the comment
    lines directly above it. "" when it exports nothing."""
    lines, states = [x.rstrip("\r") for x in text.split("\n")], _js_states(text)
    out, exports = [], 0
    for i, line in enumerate(lines[:10]):              # the file's first comment block
        if not (states[i] == "block" or _COMMENT.match(line)):
            break
        out.append(line)
    head = len(out)
    for i, line in enumerate(lines):
        if states[i] != "code" or not re.match(r"\s*(import|export)\b", line):
            continue
        if line.lstrip().startswith("export"):
            exports += 1
            j = i - 1                                  # the comment directly above, its nearest block: 8 lines
            while j >= 0 and (states[j] == "block" or _COMMENT.match(lines[j])):
                j -= 1
            above = lines[max(j + 1, head):i]              # the header's comment isn't shown twice
            if above and above[-1].rstrip().endswith("*/"):
                above = above[max((k for k, x in enumerate(above) if x.lstrip().startswith("/*")), default=0):]
            else:
                above = above[next((k for k in range(len(above), 0, -1) if not above[k - 1].lstrip()
                                    .startswith("//")), 0):]
            out += above[:8] + (["    (... comment cut)"] if len(above) > 8 else [])
        out.append(line[:120] + (" ..." if len(line) > 120 or line.rstrip().endswith(("{", "[", "(", "=")) else ""))
    return "\n".join(out) if exports else ""


def code_shape(rel: str, text: str, sha: str = "") -> str:
    """What the model is shown of a given code file: whole when short, else its size, hash and outline (its first
    40 lines when no outline can be made, said so)."""
    lines = text.splitlines()
    if len(lines) <= SHOW_CODE_WHOLE:
        return text
    if rel.lower().endswith(".py"):
        from smithy_verify import outline               # the outline The Smithy already makes of Python files
        view = outline(rel, text)
        view = "" if view.endswith(f"\n(... {len(lines) - 30} more lines)") else view   # it couldn't parse it
    else:
        view = _js_outline(text)
    what = "its names and signatures only" if view else "no outline could be made, so its first 40 lines"
    view = view or "\n".join(lines[:40])
    return (f"(given code, locked: {len(lines)} lines{', sha256 ' + sha[:16] if sha else ''}; shown here by its "
            f"shape: {what}. The whole file is in the build's folder at `{rel}`; import it and call it, never copy "
            f"or rewrite its text.)\n{view}\n(... the rest of its {len(lines)} lines is in the file)")


_READ_WHOLE = re.compile(r"(?ims)^#{1,6}[ \t]*read whole[ \t]*$(?P<body>.*?)(?=^#|\Z)")


def read_whole(request: str, files) -> set[str]:
    """The given files the request lists under a `## Read whole` heading (by path or by file name)."""
    body = " ".join(m.group("body") for m in _READ_WHOLE.finditer(request or ""))
    edge = r"(?<![\w./-])%s(?![\w./-])"
    return {r for r in files if re.search(edge % re.escape(r), body)
            or re.search(edge % re.escape(PurePosixPath(r).name), body)}


def shown(p: dict, texts: dict[str, str]) -> dict[str, str]:
    """{path: what the model is shown} for each given file that goes by its shape (B: long data; F: long code)."""
    hashes, whole = given(p), read_whole(str(p.get("request", "")), texts)
    out = {}
    for rel, t in texts.items():
        if is_data(rel) and len(t.splitlines()) > SHOW_WHOLE:
            out[rel] = shape(rel, t, hashes.get(rel, ""))
        elif is_code(rel) and rel not in whole and len(t.splitlines()) > SHOW_CODE_WHOLE:
            out[rel] = code_shape(rel, t, hashes.get(rel, ""))
    return out


def shown_size(p: dict) -> int:
    """About how many characters a call that reads every file spends on a build's given files, each as the model is
    shown it (the token limit counts them; task 124 ran out without). 0 when there are none."""
    src = Path(p.get("given_dir") or "")
    texts = {r: (src / r).read_text(encoding="utf-8", errors="replace") for r in given(p) if (src / r).is_file()}
    views = shown(p, texts)
    return sum(len(f"--- {r} ---\n{views.get(r, t)}\n\n") for r, t in texts.items())


_SECTION = re.compile(r"(?ms)^--- (?P<path>[^\n]+?) ---(?P<rest>[^\n]*)\n(?P<body>.*?)(?=^--- [^\n]+? ---|\Z)")


def shaped_messages(messages: list[dict], p: dict, texts: dict[str, str],
                    views: dict[str, str] | None = None) -> list[dict]:
    """The messages with each given file that goes by its shape (`shown`) replaced by that shape, in a
    `--- path ---` section or pasted anywhere. Everything else stays as it is. `views`: `shown`'s answer, made once."""
    views = shown(p, texts) if views is None else views
    if not views:
        return messages

    def swap(s: re.Match) -> str:
        rel = s.group("path").strip()
        if rel not in views:
            return s.group(0)
        tail = "\n\n" if s.group("body").endswith("\n\n") else "\n"
        return f"--- {rel} ---{s.group('rest')}\n{views[rel]}{tail}"

    out = []
    for m in messages:
        content = m.get("content")
        if isinstance(content, str) and content:
            content = _SECTION.sub(swap, content)
            for rel, view in views.items():             # pasted whole outside a section
                body = texts[rel].strip("\n")
                if len(body) > 400 and body in content:
                    content = content.replace(body, view)
            m = {**m, "content": content}
        out.append(m)
    return out


def split_problems(problems: list[str], p: dict) -> tuple[list[str], list[str]]:
    """(the build's own problems, those in a given file). A problem names its file first ("rel line N: ...",
    "rel: ..." or "rel invalid ..."); one in a given file is the customer's (fix G1, task 107)."""
    have = set(given(p))
    if not have:
        return list(problems), []
    mine, theirs = [], []
    for x in problems:
        head = str(x).split(" line ", 1)[0].split(": ", 1)[0].strip().strip("`")
        rel = next((g for g in have if head == g or head.startswith(g + " ")), None)
        (theirs if rel else mine).append(x)
    return mine, theirs


def result_lines(p: dict, put_back_files: list[str]) -> list[str]:
    """For the result: each given file and its hash, and what was put back."""
    if not given(p):
        return []
    out = ["**Given files (locked; from the request folder `" + str(p.get("given_from", "")) + "`):** "
           + "; ".join(f"`{r}` {h[:16]}" for r, h in given(p).items())]
    if put_back_files:
        out.append("**Given files put back by code** (they had been changed): "
                   + ", ".join(f"`{r}`" for r in sorted(set(put_back_files))))
    else:
        out.append("**Given files:** none was changed; each is byte for byte the request folder's.")
    return out
