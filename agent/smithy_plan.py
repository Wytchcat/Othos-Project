"""The Smithy's plan stage: reading a build request, the plan the model writes for it, and the proposal.

- The plan call and its answer: the messages that ask for a plan, and reading the files list out of the reply
  (`_plan_messages`, `parse_plan`); a plan that contradicts what the request locks or asks, or changes nothing
  (`plan_contradictions`, `plan_changes_nothing`), with the request reading they need (`request_lock`,
  `retest_sentences`).
- The proposal (a build that asks first): the request's facts, the questions, layout conflicts, limits and the cost
  line, written as the plan the user says yes or no to (`run_proposal`, `proposal_text`, `load_proposal`).
The user's reply to a proposal and the queueing that follows stay in smithy_jobs (`reply_to_proposal`), beside the
task registry they queue into.
"""
from __future__ import annotations

import logging
import json
import re
import time
import worker_cloud
import worker_files
from pathlib import Path
from pathlib import PurePosixPath

import smithy_given
from smithy_notes import _README_ITEM, files_change_lists, numbered_items
from smithy_prompts import JOOMLA, SYSTEM
from smithy_testguard import _SENT
from worker_engine import split_result
from worker_queue import SMITHY
from worker_shared import redact

log = logging.getLogger("worker")
steps = logging.getLogger("worker.step")     # plain step lines (Progress window, Othos's Task Mode)


_PART = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9 ._()+-]{0,79}$")


_NO_BUILD_EXT = {".exe", ".dll", ".so", ".dylib", ".bin", ".msi", ".com", ".scr", ".sys", ".lnk", ".zip", ".7z",
                 ".rar", ".tar", ".gz", ".jar", ".class", ".pyc", ".png", ".jpg", ".jpeg", ".gif", ".ico", ".webp",
                 ".pdf", ".db", ".sqlite",
                 # pictures, sound, video and fonts (a model can only write text)
                 ".bmp", ".tif", ".tiff", ".icns", ".cur", ".ani", ".psd", ".xcf", ".avif", ".heic",
                 ".wav", ".mp3", ".ogg", ".flac", ".m4a", ".mp4", ".mov", ".avi", ".mkv", ".webm",
                 ".ttf", ".otf", ".woff", ".woff2", ".eot"}


_KEEP_DOTFILES = {".htaccess", ".gitignore", ".editorconfig"}


_RESERVED = re.compile(r"^(?:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\..*)?$", re.I)   # device names


def safe_rel(path: str) -> str:
    """A planned file path, made safe: relative, inside the build, text only. Raises ValueError."""
    p = str(path or "").strip().strip("`'\"").replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    if not p or p.startswith("/") or re.match(r"^[A-Za-z]:", p) or "//" in p or len(p) > 180:
        raise ValueError(f"not a relative path: {path!r}")
    parts = PurePosixPath(p).parts
    if len(parts) > 8:
        raise ValueError(f"too deep: {path!r}")
    for i, part in enumerate(parts):
        last = i == len(parts) - 1
        if part in (".", ".."):
            raise ValueError(f"'..' isn't allowed: {path!r}")
        if last and part.lower() in _KEEP_DOTFILES:
            continue
        if not _PART.match(part) or part.endswith((".", " ")):
            raise ValueError(f"not an allowed name: {part!r}")
        if _RESERVED.match(part):
            raise ValueError(f"Windows doesn't allow that name: {part!r}")
    name = parts[-1]
    if worker_files.BLOCKED_NAMES.match(name) or name.lower().startswith(".env"):
        raise ValueError(f"private file names aren't allowed: {name!r}")
    if PurePosixPath(name).suffix.lower() in _NO_BUILD_EXT:
        raise ValueError(f"only text files can be built: {name!r}")
    return "/".join(parts)


def slug(text: str, fallback: str = "build") -> str:
    s = re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")
    return s[:40].strip("-") or fallback


_JSON_BLOCK = re.compile(r"```(?:json)?\s*\n([\s\S]*?)```", re.I)


def _plan_messages(p: dict, max_files: int, parent: dict | None) -> list[dict]:
    flavour = ("\n\n" + JOOMLA) if p.get("joomla") else ""
    ask = (f"Plan this project before writing any code.\n\nWhat to build: {redact(p['request'])}\n\n"
           "Reply in exactly two parts:\nSPOKEN SUMMARY:\nTwo or three plain sentences for reading aloud: "
           "what you'll build and how it fits together. No code or symbols.\nFULL RESULT:\nA short description "
           "of the design, then ONE ```json block like this:\n"
           '{"name": "short-folder-name", "files": [{"path": "src/main.py", "purpose": "what this file does"}]}\n'
           f"At most {max_files} files. Paths are relative, with forward slashes, laid out like the real "
           "project. Text files only. Don't list a README.md: it's written last, automatically.")
    msgs = [{"role": "system", "content": SYSTEM + flavour}]
    if parent:
        files = "\n".join(f"- {f['path']}: {f.get('purpose', '')}" for f in parent["plan"]["files"])
        msgs.append({"role": "user", "content":
                     f"This is a new version of an earlier build, \"{parent['plan'].get('name')}\". Its files:\n{files}\n\n"
                     f"Its README:\n{parent['readme'][:6000]}\n\nThe change wanted: {redact(p['change'])}\n\n"
                     "Plan the new version. For each file also add \"change\": \"same\" (copy it unchanged), "
                     "\"changed\" or \"new\". Keep the same name. Keep the same files: don't add a new file or "
                     "move code into one unless the change asks for that (a new file once copied classes that "
                     "stayed in the old one, so it didn't compile, and the build script never used it)."})
    msgs.append({"role": "user", "content": ask})
    return msgs


# "only" limits the files only when it's about files or changing them ("Only coding or Othos terms are topics" isn't;
# task 64)
_ONLY = re.compile(r"\b(?:only (?:change|fix|edit|touch|update|modify)|(?:change|fix|edit|touch|update|modify) only|"
                   r"only (?:in |to )?(?:the |these |this )?files?|[\w/\\-]+\.\w{1,5} only|"
                   # "nothing else about the list changes" is about the list, not the files (task 80)
                   r"no other files?|nothing else(?!\s+(?:about|in|of|on|inside|within|for|from)\s+(?!(?:(?:the|this|any)\s+)?"
                   r"(?:whole\s+)?(?:project|program|repo(?:sitory)?|folder|code(?:base)?|build|draft)\b))|"
                   r"change no other|leave (?:the )?(?:other|rest)|"
                   r"leave (?:all )?(?:the )?(?:existing |other )?files? alone|"
                   r"don'?t (?:change|touch) (?:any )?(?:other|anything else))\b", re.I)


_FILES_LINE = re.compile(r"(?im)^[ \t]*(?:[-*][ \t]*)?files?\b[^:\n]{0,20}:(.*)$")


# "Every other project file stays exactly as it is, a.py included", about files, not "everything else in the test stays"
_OTHERS_STAY = re.compile(r"(?i)\b(?:(?:every|all|any|the)\s+(?:the\s+)?other|the\s+remaining|the\s+rest\s+of\s+the)\s+"
                          r"(?:[\w'-]+\s+){0,2}files?\s+(?:(?:must|should|will|has\s+to|have\s+to)\s+)?"
                          r"(?:stays?|remains?|(?:is|are|be)\s+(?:kept|left))\s+(?:exactly\s+|just\s+)?"
                          r"(?:(?:the\s+way|as)\s+(?:it|they)\s+(?:is|are|was|were)|unchanged|untouched|the\s+same|alone)\b"
                          + _SENT)


_BUT = re.compile(r"(?i)\b(?:except|but|apart\s+from|other\s+than|besides|unless)\b")


# "Leave a.py and b.py as they are", "a.py stays unchanged": whole files, with only names in between (not "leave the heading
# in app.py as it is", which is about a part of one)
_FILE_NAMES = r"`?[\w./\\-]+\.\w{1,5}`?(?:(?:\s*,\s*(?:and\s+)?|\s+and\s+|\s+or\s+)(?:the\s+)?`?[\w./\\-]+\.\w{1,5}`?)*"


_AS_IT_IS = (r"(?:exactly\s+|just\s+)?(?:(?:the\s+way|as)\s+(?:it|they)\s+(?:is|are|was|were)|unchanged|untouched|"
             r"the\s+same|alone)\b")


_LEAVE_NAMED = re.compile(rf"(?i)(?<!not )(?<!n't )(?:\b(?:leave|keep)\s+(?:the\s+)?(?:files?\s+)?({_FILE_NAMES})\s+{_AS_IT_IS}|"
                          rf"(?<![\w./-])({_FILE_NAMES})\s+(?:must\s+|should\s+)?(?:both\s+|all\s+)?"
                          rf"(?:stays?|remains?|(?:is|are)\s+(?:kept|left))\s+{_AS_IT_IS})")


_LEAVE = re.compile(r"(?i)" + _SENT + r"\bleave (?:them|it|these|those)?[ \t]*(?:as (?:they|it) (?:are|is)|alone|"
                    r"unchanged)" + _SENT)


def _names(text: str, files: list[dict], stems: bool = False) -> set[str]:
    """The files the text names. stems: also by the name without its extension, for a name long enough not to be
    an ordinary word, and not as a module before a dot ("academy_privacy.safe" isn't asking for that file)."""
    out = set()
    for f in files:
        p = PurePosixPath(f["path"])
        if re.search(r"(?<![\w.])" + re.escape(p.name) + r"(?![\w])", text, re.I) or (
                stems and len(p.stem) >= 8 and "_" in p.stem
                and re.search(r"(?<![\w.])" + re.escape(p.stem) + r"(?![\w.])", text, re.I)):
            out.add(f["path"])
    return out


_RETEST_WHO = (r"(?:the\s+)?(?:request'?s?\s+(?:own\s+)?tests?|test_request\.py|"
               r"tests?\s+(?:written\s+)?from\s+the\s+request)(?!\w)")


_RETEST_NAMES = r"(?:\s+test_\w+(?:(?:,\s*and|,|\s+and)\s*test_\w+)*)?"


# an order at the start of a sentence ("Correct test_request.py")
_RETEST_ORDER = re.compile(rf"(?:please\s+)?(?:change|rewrite|correct|update)\s+{_RETEST_WHO}", re.I)


# the tests first, then straight away that they change ("... must be corrected")
_RETEST_MUST = re.compile(rf"{_RETEST_WHO}{_RETEST_NAMES}\s+(?:are|is|must\s+be|should\s+be|need\s+to\s+be|get)\s+"
                          r"(?:changed|rewritten|corrected|updated)\b", re.I)


# "check only" / "set up" ask for a change only as a numbered or lettered point; in running text they describe
_RETEST_POINT = re.compile(rf"{_RETEST_WHO}{_RETEST_NAMES}\s+(?:(?:must|should)\s+)?(?:check\s+only|set\s+up)\b", re.I)


_RETEST_NOT = re.compile(r"\bare\s+(?:right|correct|fine)\b|\bunchanged\b|\bas\s+they\s+are\b|\bunless\b|"
                         r"\bleave\b|\bstays?\b|"
                         r"\bonly\s+(?:if|when|after)\b", re.I)


_POINT_LABEL = re.compile(r"^(?:[-*]\s*)?(?:\([a-z]\)|\d{1,2}[.)])\s*")


# a numbered part of the request: its heading line, "## 3. What is wrong (test_request.py)" or "3. ..."
_PART_HEAD = re.compile(r"^(?:#{1,6}\s*)?\d{1,2}[.)]\s+\S.*$|^#{1,6}\s+\S.*$", re.M)


# ... that says, in brackets at its end, that it changes test_request.py and nothing else
_PART_OF_TESTS = re.compile(r"\(\s*`?test_request\.py`?\s*\)\s*$")


_PART_NOT = re.compile(r"\b(?:not|never|no|don'?t|nothing)\b", re.I)


# a sentence of such a part that doesn't describe a test to change: one that passes, stays, is kept, is right, or is new
_PART_SENTENCE_NOT = re.compile(r"\bpass(?:es|ed)?\b|\bis\s+(?:right|correct|fine)\b|\bkeep\b|\bas\s+it\s+is\b|"
                                r"^(?:add|write|create|make)\b|\bnew\s+tests?\s+(?:named|called)\b", re.I)


# ... and the part says somewhere in its own sentences that something is wrong or is to be different
_PART_VERDICT = re.compile(r"\b(?:wrong|contradicts?|becomes?|instead|in\s+place\s+of|must|should|would|but|mistak(?:e|en|es)|"
                           r"bug)\b", re.I)


def _test_parts(request: str) -> list[tuple[str, set[str]]]:
    """(the part's whole text, the tests it says change) for each numbered part of the request whose heading says it
    changes test_request.py alone ("## 4. One new test contradicts the rule (test_request.py)"; task 84). The tests
    are those its own sentences describe, not
    its lettered checks, nor a sentence that says a test passes, stays, is kept or right, or is to be added. A heading
    with another file in its brackets, or with a no in it, isn't one."""
    text = (request or "").replace("\r\n", "\n")
    heads = list(_PART_HEAD.finditer(text))
    out = []
    for i, h in enumerate(heads):
        head = h.group(0)
        if not _PART_OF_TESTS.search(head) or _PART_NOT.search(_QUOTED_TEXT.sub(" ", head)) \
                or _RETEST_NOT.search(_QUOTED_TEXT.sub(" ", head)):
            continue
        body = text[h.end():heads[i + 1].start() if i + 1 < len(heads) else len(text)]
        names: set[str] = set()
        verdict = bool(_PART_VERDICT.search(_QUOTED_TEXT.sub(" ", head)))
        for part in re.split(r"\n\s*\n|(?<=[.;])\s+(?=[A-Z(])|\n(?=\s*(?:[-*]|\(?[a-z0-9]\)|\d+\.)\s)", body):
            sentence = " ".join(part.split())
            if not sentence or _POINT_LABEL.match(sentence):
                continue
            bare = _QUOTED_TEXT.sub(" ", sentence).replace("’", "'")
            verdict = verdict or bool(_PART_VERDICT.search(bare))
            if _RETEST_NOT.search(bare) or _PART_SENTENCE_NOT.search(bare):
                continue
            names |= set(re.findall(r"\b(test_\w+)\b", bare)) - {"test_request"}
        if names and verdict:
            out.append((" ".join((head + "\n" + body).split()), names))
    return out


def retest_sentences(request: str) -> list[str]:
    """The request's words that ask for its own tests to change, as written: told to the judge and to the step that
    corrects those tests. Sentences that order it (_retest_orders), and the whole of a numbered part that changes
    test_request.py alone (_test_parts)."""
    orders = _retest_orders(request)
    return orders + [t for t, _ in _test_parts(request) if t not in orders]


def _retest_orders(request: str) -> list[str]:
    """The request's sentences that ask for its own tests to change, as written: told to the judge and to the step
    that corrects those tests. Read strictly ("Do not change the request's own tests" must not unlock them): the
    sentence must BEGIN with the order or with those tests, and say the change straight after."""
    out, label = [], ""
    for part in re.split(r"\n\s*\n|(?<=[.;])\s+(?=[A-Z(])|\n(?=\s*(?:[-*]|\(?[a-z0-9]\)|\d+\.)\s)", request or ""):
        sentence = " ".join(part.split())
        if re.fullmatch(r"\d{1,2}\.", sentence):        # "1." split from its sentence: theirs together
            label = sentence + " "
            continue
        sentence, label = label + sentence, ""
        point = _POINT_LABEL.match(sentence)
        body = (sentence[point.end():] if point else sentence).replace("\u2019", "'")
        if _RETEST_NOT.search(_QUOTED_TEXT.sub(" ", body)):
            continue
        if _RETEST_ORDER.match(body) or _RETEST_MUST.match(body) or (point and _RETEST_POINT.match(body)):
            out.append(sentence)
    return out


_ASKS_README = re.compile(r"(?i)\b(?:fix|change|edit|update|rewrite|correct|touch|modify|improve|shorten|add|write|put|make|"
                          r"remove|tidy)\b[^.\n]{0,40}\breadme(?:\.md)?\b(?!\s+(?:lesson|holding|rule|reader|that|which)\b)|"
                          r"\breadme(?:\.md)?\s+(?:only\b|should\b|must\b|needs?\b|has\s+to\b)")


def asks_readme(change: str) -> bool:
    """Does the request ask for its README to change? A README it talks about isn't one ("A README holding ... gives a
    lesson"; task 80)."""
    return bool(_ASKS_README.search(asked_part(change)) or any(_README_ITEM.match(t) for t in numbered_items(change).values()))


def left_by_name(change: str) -> list[str]:
    """The file names in "leave X as it is" / "X stays unchanged" orders."""
    return [m.group(1) or m.group(2) for m in _LEAVE_NAMED.finditer(change or "")]


def request_lock(change: str, files: list[dict], before: set[str]) -> tuple[set[str], set[str]]:
    """(files the request lists as the ones that change, files of the earlier version it says stay as they are), from its
    own words only. A quoted order isn't one; a file named as an example, outside the list, isn't to change."""
    bare = re.sub(r'"[^"\n]*"', " ", change or "")
    tails = [x.split("\n", 1)[0] if _names(x.split("\n", 1)[0], files) else x for x in files_change_lists(bare)]
    listed = _names(asked_part(" \n".join(t.replace("*", " ") for t in tails)), files)
    lines = _FILES_LINE.findall(change)
    named = listed or (_names("\n".join(lines), files) if lines else _names(change, files))
    stays = [m.group(0) for m in _OTHERS_STAY.finditer(bare)]
    left = _names(" ".join(_LEAVE.findall(change) + left_by_name(bare)), files) - (named if lines or listed else set())
    left |= _names(" ".join(_BUT.split(s)[0] for s in stays), files) - listed
    named = named - left
    limits = _STDLIB_ONLY.sub(" ", change)
    only = bool(_ONLY.search(limits) or stays) and (named or asks_readme(change))
    return listed, {f["path"] for f in files if f["path"] in before
                    and (f["path"] in left or only and f["path"] not in named)}


_LOOK_ONLY = re.compile(r"(?i)\b(?:look|read|review|report)\s+only\b|\bonly\s+(?:look|read|review|report)\b|"
                        r"\bchange\s+nothing\b(?!\s+else)|\bchanges?\s+no\s+files?\b|"
                        r"\b(?:don'?t|do\s+not)\s+change\s+(?:anything|any\s+files?)\b(?!\s+(?:else|other))|"
                        r"\bwithout\s+changing\s+(?:anything|any\s+files?)\b(?!\s+else)")


_SAYS_UPDATED = re.compile(r"(?i)\b(?:updated|changed|modified|edited|extended|corrected|adjusted|rewritten)\s+"
                           r"(?:to|so\s+that|with\s+(?:a\s+|the\s+)?new)\b|\bnow\s+(?:also\s+)?(?:adds?|includes?|supports?|handles?|accepts?)\b")


_NOT_UPDATED = re.compile(r"(?i)(?:\b(?:not|never|without|can|may|could|if|when|what|which|how)\b|n't)[^.;,]{0,20}$")


def says_updated(purpose: str) -> bool:
    """Does a plan's own words for a file say this task changes it? ("updated to add parse", not "can be updated to")"""
    return any(not _NOT_UPDATED.search(purpose[:m.start()]) for m in _SAYS_UPDATED.finditer(purpose or ""))


def plan_contradictions(plan: dict, parent: dict, change: str) -> list[dict]:
    """The plan's files marked "same" whose purpose, new in this plan, says they're updated. A file the request itself
    keeps as it is stays as it is, whatever the plan's words (task 80)."""
    was = {f["path"]: f.get("purpose", "") for f in parent["plan"]["files"]}
    locked = request_lock(change, plan["files"], set(was))[1]
    return [f for f in plan["files"] if f.get("change") == "same" and f["path"] not in locked
            and f.get("purpose", "") != was.get(f["path"], "") and says_updated(f.get("purpose", ""))]


def plan_changes_nothing(plan: dict, change: str) -> bool:
    """A plan in which no file changes, for a request that asks for changes. Not for a request to look and change nothing,
    one about the README only (written each time, outside the plan), or one that has the request's own tests corrected
    (their own step)."""
    if any(f.get("change") != "same" for f in plan["files"]) or not (change or "").strip() or _LOOK_ONLY.search(change):
        return False
    items = numbered_items(change)
    about_readme = bool(re.search(r"\breadme\b", change, re.I))
    if items and all(_README_ITEM.match(t) for t in items.values()) or not items and about_readme \
            and not _names(change, plan["files"]):
        return False
    return not retest_sentences(change)


_LEFT_AS_IS = re.compile(r"(?i)\b(?:unchanged|untouched|as it is|as they are|as it was)\b|"
                         r"\b(?:not|never|n't)\s+(?:be\s+)?(?:chang\w*|touch\w*|alter\w*|edit\w*|modif\w*)\s*$")


# "never"/"not"/"doesn't" before what goes wrong ("Two tests never run (test_academy.py)") says what's broken, not
# what to leave (task 73)
_SYMPTOM = r"(?!\s+(?:\w+\s+)?(?:run|runs|ran|see|sees|seen|saw|work|works|worked|fire|fires|pass|passes|passed)\b)"


_LEAVES = re.compile(r"(?i)\b(?:without|(?:never|not|doesn'?t)\b" + _SYMPTOM + r"|don'?t|won'?t|mustn'?t|shouldn'?t|"
                     r"nor|leave|avoid|except|no\s+changes?)\b")


def asked_part(text: str) -> str:
    """The text less what it says to leave: a clause is cut at "not", "without", "never", "leave"..., and dropped
    whole when its subject stays as it is ("without changing X" never picks X to change)."""
    out = []
    for clause in re.split(r"[;:,!?\n]|\.(?!\w)|(?<=alone)\s+and\b|(?<=unchanged)\s+and\b|(?<=untouched)\s+and\b", text):
        clause = clause.replace("\u2019", "'").strip()
        if not clause or _LEFT_AS_IS.search(clause):
            continue
        m = _LEAVES.search(clause)
        out.append(clause[:m.start()] if m else clause)
    return ". ".join(out)


_QUOTED_TEXT = re.compile(r'"[^"\n]*"|`[^`\n]*`')


def parse_plan(text: str, max_files: int) -> tuple[str, str, dict]:
    """(spoken summary, description, plan) from the planning answer. Raises ValueError."""
    summary, full = split_result(text)
    m = None
    for m in _JSON_BLOCK.finditer(full):
        pass                                   # the last json block is the plan
    raw = m.group(1) if m else full[full.find("{"):full.rfind("}") + 1]
    try:
        plan = json.loads(raw)
    except Exception:
        raise ValueError("the plan didn't come back in a form I could read")
    if not isinstance(plan, dict) or not isinstance(plan.get("files"), list):
        raise ValueError("the plan didn't list any files")
    files, seen, refused = [], set(), []
    for f in plan["files"][:max_files]:
        if not isinstance(f, dict):
            continue
        try:
            rel = safe_rel(f.get("path", ""))
        except ValueError as e:              # left out, and said so in the result
            refused.append(str(e))
            continue
        if rel.lower() == "readme.md" or rel.lower() in seen:
            continue
        seen.add(rel.lower())
        files.append({"path": rel, "purpose": str(f.get("purpose", ""))[:300],
                      "change": str(f.get("change", "new")).lower()})
    if not files:
        raise ValueError("the plan has no files I'm allowed to write" + (f" ({refused[0]})" if refused else ""))
    desc = (_JSON_BLOCK.sub("", full) if m else full.replace(raw, "")).strip()
    if refused:
        desc += "\n\n**Left out (not allowed):** " + "; ".join(refused)
    return summary, desc, {"name": slug(plan.get("name") or ""), "files": files}


_STDLIB_ONLY = re.compile(r"(?i)\bstandard[ -]library\b[^.\n]{0,20}\bonly\b|\bonly\b[^.\n]{0,30}\bstandard[ -]library\b"
                          r"|\bno (?:third[- ]party|external) (?:packages|libraries|modules)\b")


_WANTS_TESTS = re.compile(r"(?i)\b(?:tests?|test_\w+\.py|\w+_test\.py)\b[^.\n]{0,40}\bpass(?:es|ing)?\b")


BIG_FILES, BIG_RULES = 8, 6         # a plan with this many files, or a request with this many numbered rules, is big


# The Smithy reads a request, asks where it isn't clear, and offers a plan for a yes or no. A new build is a
# proposal first (build_ask_first, on): its questions, what doesn't fit together, what it will assume, and
# the plan, then it waits. The user's reply (smithy.py reply ID TEXT, or the app's Plan window): yes builds it
# with that plan, no drops it, anything else is answers or changes and gets a revised proposal.
def ask_first(cfg: dict, p: dict) -> bool:
    """Whether this build is proposed first (not a new version, not one the user already said yes to)."""
    return bool(cfg.get("build_ask_first", True)) and not p.get("no_ask") and not p.get("plan_task") \
        and not p.get("parent_id")


def proposal_path(job_id: int) -> Path:
    return SMITHY.results_dir / f"{int(job_id):05d}-proposal.json"


def load_proposal(job_id: int) -> dict | None:
    try:
        return json.loads(proposal_path(job_id).read_text(encoding="utf-8"))
    except Exception:
        return None


def _proposal_messages(p: dict, max_files: int, earlier: dict | None, facts: str) -> list[dict]:
    flavour = ("\n\n" + JOOMLA) if p.get("joomla") else ""
    ask = (f"Read this request carefully before anything is built.\n\nThe request: {redact(p['request'])}\n\n"
           + (f"What the files the request names really look like (read from this PC, values hidden; trust "
              f"these over any guess in the request):\n{facts}\n\n" if facts else "")
           + (f"Your earlier proposal for it:\n{earlier['text'][:8000]}\n\nThe answers and changes so far "
              "(the newest last; they override the request where they differ):\n- "
              + "\n- ".join(redact(a) for a in earlier["answers"]) + "\n\nRevise the proposal to fit them.\n\n"
              if earlier else "")
           + "Then reply in exactly two parts:\nSPOKEN SUMMARY:\nTwo or three plain sentences for reading aloud: "
           "what you'd build, and how many questions you have. No code or symbols.\nFULL RESULT:\nA short "
           "description of the design, then ONE ```json block like this:\n"
           '{"name": "short-folder-name", "files": [{"path": "src/main.py", "purpose": "what this file does"}], '
           '"questions": [{"q": "the question", "default": "what you will do if not told"}], '
           '"conflicts": ["..."], "assumptions": ["..."], "replies": ["..."]}\n'
           "- The person may be new to coding. Write everything they read in plain words: no function, module "
           "or file names in a question unless they can't be avoided, and say what a term means if you use one.\n"
           "- Match their tone: answer the way they wrote. Casual or worried gets a friendly, "
           "reassuring reply; short and technical gets a short, technical one. The tone changes, never the "
           "facts: keep every limit, conflict and cost in, however you say it.\n"
           "- questions: only what you truly can't decide yourself and that changes what gets built (at most 5; "
           "none is fine). One plain question each, with the answer you'll use if you're not told. If the "
           "person says they don't understand, or to decide for them, don't ask it again: decide, and put it "
           "under assumptions.\n"
           "- replies: if their answers ask you something (\"does that mean it won't work?\"), answer it here, "
           "plainly and honestly, one entry per thing they asked. Empty if they asked nothing. Nothing has been "
           "built or run yet, so never promise that tests will pass or that the code will work (task 48 did): "
           "say what you'll do, and what they'd need to do to find out.\n"
           "- conflicts: places where the request contradicts itself, or asks for something that can't work "
           "as written (a test that can't pass with the code it describes, a rule the code would break), "
           "including where it disagrees with the real files above.\n"
           "- assumptions: what else you'll decide yourself, said plainly (for example \"the files it reads "
           "have these fields\"), so a wrong guess can be corrected before building.\n"
           f"At most {max_files} files. Paths are relative, with forward slashes, laid out like the real "
           "project. Text files only. Don't list a README.md: it's written last, automatically.")
    return [{"role": "system", "content": SYSTEM + flavour}, {"role": "user", "content": ask}]


def _list_of(raw: dict, key: str, most: int = 8) -> list[str]:
    v = raw.get(key) if isinstance(raw, dict) else None
    return [str(x).strip()[:400] for x in v if str(x).strip()][:most] if isinstance(v, list) else []


def _q(x) -> dict:
    """A question as {"q", "default"} (older plans kept them as plain text)."""
    return x if isinstance(x, dict) else {"q": str(x), "default": ""}


def _questions_of(raw: dict) -> list[dict]:
    """[{"q", "default"}]: each question with the answer it will use if not told (a plain string: no default)."""
    out = []
    for x in (raw.get("questions") if isinstance(raw, dict) else None) or []:
        if isinstance(x, dict):
            q, d = str(x.get("q") or x.get("question") or "").strip(), str(x.get("default") or "").strip()
        else:
            q, d = str(x).strip(), ""
        if q:
            out.append({"q": q[:400], "default": d[:400]})
    return out[:5]


# -- what the files a request names really look like, so no field is guessed. Only allowlisted files
# (worker_files, redacted), and from The
# Smithy's own results folder only the layout of its JSON files (keys and types, never values).
_NAMED_FILE = re.compile(r"[\w*.\-/\\]*\*?[\w.\-]*\.(?:json|md|txt|py|ps1|cs|csv|ini|yml|yaml|toml|xml|html|php|css|js)\b",
                         re.I)


def _layout(value, depth: int = 0) -> str:
    """A JSON value's shape: {"notes": list of text, "left": list, ...}, never its contents."""
    if isinstance(value, dict):
        if depth >= 2:
            return "an object"
        return "{" + ", ".join(f'"{k}": {_layout(v, depth + 1)}' for k, v in list(value.items())[:25]) + "}"
    if isinstance(value, list):
        if not value:
            return "a list (empty here)"
        inner = _layout(value[0], depth + 1)
        return "a list of objects" if inner == "an object" else f"a list of {inner}"
    return {bool: "true/false", int: "a number", float: "a number", str: "text"}.get(type(value), "null")


KNOWN_KEYS: dict[str, set[str]] = {}          # the last request_facts: each JSON file name -> every key it has


def _all_keys(value, depth: int = 0) -> set[str]:
    keys: set[str] = set()
    if depth > 3:
        return keys
    if isinstance(value, dict):
        for k, v in value.items():
            keys.add(str(k))
            keys |= _all_keys(v, depth + 1)
    elif isinstance(value, list) and value:
        keys |= _all_keys(value[0], depth + 1)
    return keys


_FIELD = re.compile(r"[`'\"](\w{2,40})[`'\"]|\b(?:field|key)s?\s+(?:called\s+|named\s+)?[`'\"]?(\w{2,40})|"
                    r"(?<![-\w])(\w{2,40})\s+(?:field|key)\b")


_HAS_LIST = re.compile(r"\b(?:has|have|contains?|with)\s+((?:[a-z_]\w*(?:\s*,\s*|\s+and\s+|\s+or\s+)?){1,6})")


_NOT_FIELDS = {"a", "an", "the", "list", "lists", "string", "strings", "key", "keys", "field", "fields", "value",
               "values", "top", "level", "each", "entry", "entries", "file", "files", "path", "paths", "one", "two",
               "some", "any", "all", "no", "only", "its", "their", "text", "number", "object", "objects", "array",
               "dict", "true", "false", "null", "data", "info", "information", "items", "item", "at", "least", "most"}


def layout_conflicts(prop: dict) -> list[str]:
    """A default answer or assumption that names a field a real file doesn't have (task 45). Worked out in code, from
    request_facts."""
    out = []
    texts = [(f"Question {i}'s default", q["default"]) for i, q in enumerate(map(_q, prop.get("questions", [])), 1)
             if q.get("default")] + [("An assumption", a) for a in prop.get("assumptions", [])]
    for name, keys in KNOWN_KEYS.items():
        stem = name.lstrip("*-").lower()                     # "-check.json" -> "check.json"
        for who, text in texts:
            if stem not in text.lower() and stem.split(".")[0] not in text.lower():
                continue
            named = {g for m in _FIELD.finditer(text) for g in m.groups() if g}
            for m in _HAS_LIST.finditer(text):                 # "-check.json has notes and passed"
                named |= {w for w in re.split(r"\s*,\s*|\s+and\s+|\s+or\s+|\s+", m.group(1)) if re.fullmatch(r"[a-z_]\w+", w)}
            named -= _NOT_FIELDS
            named -= {stem, stem.split(".")[0], "json", "true", "false", "null", "new", "edit", "the", "a", "an", "each",
                  "one", "this", "that", "top", "level", "same", "its", "their", "string", "list", "text", "boolean"}
            wrong = sorted(k for k in named if k not in keys and not k.endswith("json"))
            if wrong:
                out.append(f"{who} uses {', '.join(f'`{k}`' for k in wrong)} in `{name}`, but the real file has: "
                           + ", ".join(f"`{k}`" for k in sorted(keys)[:12]) + ".")
    return out


def request_facts(request: str, limit_chars: int = 3500) -> str:
    """For each file name or pattern the request names that exists: where, and what it looks like."""
    KNOWN_KEYS.clear()
    import fnmatch
    names = []
    for m in _NAMED_FILE.finditer(request or ""):
        n = Path(m.group(0).replace("\\", "/")).name
        if n and n.lower() not in (x.lower() for x in names) and not n.lower().endswith("readme.md"):
            names.append(n)
    if not names:
        return ""
    own = [x for x in SMITHY.results_dir.glob("*") if x.is_file()] if SMITHY.results_dir.exists() else []
    allowed_files = None
    out = []
    for n in names[:6]:
        pat = n if "*" in n else n
        mine = sorted((x for x in own if fnmatch.fnmatch(x.name.lower(), pat.lower())
                       or (("*" not in n) and x.name.lower().endswith(n.lower()))),
                      key=lambda x: x.stat().st_mtime, reverse=True)
        if mine and mine[0].suffix.lower() == ".json":           # The Smithy's own: the layout only
            try:
                data = json.loads(mine[0].read_text(encoding="utf-8"))
                KNOWN_KEYS[n] = _all_keys(data)
                shape = _layout(data)
                out.append(f"- `{n}` (The Smithy's own task files, e.g. `{mine[0].name}`): {shape}")
            except Exception:
                pass
            continue
        if allowed_files is None:
            allowed_files = worker_files.candidates()
        hits = sorted((x for x in allowed_files if fnmatch.fnmatch(x.name.lower(), pat.lower())),
                      key=lambda x: x.stat().st_mtime, reverse=True)
        if not hits:
            continue
        ok, why = worker_files.allowed(hits[0])                   # allowlist, private names and folders
        if not ok and "too big" not in why:
            continue
        # a file too big for a review (BUGFIXES.md) still shows how it starts: its first 20 KB, keys hidden
        text = worker_files.redact(hits[0].read_text(encoding="utf-8", errors="replace")[:20_000])
        if hits[0].suffix.lower() == ".json":
            try:
                data = json.loads(text)
                KNOWN_KEYS[n] = _all_keys(data)
                out.append(f"- `{n}` (`{hits[0].name}`): {_layout(data)}")
            except Exception:
                pass
        else:
            heads = [l for l in text.splitlines() if l.startswith("#")][:6]
            first = "\n".join(text.splitlines()[:12])
            out.append(f"- `{n}` (`{hits[0].name}`): its headings look like: " + " | ".join(h[:90] for h in heads)
                       + "\n  It starts:\n  " + first[:900].replace("\n", "\n  "))
    return "\n".join(out)[:limit_chars]


# -- what The Smithy can't do here, said before the user says yes (suggestion 6)
_UNCHECKED_EXT = {".php", ".css", ".scss", ".js", ".jsx", ".ts", ".tsx", ".html", ".sql", ".sh", ".yml", ".yaml"}


def build_limits(plan: dict, request: str, cfg: dict) -> list[str]:
    out = []
    if _WANTS_TESTS.search(request or ""):
        out.append("The request asks for tests to pass. The Smithy never runs code, so the build will say "
                   "\"tests not run\" and finish NOT COMPLETE, however good the code is. That doesn't mean it's "
                   "broken: it means nobody has tried it yet. The tests are written for you, and running them "
                   "(one command, in the README) is how you find out whether it works.")
    unchecked = sorted({Path(f["path"]).suffix.lower() for f in plan.get("files", [])} & _UNCHECKED_EXT)
    if unchecked:
        out.append("These kinds of file can only be written, not checked here: " + ", ".join(unchecked) + ".")
    if len(plan.get("files", [])) >= int(cfg.get("max_build_files", 20)):
        out.append(f"The plan is at the most files a build may have ({cfg.get('max_build_files', 20)}), so some "
                   "may have been left out.")
    return out


# -- cost and time, before the user says yes (suggestion 2): its own token limit, and what earlier builds of
# about this size really used (each result's first line: "N cloud tokens, ... S s")
_SPENT = re.compile(r"([\d,]+) cloud tokens.*?(\d+) s,")


def _past_builds(n_files: int) -> list[tuple[int, int]]:
    out = []
    for r in SMITHY.by_status("review", "kept", "discarded", limit=200):
        if r["type"] not in ("build", "joomla", "followup") or not r["result_path"] or not r["artifact"]:
            continue
        try:
            plan = json.loads((SMITHY.results_dir / f"{r['id']:05d}-plan.json").read_text(encoding="utf-8"))
            first = Path(r["result_path"]).read_text(encoding="utf-8", errors="replace").split("\n", 1)[0]
        except Exception:
            continue
        m = _SPENT.search(first)
        if m and abs(len(plan["plan"]["files"]) - n_files) <= 3:
            out.append((int(m.group(1).replace(",", "")), int(m.group(2))))
    return out


def size_advice(plan: dict, request: str) -> str:
    """A plain warning when one request is more than a model of this size holds at once (task 67). '' when it's a
    normal size."""
    files = len([f for f in plan.get("files", []) if not str(f.get("path", "")).startswith("test_")])
    rules = len(numbered_items(request))
    if files < BIG_FILES and rules < BIG_RULES:
        return ""
    return (f"This is a big one ({files} files, {rules} numbered rule{"" if rules == 1 else "s"}). A small model does better with about three "
            "files at a time, and each fix on a big build tends to break another part. Build the core first, then "
            "add the rest as follow-ups of it.")


def cost_line(plan: dict, p: dict, cfg: dict, budget: int) -> str:
    n = len(plan.get("files", []))
    cc = cfg.get("cloud") or {}
    est, _ = estimate_build_tokens(plan, p.get("request", ""), cfg, budget, given_chars=smithy_given.shown_size(p))
    least = int(cc.get("max_tokens_per_task", 200_000))
    limit = min(max(est, least), max(least, int(cc.get("auto_task_tokens_max", 600_000)))) \
        if cc.get("auto_task_tokens") else least
    past = sorted(_past_builds(n))
    line = f"Its cloud-token limit would be {limit:,}."
    if past:
        toks, secs = sorted(t for t, _ in past), sorted(s for _, s in past)
        mid = toks[len(toks) // 2]
        line += (f" {len(past)} earlier build{'s' if len(past) != 1 else ''} of about this size used "
                 f"{toks[0]:,} to {toks[-1]:,} (about {mid:,} in the middle) and took "
                 f"{max(1, round(secs[0] / 60))} to {max(1, round(secs[-1] / 60))} minutes. "
                 "Slower when the faster providers are used up for the day.")
    else:
        line += " There's no earlier build of about this size to compare with yet"
    line = line.rstrip(".") + "."
    if (big := size_advice(plan, p.get("request", ""))):
        line += " " + big
    if (now := cloud_note(cfg)):
        line += " " + now
    return line


def _clock(ts: float) -> str:
    t = time.localtime(ts)
    when = time.strftime("%I:%M %p", t).lstrip("0")
    if time.strftime("%Y-%m-%d", t) == time.strftime("%Y-%m-%d"):
        return when
    return "midnight" if when == "12:00 AM" else "tomorrow " + when


def cloud_note(cfg: dict) -> str:
    """Which providers in the switch order are out of free tokens now, in a sentence ('' = none, or the
    cloud isn't used). Said before a build starts, so a big build isn't queued to wait."""
    cc = cfg.get("cloud") or {}
    if str(cc.get("default", "")).lower() != "auto":
        return ""
    st = worker_cloud.switch_out(cfg)
    if not st["out"]:
        return ""
    names = [n for n, _ in st["out"]]
    who = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    back = _clock(st["back_ts"])
    if st["all_out"]:
        return (f"Right now every provider in the switch order ({who}) is out of free tokens until about {back}, "
                "so the build would mostly wait, or run much more slowly on this PC.")
    return f"Right now {who} {'is' if len(names) == 1 else 'are'} out of free tokens until about {back}, so it may be slower."


def plan_changes(before: dict, after: dict) -> list[str]:
    """What a revised plan changed, in plain words (so the user can see their answers took effect)."""
    out = []
    files_b = {f["path"] for f in (before.get("plan") or {}).get("files", [])}
    files_a = {f["path"] for f in after["plan"].get("files", [])}
    if files_a - files_b:
        out.append("New files: " + ", ".join(f"`{f}`" for f in sorted(files_a - files_b)) + ".")
    if files_b - files_a:
        out.append("No longer planned: " + ", ".join(f"`{f}`" for f in sorted(files_b - files_a)) + ".")
    qb = {_q(q)["q"] for q in before.get("questions", [])}
    qa = {_q(q)["q"] for q in after.get("questions", [])}
    if qb - qa:
        out.append(f"{len(qb - qa)} question{'s' if len(qb - qa) != 1 else ''} answered or dropped.")
    if qa - qb:
        out.append(f"{len(qa - qb)} new question{'s' if len(qa - qb) != 1 else ''}.")
    ab, aa = set(before.get("assumptions", [])), set(after.get("assumptions", []))
    for a in sorted(aa - ab)[:5]:
        out.append(f"Now assuming: {a}")
    cb, ca = set(before.get("conflicts", [])), set(after.get("conflicts", []))
    if cb - ca:
        out.append(f"{len(cb - ca)} thing{'s' if len(cb - ca) != 1 else ''} that didn't fit together "
                   f"{'are' if len(cb - ca) != 1 else 'is'} settled.")
    return out or ["Nothing in the plan changed; your answers are kept for the build."]


def proposal_text(prop: dict) -> str:
    """The proposal as the user reads it (the result, voice, and the app's Plan window)."""
    out = []
    if prop.get("changes"):
        out.append("## What changed since the last plan\n\n" + "\n".join(f"- {c}" for c in prop["changes"]))
    if prop.get("replies"):
        out.append("## Your questions answered\n\n" + "\n".join(f"- {r}" for r in prop["replies"]))
    if prop.get("limits"):
        out.append("## What The Smithy can't do here\n\n" + "\n".join(f"- {c}" for c in prop["limits"]))
    if prop["conflicts"]:
        out.append("## Things in the request that don't fit together\n\n" + "\n".join(f"- {c}" for c in prop["conflicts"]))
    if prop["questions"]:
        out.append("## Questions\n\n" + "\n".join(
            f"{i}. {q['q']}" + (f"\n   If you don't say: {q['default']}" if q.get("default") else "")
            for i, q in enumerate(map(_q, prop["questions"]), 1)))
    if prop["assumptions"]:
        out.append("## What I'll assume unless you say otherwise\n\n" + "\n".join(f"- {a}" for a in prop["assumptions"]))
    out.append(f"## The plan: {prop['plan'].get('name') or 'the build'}\n\n{prop['desc']}\n\n"
               + "\n".join(f"- `{f['path']}`: {f['purpose']}" for f in prop["plan"]["files"]) + "\n- `README.md`")
    if prop.get("cost"):
        out.append("## Cost and time\n\n" + prop["cost"])
    if prop.get("facts"):
        out.append("## What I read in the files the request names\n\n" + prop["facts"])
    if prop["answers"]:
        out.append("## Your answers and changes so far\n\n" + "\n".join(f"- {a}" for a in prop["answers"]))
    out.append("## Your reply\n\n**Yes** builds it with this plan. **No** drops it. Anything else is taken as "
               "answers or changes, and you get a revised plan.")
    return "\n\n".join(out)


def _build_budget(ctx) -> int:
    """Characters of earlier files a call shows (the same as run_build)."""
    budget = int(ctx.cfg.get("context_tokens", 8192)) * 3 // 2
    name = str(getattr(getattr(ctx, "backend", None), "name", ""))
    if "cloud" in name or name.startswith("switching"):
        budget = max(budget, int(ctx.cfg.get("cloud_build_chars", 64000)))
    return budget


def run_proposal(ctx, p: dict):
    """Read the request, ask what's unclear, propose a plan; nothing is built. Waits for the user's reply."""
    job_id = ctx.row["id"]
    max_files = int(ctx.cfg.get("max_build_files", 20))
    earlier = None
    if p.get("proposal_of"):                            # a revision: the proposal before, and every answer
        before = load_proposal(p["proposal_of"]) or {}
        earlier = {"text": before.get("text", ""), "answers": list(before.get("answers", [])) + [p.get("answer", "")]}
    request = p.get("request_given", p["request"])
    steps.info("Reading the request%s.", " again, with your answers" if earlier else "")
    facts = request_facts(request)
    if facts:
        steps.info("Read what the files the request names look like.")
    msgs = _proposal_messages(p, max_files, earlier, facts)
    answer = ctx.chat(msgs, 3000)
    try:
        summary, desc, plan = parse_plan(answer, max_files)
    except ValueError as problem:                       # one more try, saying what was wrong (as builds do)
        steps.info("The plan couldn't be read; asking again.")
        again = ctx.chat(msgs + [{"role": "assistant", "content": answer},
                                 {"role": "user", "content": f"I can't use that: {problem}. Reply with only the "
                                  "corrected ```json block (name, files, questions, conflicts, assumptions)."}], 3000)
        answer = answer + "\n\n" + again
        summary, desc, plan = parse_plan(answer, max_files)
    raw = {}
    for m in _JSON_BLOCK.finditer(answer):              # the last readable json block holds the lists
        try:
            raw = json.loads(m.group(1))
        except Exception:
            pass
    prop = {"request": request, "joomla": bool(p.get("joomla")), "path": p.get("path", ""),
            "questions": _questions_of(raw), "conflicts": _list_of(raw, "conflicts"),
            "assumptions": _list_of(raw, "assumptions"), "plan": plan, "desc": desc,
            "limits": build_limits(plan, request, ctx.cfg), "facts": facts, "replies": _list_of(raw, "replies", 5),
            "answers": earlier["answers"] if earlier else [], "revises": p.get("proposal_of"),
            "asked": time.time()}
    smithy_given.carry(p, prop)                        # the request folder's locked files go with the plan
    prop["conflicts"] += layout_conflicts(prop)        # a default that contradicts the real files (in code)
    if p.get("proposal_of"):                            # what the user's answers changed (suggestion 8)
        prop["changes"] = plan_changes(load_proposal(p["proposal_of"]) or {}, prop)
    try:
        prop["cost"] = cost_line(plan, {**p, "request": request}, ctx.cfg, _build_budget(ctx))
    except Exception as e:                              # never stops the plan
        log.info("task %d: no cost line (%s)", job_id, e)
        prop["cost"] = ""
    prop["text"] = proposal_text(prop)
    proposal_path(job_id).write_text(json.dumps(prop, indent=2), encoding="utf-8")
    (SMITHY.results_dir / f"{job_id:05d}-plan.json").write_text(
        json.dumps({"summary": summary, "desc": desc, "plan": plan}, indent=2), encoding="utf-8")
    nq, nc = len(prop["questions"]), len(prop["conflicts"]) + len(prop["limits"])

    def things(k: int) -> str:
        return f"{k} thing{'s' if k != 1 else ''} to know first"
    steps.info("Plan ready for your OK: %d file%s, %d question%s%s.", len(plan["files"]),
               "" if len(plan["files"]) == 1 else "s", nq, "" if nq == 1 else "s", f", {things(nc)}" if nc else "")
    bits = [f"{nq} question{'s' if nq != 1 else ''}" if nq else "", things(nc) if nc else ""]
    spoken = (f"I've read the request{' again' if earlier else ''} and planned "
              f"{len(plan['files']) + 1} files" + (" with " + " and ".join(b for b in bits if b) if any(bits) else "")
              + ". It's waiting for your answer before anything is built.")
    full = (f"**Plan for your OK (Smithy task {job_id}): nothing has been built yet.**\n\n" + prop["text"]
            + f"\n\nReply with `smithy.py reply {job_id} yes`, `no`, or your answers, or use the Plan window "
              "in The Smithy app.")
    return spoken, full, None


def estimate_build_tokens(plan: dict, request: str, cfg: dict, budget_chars: int,
                          parent_chars: int = 0, items: int = 0, given_chars: int = 0) -> tuple[int, str]:
    """About how many cloud tokens a build needs, from its plan (tokens in + out, every call), and how
    that was worked out. Rough by design: the files' sizes aren't known before they're written, so each
    is taken as about 4,500 characters (tasks 37 to 39: 4,700 to 5,000), or the earlier version's size.
    Each call reads the request, the plan and the files so far, up to budget_chars, and every given file as it's
    shown (given_chars: copied in, never written, and not cut by budget_chars)."""
    n = max(1, len(plan.get("files", [])))
    proj = parent_chars or n * 4500
    held = given_chars // 4
    req = len(request) // 4 + 1500 + held                     # the request, the plan, the instructions, given files
    ctx_all = min(proj, budget_chars) // 4 + req               # a call that reads all of the files
    rounds = max(1, int(cfg.get("build_check_rounds", 3)))
    fixes = min(n, 4)                                          # edit calls a round (a few files need fixing)
    write = sum(min(proj * i // n, budget_chars) // 4 + req + 3000 for i in range(n))   # each file in turn
    if held:    # a long reply is cut off and asked to carry on, up to 4 times, the given files sent each time
        write *= 5
    checks = (rounds + 1) * (ctx_all + 4000)                   # the checklist, before and after each round
    edits = rounds * fixes * 1.5 * (ctx_all + 2000)            # fix edits, half asked again
    stage_size = max(1, int(cfg.get("build_stage_items", 3)))
    stages = -(-items // stage_size) if parent_chars and items > stage_size else 0
    staged = stages * (2 * (ctx_all + 2000) + int(cfg.get("build_stage_rounds", 2)) * (ctx_all + 4000 + 2 * (ctx_all + 2000)))
    total = int((3000 + write + checks + edits + staged + 4000 + held) * 1.2)   # + the plan, the README, 20% spare
    why = (f"the plan: {n} file{'s' if n != 1 else ''}, {rounds} check round{'s' if rounds != 1 else ''}"
           + (f", {stages} stages" if stages else "") + ", about "
           + f"{ctx_all:,} tokens a call that reads every file"
           + (f" ({held:,} of them the given files)" if held else ""))
    return total, why
