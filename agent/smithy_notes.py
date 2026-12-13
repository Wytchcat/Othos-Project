"""The Smithy's notes: reading the request and the README in their own words, for the report.

- The request's numbered changes, their lettered parts and checks (`numbered_items`, `request_items`, `sub_points`).
- Which changes are for the README, and whether a follow-up changes only the README (`readme_items`,
  `readme_changes_only`).
- The README as written against those changes: code looks up what it can (quotes, a block given exactly as written,
  the test output the Sandbox printed), the model the rest, each DONE with a quote that must really be in README.md
  (`readme_check`, `readme_code_checks`); lines that say a DONE change isn't done (`untrue_not_done`).
- What code writes into README.md itself, no model: a block given exactly as written, the real test run
  (`readme_by_code`).
Under the one gate (base work step 1) none of this decides whether a build is complete: the tests, the given files and
the build check do (smithy_jobs, `_verify_build`). What is read here becomes notes in the report.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import smithy_diagnose
from smithy_prompts import SYSTEM
from smithy_testguard import REQUEST_TESTS, _norm
from worker_shared import redact


# "**Files that change, all four of them:** a.json (item 1), test_a.py (...)" or with a list under it (task 80)
_FILES_CHANGE = re.compile(r"(?im)^[ \t]*(?:[-*][ \t]+)?\**(?:the[ \t]+|these[ \t]+|only[ \t]+(?:the[ \t]+|these[ \t]+)?)?"
                           r"files?[ \t]+(?:(?:that|which)[ \t]+(?:(?:will|may|should|must|need[ \t]+to)[ \t]+)?|to[ \t]+)"
                           r"(?:be[ \t]+(?:changed|edited|updated|modified)|change|edit|update|modify)\b[^:\n]{0,60}:\**"
                           r"([^\n]*(?:\n[ \t]*[-*][ \t]+[^\n]*)*)")


# the same as a Markdown heading, with or without a colon, its list on the lines under it: "## Files that change" then
# "- `README.md`" (task 109). Only a heading that is nothing but those words (and a bracket), not "## Files that change
# nothing" or "## Files that changed in 1.2"; never inside a "> " quote
_FILES_CHANGE_HEAD = re.compile(
    r"(?im)^[ \t]*#{1,6}[ \t]+\**(?:the[ \t]+|these[ \t]+|only[ \t]+(?:the[ \t]+|these[ \t]+)?)?"
    r"files?[ \t]+(?:(?:that|which)[ \t]+(?:(?:will|may|should|must|need[ \t]+to)[ \t]+)?|to[ \t]+)"
    r"(?:be[ \t]+(?:changed|edited|updated|modified)|change|edit|update|modify)\b[ \t]*(?:\([^()\n]*\))?[ \t]*:?\**[ \t]*$"
    r"((?:\n[ \t]*)?(?:\n[ \t]*[-*][ \t]+[^\n]*)+)")


def files_change_lists(text: str) -> list[str]:
    """The text of each "Files that change" list in a request: "Files that change: a.py" or a list under it, and the
    heading form "## Files that change" with its list under it."""
    return _FILES_CHANGE.findall(text or "") + _FILES_CHANGE_HEAD.findall(text or "")


# a heading that is only that: "Fixes", "The fixes", "Requested changes:", not "No changes to the tests"; numbered
# ("2. Fixes") or a plain Markdown heading ("## Fixes (files: ...)"; task 73)
_FIX_HEADING = re.compile(r"(?i)[ \t#]*(?:\d{1,2}[.)]\s*)?(?:the\s+)?(?:requested\s+|needed\s+|bug\s+)?(?:fix|fixes|changes)"
                          r"(?:\s+(?:needed|requested|wanted|to\s+make))?(?:\s*\([^)]*\))?[\s:.]*")


_ITEM = re.compile(r"(?m)^\s*(\d{1,2})[.)]\s+(\S.*)$")


# "## 1. README: ...": a change numbered as a Markdown heading (task 60)
_HEAD_ITEM = re.compile(r"(?m)^[ \t]*(#{1,6})[ \t]*(\d{1,2})[.)][ \t]+(\S.*)$")


_HEADING = re.compile(r"(?m)^[ \t]*(#{1,6})[ \t]+\S")


_README_ITEM = re.compile(r"(?i)^\s*(?:#{1,6}\s*)?\d{1,2}[.)]\s+[`*]*README(?:\.md)?\b")


# the files an item's own heading names, in brackets at its end: "## 3. Two new tests write into ... (test_request.py)"
_HEAD_FILES = re.compile(r"\(([^()]*)\)[\s*`]*$")


_FILE_NAME = re.compile(r"(?<![\w.])[\w-]+(?:\.[\w-]+)*\.(?:py|json|md|txt|ps1|cs|toml|ya?ml|ini|cfg|[mc]?js)\b", re.I)


def heading_files(item: str) -> list[str]:
    """The file names in brackets at the end of an item's first line ([] when there are none)."""
    lines = (item or "").strip().splitlines()
    m = _HEAD_FILES.search(lines[0]) if lines else None
    return _FILE_NAME.findall(m.group(1)) if m else []


def late_item(item: str) -> str:
    """Which later step alone can make this numbered change ('' = the fix rounds can): "tests" when its heading names
    only the request's own test file (its named tests change only in the one-time correcting step, and no fix round
    may touch that file); "readme" when it names no file and every lettered check is about the README or the test run
    (the README is written last, then checked: readme_items). So no round checks what no fix can reach (task 90)."""
    heads = heading_files(item)
    if heads:
        return "tests" if all(h.lower() == REQUEST_TESTS for h in heads) else ""
    subs = sub_points(item)
    about = [k for k, v in subs.items() if re.search(r"(?i)\bREADME\b", v)]
    if about and all(is_run_check(f"0{k}: {v}") for k, v in subs.items() if k not in about):
        return "readme"
    return ""


def _readme_item(item: str) -> bool:
    """A numbered change for the README: its heading starts with README, or late_item says only the README step can
    make it."""
    return bool(_README_ITEM.match(item)) or late_item(item) == "readme"


def numbered_items(change: str) -> dict[int, str]:
    """The numbered changes in a request ("1. ...", "2) ..."), each with its following lines. A request that numbers
    its changes as Markdown headings ("## 1. ...") is read by those headings alone (numbered lines inside one stay
    part of it); each ends at the next heading of the same level or higher."""
    change = change or ""
    heads = list(_HEAD_ITEM.finditer(change))
    if heads:
        items = {}
        for m in heads:
            level = len(m.group(1))
            end = next((h.start() for h in _HEADING.finditer(change, m.end()) if len(h.group(1)) <= level),
                       len(change))
            items.setdefault(int(m.group(2)), change[m.start():end].strip())
        return items
    items, marks = {}, list(_ITEM.finditer(change))
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(change)
        items[int(m.group(1))] = change[m.start():end].strip()
    return items or _plain_heading_items(change)


_PLAIN_HEAD = re.compile(r"(?m)^[ \t]*(#{1,6})[ \t]+(\S.*?)[ \t]*$")


_CHECKS_HEADING = re.compile(r"(?i)(?:the\s+)?checks?(?:\s*\([^)]*\))?[\s:.]*")


def _plain_heading_items(change: str) -> dict[int, str]:
    """A request with nothing numbered: its plain "## Fixes" / "## Changes" / "## Checks" headings, numbered in order,
    each with its lines up to the next heading of the same level or higher. Other headings ("## Not covered") aren't
    items (task 73)."""
    items: dict[int, str] = {}
    for m in _PLAIN_HEAD.finditer(change):
        if not (_FIX_HEADING.fullmatch(m.group(2)) or _CHECKS_HEADING.fullmatch(m.group(2))):
            continue
        level = len(m.group(1))
        end = next((h.start() for h in _HEADING.finditer(change, m.end()) if len(h.group(1)) <= level), len(change))
        items[len(items) + 1] = change[m.start():end].strip()
    return items


_CHECKS_LINE = re.compile(r"(?mi)^\s*[-*]?\s*Checks?:\s*(.+(?:\n(?!\s*[-*]\s(?!\s*\([a-z]\))|\s*\d{1,2}[.)]\s).+)*)")


# "2f: DONE - test_a.py: `assert x`", "2 (f): DONE ...", "**2.f** — DONE ..."
_PROOF = re.compile(r"(?i)^[\s*|>\-]*(?:item\s*)?(\d{1,2})\s*[.\s]?\(?([a-z])?\)?[\s*]*[:.)\-–—|]+[\s*]*"
                    r"(DONE|MISSING)\b\**[\s:\-–—|]*(.*)$")


_PROOF_FILE = re.compile(r"[\w./\\-]+\.(?:py|json|ps1|psm1|cs|ts|js|java|xml|txt|ini|toml|cfg)\b")


def sub_points(item: str) -> dict[str, str]:
    """The lettered checks in an item's "Checks:" line: {"a": "...", "b": "..."}, each ticked on its own (task 56)."""
    m = _CHECKS_LINE.search(item or "")
    if not m:
        return _letter_lines(item or "")
    return _name_the_tests(_lettered(m.group(1)), (item or "")[:m.start()])


# "Both tests still pass, ...": the tests are named in the item, not in the check (task 91)
_COUNT_TESTS = re.compile(r"(?i)^(?:both|(?:the|these)\s+(two|three|four))\s+tests\b")


_COUNT_WORDS = {"two": 2, "three": 3, "four": 4}


def _name_the_tests(subs: dict[str, str], body: str) -> dict[str, str]:
    """A "both/the two tests ... pass" check that names no test gets its item's test names after "pass", only when the
    item names exactly as many as the check says; anything else is left as written."""
    names = list(dict.fromkeys(_TEST_NAME.findall(body)))
    if not names:
        return subs
    out = dict(subs)
    for k, v in subs.items():
        m = _COUNT_TESTS.match(v)
        if not m or _TEST_NAME.search(v) or not _NAMED_PASS.match(v):
            continue
        if _COUNT_WORDS.get((m.group(1) or "").lower(), 2) != len(names):
            continue
        p = re.search(r"\bpass(?:es)?\b", v)
        if p:
            out[k] = v[:p.end()] + f" ({', '.join(names)})" + v[p.end():]
    return out


_REFERS = re.compile(r"(?i)\b(?:checks?|items?|points?|fix(?:es)?|rules?|steps?|parts?|letters?|to|and|or|of|in|see|like|as|"
                     r"with|under|by|for|from|than)\W*$")


def _lettered(text: str) -> dict[str, str]:
    """The "(a) ..." checks in a "Checks:" text. A letter opens a check at the start of a line or list entry, or on the
    same line when it's the next letter and nothing refers to it: "the README in check (a) of the topics request" is
    part of the sentence, not a check of its own."""
    starts: list[tuple[int, int, str]] = []
    for m in re.finditer(r"\(([a-z])\)\s*(?=\S)", text):
        line = text[text.rfind("\n", 0, m.start()) + 1:m.start()]
        first = not re.sub(r"^\s*(?:[-*]\s+)?", "", line)
        if any(k == m.group(1) for _, _, k in starts):
            continue
        if first or not starts and not text[:m.start()].strip() \
                or starts and m.group(1) == chr(ord(starts[-1][2]) + 1) and not _REFERS.search(text[:m.start()]):
            starts.append((m.start(), m.end(), m.group(1)))
    out = {}
    for (_, at, k), nxt in zip(starts, starts[1:] + [(len(text), 0, "")]):
        out[k] = re.sub(r"\s+", " ", text[at:nxt[0]]).strip(" ;.")
    return {k: v for k, v in out.items() if v}


_LETTER_START = re.compile(r"^[ \t]*(?:[-*][ \t]*)?\(([a-z])\)[ \t]*(\S.*)$")


def _split_letters(item: str) -> list[str]:
    """The item's lines, a line holding several lettered checks split before each next letter that follows a "."
    or ";" (task 65)."""
    lines: list[str] = []
    for line in item.splitlines():
        m = _LETTER_START.match(line)
        while m:
            nxt = chr(ord(m.group(1)) + 1)
            cut = re.search(r"(?<=[.;])[ \t]+(?=\(" + nxt + r"\)[ \t]*\S)", line)
            if not cut:
                break
            lines.append(line[:cut.start()])
            line = line[cut.end():]
            m = _LETTER_START.match(line)
        lines.append(line)
    return lines


def _letter_lines(item: str) -> dict[str, str]:
    """Lettered checks that each start their own line, "(a) ...", "(b) ...", in an item with no "Checks:" line;
    from (a) on, in order, at least two (task 60). A line that runs on (not ended by
    ";" or ".") takes the next lines until a blank line, a heading or a list mark.
    Under a plain heading ("## Checks", not numbered) the letters may go on from the item before: (d), (e)...
    (task 73)."""
    out: dict[str, str] = {}
    key, open_ = "", False
    plain = bool(re.match(r"[ \t]*#{1,6}[ \t]+\D", item))    # a paragraph per point: it runs on to a blank line
    first = "" if plain else "a"
    for line in _split_letters(item):
        m = _LETTER_START.match(line)
        if m and not out and not first:
            first = m.group(1)
        if m and m.group(1) == chr(ord(first or "a") + len(out)):
            key, open_ = m.group(1), True
            out[key] = m.group(2)
        elif key and open_ and line.strip() and not re.match(r"[ \t]*(?:#|[-*][ \t]|\d{1,2}[.)]\s|\([a-z]\))",
                                                             line):
            out[key] += " " + line.strip()
        else:
            open_ = False
            continue
        open_ = plain or not out[key].rstrip().endswith((";", "."))
    if len(out) < 2:
        return {}
    return {k: re.sub(r"\s+", " ", v).strip(" ;.") for k, v in out.items()}


def _json_reply(reply: str) -> dict | None:
    """The JSON object a reply holds (bare or inside a code fence), or None."""
    t = reply or ""
    i = t.find("{")
    if i < 0:
        return None
    try:
        data, _ = json.JSONDecoder().raw_decode(t[i:])
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


_PROOF_KEY = re.compile(r"(?i)^\W*(?:item\s*)?(\d{1,2})\s*[.\s]?\(?([a-z])?\)?\W*$")


def _json_proofs(reply: str) -> dict[str, tuple[str, str, str, str]]:
    """The checklist read from {"checks": [...]}: the same tuples _parse_proofs gives for the same lines."""
    data = _json_reply(reply)
    got: dict[str, tuple[str, str, str, str]] = {}
    for c in (data or {}).get("checks") or []:
        if not isinstance(c, dict):
            continue
        m = _PROOF_KEY.match(str(c.get("key", "")))
        state = str(c.get("state", "")).upper()
        if not m or state not in ("DONE", "MISSING"):
            continue
        # a quote sent wrapped in backticks, as the line form asks for: the backticks aren't part of the line (task 79)
        quote = str(c.get("quote") or "").strip()
        quote = re.sub(r"^`+([^`].*?)`+$", r"\1", quote, flags=re.S)
        f = _PROOF_FILE.search(str(c.get("file") or ""))
        note = re.sub(r"[`*]+", "", str(c.get("note") or quote))[:200]
        got.setdefault(m.group(1) + (m.group(2) or "").lower(),
                       (state, f.group(0).replace("\\", "/") if f else "", quote, note))
    return got


def _parse_proofs(reply: str) -> dict[str, tuple[str, str, str, str]]:
    """{"2" or "2f": (DONE|MISSING, file, quote, note)} from a checklist reply: its JSON when it has the answer
    shape, else its lines."""
    got = _json_proofs(reply)
    if got:
        return got
    for line in (reply or "").splitlines():
        m = _PROOF.match(line)
        if not m:
            continue
        rest = m.group(4).strip()
        quote = ""
        tick = re.search(r"`([^`]+)`", rest)
        if tick:
            quote = tick.group(1)
        elif rest.count('"') >= 2:
            quote = rest[rest.index('"') + 1:rest.rindex('"')]
        f = _PROOF_FILE.search(rest.replace(quote, "") if quote else rest)
        key = m.group(1) + (m.group(2) or "").lower()
        got.setdefault(key, (m.group(3).upper(), f.group(0).replace("\\", "/") if f else "", quote,
                             re.sub(r"[`*]+", "", rest)[:200]))
    return got


# -- the request's README changes, checked once the README is written (task 60)
_SAYS_PHRASE = re.compile(r"(?i)\b(?:contains?|names?|has|says|includes?|shows?)\b(?:\s+the\s+heading)?\s+"
                          r"((?:\"[^\"\n]{2,80}\"(?:\s*(?:,|\band\b|\bor\b)\s*)?)+)")


_NEGATED = re.compile(r"(?i)\b(?:no|not|never|none|nothing|unchanged|without)\b")


def request_items(p: dict) -> dict[int, str]:
    """The request's numbered changes (a follow-up's from its change text)."""
    return numbered_items(p.get("change", "")) if p.get("parent_id") else numbered_items(p.get("request", ""))


def readme_only_list(text: str) -> bool:
    """Does the request's own list of files that change name README.md and no other file? (task 109)"""
    bare = re.sub(r'"[^"\n]*"', " ", text or "")
    names = {n.strip("`").lower() for part in files_change_lists(bare) for n in _FILE_NAME.findall(part)}
    return names == {"readme.md"}


def _names_other_file(item: str) -> bool:
    """Does a numbered change name a file other than README.md in its own words (not inside quotes, backticks or a
    code block, which are the README's text)?"""
    bare = re.sub(r"(?s)```.*?(?:```|\Z)", " ", item or "")
    bare = re.sub(r'"[^"]{0,400}"|`[^`\n]*`', " ", bare)
    return any(n.lower() != "readme.md" for n in _FILE_NAME.findall(bare))


def readme_changes_only(p: dict, written: dict[str, str], earlier: Path) -> bool:
    """Is every numbered change a follow-up asks for its README's, with every other file just as in the earlier
    version (`earlier`: its folder)? Then the README step makes only those changes (task 109). Compared as the
    files' own text, line endings and a BOM aside (task 111)."""
    items = request_items(p)
    if not p.get("parent_id") or not items or set(readme_items(p)) != set(items):
        return False

    def plain(text: str) -> str:
        return text.lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")
    for rel, body in written.items():
        if rel.lower().endswith(".md"):
            continue
        old = Path(earlier) / rel
        try:
            if not old.is_file() or plain(old.read_bytes().decode("utf-8", errors="replace")) != plain(body):
                return False
        except OSError:
            return False
    return True


def readme_items(p: dict) -> dict[int, str]:
    """The request's numbered changes that are for its README: by their heading, or every one when the request's list
    of files that change names only README.md (task 109). A change
    there that names another file in its own words stays with the build's checks."""
    items = request_items(p)
    if readme_only_list(str(p.get("change") or "") if p.get("parent_id") else str(p.get("request") or "")):
        return {n: t for n, t in items.items() if _readme_item(t) or not _names_other_file(t)}
    return {n: t for n, t in items.items() if _readme_item(t)}


# A README sentence saying a change the checks found DONE "has not yet been fixed" (task 91)
_FUNC_NAME = re.compile(r"`?\b([A-Za-z_]\w*)\(\)`?")


_DONE_LINE = re.compile(r"these are DONE: ([0-9][0-9, ]*)")


_ABOUT_BEFORE = re.compile(r"(?i)\b(?:earlier|previous|older)\b|\bbefore this version\b|\b(?:was|had)\s+not\b|\b(?:wasn|hadn)['’]t\b")


_TRUE_ONLY = re.compile(r"(?i)\bsays? only what (?:is|'s) true\b|\bsays? nothing\b[^.\n]{0,120}\b(?:checks?|shows?|shown)\b")


def _untrue(text: str, truth: str, items: dict[int, str]) -> tuple[list[str], list[str]]:
    """(the README's lines outside code blocks that say a DONE change's function isn't done, those functions)."""
    m = _DONE_LINE.search(truth or "")
    if not m or not items:
        return [], []
    done = {int(x) for x in re.findall(r"\d+", m.group(1))}
    heads = {n: t.strip().split("\n")[0] for n, t in items.items()}
    open_names = {f for n, h in heads.items() if n not in done for f in _FUNC_NAME.findall(h)}
    names = sorted({f for n in done if n in heads for f in _FUNC_NAME.findall(heads[n])} - open_names)
    if not names:
        return [], []
    out, fence = [], False
    for line in (text or "").splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            fence = not fence
            continue
        if fence or line.startswith(f"> {_CORRECTED}"):
            continue
        plain = re.sub(r'["“][^"“”\n]*["”]', "", line)       # a quoted heading ("see “Not done yet”") isn't a claim
        if _ABOUT_BEFORE.search(plain):                      # "in the earlier version record() was not done" is true
            continue
        if _SAYS_NOT_DONE.search(plain) and any(re.search(rf"\b{re.escape(f)}\(", plain) for f in names):
            out.append(line.strip())
    return out, [f for f in names if any(re.search(rf"\b{re.escape(f)}\(", x) for x in out)]


def untrue_not_done(text: str, truth: str, items: dict[int, str]) -> list[str]:
    """The README lines that say a change the checks found DONE isn't done (by its function's name); [] when none."""
    return _untrue(text, truth, items)[0]


def mark_untrue(ticks: dict[int, tuple[str, str]], r_items: dict[int, str], bad: list[str]) -> dict[int, tuple[str, str]]:
    """The README change that asks for only what is true is MISSING while `bad` (untrue_not_done) holds a line."""
    if not bad:
        return ticks
    out = dict(ticks)
    why = (f"README.md says what the checks don't show: `{bad[0][:140]}`"
           + (f" and {len(bad) - 1} more line{'s' if len(bad) > 2 else ''} like it" if len(bad) > 1 else ""))
    for n, t in r_items.items():
        if _TRUE_ONLY.search(t):
            state, note = out.get(n, ("DONE", ""))
            out[n] = ("MISSING", "; ".join(filter(None, [note if state != "DONE" else "", why]))[:600])
    return out


def readme_phrases_missing(item: str, readme: str) -> list[str]:
    """The quoted words a README change's own checks say it contains ("contains the heading \"X\"", "names \"A\" and
    \"B\"") that the README doesn't; looked up, no model. A check that says what's absent is left to the checker."""
    low, gone = readme.lower(), []
    for text in sub_points(item).values():
        if _NEGATED.search(text):
            continue
        for m in _SAYS_PHRASE.finditer(text):
            gone += [x for x in re.findall(r'"([^"\n]{2,80})"', m.group(1)) if x.lower() not in low and x not in gone]
    return gone


# README changes code can check (task 109): (pattern, quote to be gone, quote to be there, message if wrong)
_RM_Q = r'(?:"(?P<{0}q>[^"]{{2,400}})"|`(?P<{0}c>[^`\n]{{2,400}})`)'


_RM_PARTS = [
    (re.compile(_RM_Q.format("x") + r"\s+becomes:?\s+" + _RM_Q.format("y"), re.I), "x", "y", "doesn't have"),
    (re.compile(r"\breplace\s+(?:the\s+line\s+)?" + _RM_Q.format("x") + r"\s+with:?\s+" + _RM_Q.format("y"), re.I),
     "x", "y", "doesn't have"),
    (re.compile(_RM_Q.format("x") + r"\s+(?:is|are)\s+(?:taken\s+out|removed|deleted|dropped)\b", re.I), "x", "", ""),
    (re.compile(r"\b(?:remove|delete|take\s+out|drop)\s+(?:the\s+line\s+)?" + _RM_Q.format("x"), re.I), "x", "", ""),
    (re.compile(r"\bno\s+" + _RM_Q.format("x") + r"(?:\s+line)?", re.I), "x", "", ""),
    (re.compile(_RM_Q.format("y") + r"\s+(?:stays|remains|is\s+kept)\b", re.I), "", "y", "no longer has")]


_MD_MARKS = re.compile(r"[*`]")


_FENCE = re.compile(r"^([ \t]*)```")


_RM_EXACT = re.compile(r"(?i)\bexactly\s+as\s+(?:written|given|shown)\b")


_RM_TEST_OUT = re.compile(r"(?i)\b(?:test\s+output|unittest\s+prints|what\s+the\s+tests?\s+prints?)\b")


def _md_norm(text: str) -> str:
    """Text as read: no `*` or backticks, spaces made one."""
    return _norm(_MD_MARKS.sub("", text or ""))


def _blocks(lines: list[str]) -> list[tuple[int, int, str]]:
    """Each ``` code block: (its first line's index, its closing fence's index, the opening fence's indentation)."""
    out, start = [], None
    for i, line in enumerate(lines):
        m = _FENCE.match(line)
        if m and start is None:
            start = (i, m.group(1))
        elif m:
            out.append((start[0] + 1, i, start[1]))
            start = None
    return out


def exact_lines(item: str) -> list[str]:
    """The lines of the code block a change gives "exactly as written", as written; none when it gives none."""
    if not _RM_EXACT.search(item or ""):
        return []
    lines = (item or "").replace("\r\n", "\n").split("\n")
    got = _blocks(lines)
    return [x[len(got[0][2]):].rstrip() for x in lines[got[0][0]:got[0][1]]] if got else []


def _block_lines(lines: list[str], a: int, b: int, indent: str) -> list[str]:
    return [(x[len(indent):] if x.startswith(indent) else x.lstrip()).rstrip() for x in lines[a:b]]


def readme_code_checks(item: str, readme: str, real: list[str] | tuple = ()) -> tuple[bool, list[str]]:
    """(decided by code, what's wrong) for a README change made only of parts code can look up (_RM_PARTS, a code
    block given exactly as written, and the test output when `real`, the Sandbox's run, is known). A quote ending in
    "..." is the start of a line; one in double quotes that must be there is prose, looked for outside code blocks; one
    that must be gone is looked for everywhere. Not decided when the change quotes anything else."""
    found, wrong, rest = 0, [], item or ""
    prose = _md_norm(re.sub(r"(?s)```.*?(?:```|\Z)", " ", readme or ""))
    every = _md_norm(readme)
    lines = (readme or "").replace("\r\n", "\n").split("\n")

    def text(m: re.Match, key: str) -> str:
        return m.group(f"{key}q") or m.group(f"{key}c") or ""

    def there(m: re.Match, key: str, anywhere: bool = False) -> bool:
        part = _md_norm(text(m, key).rstrip().removesuffix("..."))
        return bool(part) and part in (prose if m.group(f"{key}q") and not anywhere else every)
    for pattern, gone, kept, say in _RM_PARTS:
        for m in pattern.finditer(item or ""):
            found += 1
            if gone and there(m, gone, True):
                wrong.append(f"README.md still has \"{_norm(text(m, gone))[:80]}\"")
            if kept and not there(m, kept):
                wrong.append(f"README.md {say} \"{_norm(text(m, kept))[:80]}\"")
            rest = rest.replace(m.group(0), " ")
    want = exact_lines(item)
    if want:
        found += 1
        if not any(_block_lines(lines, *b) == want for b in _blocks(lines)):
            wrong.append("README.md has no code block that is exactly the lines this change gives")
        rest = re.sub(r"(?s)```.*?(?:```|\Z)", " ", rest)
    if real and _RM_TEST_OUT.search(item or ""):      # the right run, never judged on a model's quote (task 113)
        found += 1
        if not any(_block_lines(lines, *b) == list(real) for b in _blocks(lines)):
            wrong.append("README.md's test output isn't what the Sandbox printed")
    other = bool(re.search(r'"[^"]{2,}"|`[^`\n]{2,}`|```', rest)) or (not real and bool(_RM_TEST_OUT.search(item or "")))
    return bool(found) and not other, wrong


def _shape(line: str) -> str:
    """What a line of an example is: its text before ":" or "|", so "# rows: 765" is like "# rows: 1808"."""
    line = line.strip()
    return line.split(":", 1)[0] if ":" in line else "|" if "|" in line else line


def put_exact_block(readme: str, want: list[str]) -> str | None:
    """README.md with the code block most like `want` (most lines of the same shapes) made exactly `want`, by code
    (task 112). None when no block, or two, match best."""
    lines = readme.split("\n")
    shapes = {_shape(x) for x in want}
    scored = sorted(((sum(_shape(x) in shapes for x in lines[a:b]), (a, b, ind)) for a, b, ind in _blocks(lines)),
                    reverse=True)
    if not scored or not scored[0][0] or (len(scored) > 1 and scored[1][0] == scored[0][0]):
        return None
    a, b, ind = scored[0][1]
    return "\n".join(lines[:a] + [ind + x if x else x for x in want] + lines[b:])


_UNITTEST_RUN = re.compile(r"(?m)^([.sx]+)\n(-{40,})\n(Ran \d+ tests? in [\d.]+s)\n\n(OK\b[^\n]*)$")


_RAN_LINE = re.compile(r"^\s*Ran \d+ tests? in ")


_DOTS_LINE = re.compile(r"^\s*[.sxEF]{2,}(?:\s|$)")


def real_run(outs: dict[str, str]) -> list[str]:
    """The lines of the one passing unittest run the Sandbox printed; none when there isn't exactly one."""
    runs = [m for out in (outs or {}).values() if (m := _UNITTEST_RUN.search((out or "").replace("\r\n", "\n")))]
    return list(runs[0].groups()[:3]) + ["", runs[0].group(4)] if len(runs) == 1 else []


def real_test_output(readme: str, outs: dict[str, str]) -> str:
    """README.md with each code block showing a plain unittest run (a line of dots and "Ran N tests") made what the
    Sandbox really printed (task 112)."""
    real = real_run(outs)
    if not real:
        return readme
    lines = readme.split("\n")
    for a, b, ind in reversed(_blocks(lines)):
        shown = lines[a:b]
        if any(map(_RAN_LINE.match, shown)) and any(map(_DOTS_LINE.match, shown)) \
                and _block_lines(lines, a, b, ind) != real:
            lines[a:b] = [ind + x if x else x for x in real]
    return "\n".join(lines)


def readme_by_code(text: str, items: dict[int, str], outs: dict[str, str]) -> tuple[str, list[str]]:
    """(README.md, notes) with what code writes itself, no model: a change's block given exactly as written, and the
    test run as the Sandbox printed it."""
    notes = []
    for n, t in items.items():
        want = exact_lines(t)
        new = put_exact_block(text, want) if want else None
        if new is not None and new != text:
            text = new
            notes.append(f"`README.md`: change {n}'s lines put in by code, exactly as asked.")
    new = real_test_output(text, outs)
    if new != text:
        text = new
        notes.append("`README.md`: its test output is what the Sandbox printed.")
    return text, notes


_MD_HEADING = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+\S")


def readme_own(item: str) -> str:
    """A README change without what follows the request's next heading ("## Checks", "## Done when": the build's, not
    the README's; task 122). A "#" line in a code block stays."""
    lines, fence = (item or "").split("\n"), False
    for i, line in enumerate(lines[1:], 1):
        if _FENCE.match(line):
            fence = not fence
        elif not fence and _MD_HEADING.match(line):
            return "\n".join(lines[:i]).rstrip()
    return item or ""


def readme_check(ctx, items: dict[int, str], readme: str, outs: dict[str, str] | None = None,
                 hist: Path | None = None) -> dict[int, tuple[str, str]]:
    """{item: ("DONE" | "MISSING", why)} for the README changes, against the README as written. A change with lettered
    parts is checked part by part: code decides each part it can look up, the model the rest, each with its own quote
    (task 122). A DONE must quote a line of README.md that's really there, and every phrase its checks name must be
    in it. `outs`: what the Sandbox's tests printed; `hist`: the task's history, where the model's reply is kept."""
    real = real_run(outs or {})
    plan: dict[int, dict[str, tuple]] = {}            # item -> {key: ("code", wrong) | ("ask", text)}
    for n, t in items.items():
        decided, wrong = readme_code_checks(t, readme, real)
        parts = {} if wrong or decided else sub_points(readme_own(t))
        if len(parts) < 2:
            plan[n] = {str(n): ("code", wrong) if wrong or decided else ("ask", t)}
            continue
        plan[n] = {}
        for k, s in parts.items():
            d, w = readme_code_checks(s, readme, real)
            plan[n][f"{n}{k}"] = ("code", w) if w or d else ("ask", f"{n}({k}) {s}")
    ask = {key: v[1] for p in plan.values() for key, v in p.items() if v[0] == "ask"}
    got = {}
    if ask:
        lines = [f"{k}: DONE - README.md: `the exact line from README.md that makes this change`   (or {k}: MISSING - "
                 "what's missing)" for k in ask]
        msgs = [{"role": "system", "content": SYSTEM},
                {"role": "user", "content": f"README.md as written:\n```\n{readme}\n```"},
                {"role": "user", "content": "These README changes were asked for:\n\n"
                 + redact("\n\n".join(ask.values()))
                 + "\n\nCheck README.md above, not the request. Reply with one line for each, and no other text:\n"
                 + "\n".join(lines) + "\n\nA DONE must quote one exact line copied from README.md, in backticks; the "
                 "quote is looked up, and a DONE whose quote isn't there counts as missing. If you can't quote it, "
                 "it's MISSING."}]
        reply = ctx.chat(msgs, 4000)
        smithy_diagnose.record(hist, "readme_check", asked=list(ask), reply=reply)
        got = _parse_proofs(reply)
    out = {}
    for n, t in items.items():
        why, whole = [], plan[n].get(str(n), ("",))[0] == "code"
        for key, (how, v) in plan[n].items():
            part = f"({key[len(str(n)):]}) " if key != str(n) else ""
            if how == "code":                         # code's lookup decides; no model answer overrides it
                why += [part + w for w in v]
                continue
            state, _, quote, note = got.get(key) or got.get(str(n)) or ("", "", "", "")
            if not state:
                why.append(part + "the check gave no answer for it")
            elif state != "DONE":
                why.append(part + (note or "said missing"))
            elif len(_md_norm(quote)) < 12 or _md_norm(quote) not in _md_norm(readme):
                why.append(part + f"said done, but its quote isn't in README.md: `{quote[:80]}`")
        gone = [] if whole else readme_phrases_missing(t, readme)
        if gone:
            why.append("README.md doesn't contain " + ", ".join(f'"{x}"' for x in gone))
        out[n] = ("MISSING", "; ".join(why)[:600]) if why else ("DONE", "")
    return out


# a check about the test run itself, not about the program: no unit test can answer it, The Smithy's Sandbox runs can
# (task 76)
_RUN_CHECK = re.compile(r"(?i)\b(?:(?:full|whole) test run|test runner|runner'?s list of tests|"
                        r"appears? in the runner'?s list\b|no (?:other |earlier |old )?test that passed\b|"
                        r"checks? \(?[a-z]\)? to \(?[a-z]\)? of the earlier\b[^.]*\bstill pass|"
                        # fix 10c, task 100: "Every test that passed on task 98 still passes", "The run's report ... says"
                        r"every (?:earlier |old |other )?test that passed (?:on|in|with)\b[^.]{0,60}?\bstill pass(?:es)?\b|"
                        r"(?:the (?:test )?run'?s (?:own )?report|the smithy'?s own (?:listing|report))\b[^.]{0,80}?\bsays?\b)")


# "The existing test test_x passes.", "These twelve tests pass, by these names: ...": about tests by name. Its first
# sentence says so; "the parser passes the text on" and "test_x passes" at the end of a check on the program don't
_NAMED_PASS = re.compile(r"(?i)^(?:[\w'-]+\s+){0,4}?tests?\b[^.;]{0,120}?\bpass(?:es)?\b(?=\s*(?:[.,;:(]|$)|\s+(?:by|now|again|too|and|"
                         r"unchanged|as|with|without)\b)|^`?test_\w+`?(?:(?:,\s*(?:and\s+)?|\s+and\s+)`?test_\w+`?)*\s+"
                         r"(?:still\s+|now\s+)?pass(?:es)?\b(?=\s*(?:[.,;:(]|$)|\s+(?:now|again|too|and|unchanged)\b)")


_TEST_NAME = re.compile(r"\btest_\w+\b(?!\.py)")


def named_tests(check: str) -> list[str]:
    """The tests a "these tests pass" check names; [] when it isn't one."""
    text = check.split(": ", 1)[-1] if re.match(r"\d+[a-z]?: ", check) else check
    if not _NAMED_PASS.match(text.strip()):
        return []
    first = re.split(r"\.(?!\w)|;", text, maxsplit=1)[0]
    return list(dict.fromkeys(_TEST_NAME.findall(first)))


def is_run_check(check: str) -> bool:
    """A "2i: text" check about the test run itself (answered by run_check_answers, never written as a test)."""
    return bool(_RUN_CHECK.search(check.split(": ", 1)[-1])) or bool(named_tests(check))


_CORRECTED = "Corrected by The Smithy after its checks:"


_SAYS_NOT_DONE = re.compile(r"(?i)\bnot\s+(?:\*\*)?(?:yet\s+)?(?:been\s+)?(?:yet\s+)?(?:done|fixed|implemented|made|complete[d]?)\b")
