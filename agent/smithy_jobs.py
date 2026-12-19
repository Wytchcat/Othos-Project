"""The Smithy: task types. Coding only, CPU only; everything it makes is a draft.

- review    a code file: bugs, risks, small improvements
- fix       a code file: a diff (never applied)
- script    a script (saved, never run)
- joomla    a Joomla / YOOtheme override or CSS, built like a small project
- build     a project from scratch: a plan first, then each file in turn, laid
            out like the real project in its own folder, with a README
- followup  a question about an earlier result; on a build or Joomla task it
            makes a new version of the build, in its own folder
- check     study a Windows program with REA and Ghidra and write FEATURES.md,
            SPECS.md and AGENT.md for a clean-room rebuild (smithy_check.py)

Rules, enforced here in code, not in the prompt:
- Files are only read through worker_files (allowlisted folders, private files
  blocked, keys redacted before anything reaches the model).
- A build only writes inside its own folder, drafts\\smithy\\NNNNN-<name>\\: every
  path the model plans is checked (relative, no "..", no drive, no hidden or key
  files, no programs) and checked again after resolving. Nothing is run or
  installed; the user copies what they want into place themselves.
- A build is checked before its README: C# files are compiled together (Windows' own csc.exe,
  into a temporary folder that's deleted), PowerShell, Python and JSON files are parsed, and
  Python imports between the files are checked (with `ast`). The language checkers in
  smithy_checkers.py read them too (ruff, pyright, PSScriptAnalyzer, tsc, javac), and the JSON fields
  a change asks for are checked on every entry. The result is never run, so tests
  are reported as "not run", and a request that wants them passing stays NOT COMPLETE. Each
  numbered item asked for (a first build's request, or a new version's change) is checked off.
"""
from __future__ import annotations

import ast
import collections
import difflib
import json
import logging
import re
import shutil
import subprocess
import tempfile
import time
import warnings
from pathlib import Path, PurePosixPath

try:                                             # the check task: left out of the shared copy of Othos
    import smithy_check
except ImportError:
    smithy_check = None
import smithy_verify
import smithy_write
import smithy_baseline
import smithy_course
import smithy_diagnose
import smithy_given
import smithy_langs
import smithy_plan
import smithy_readmecheck
import smithy_sandbox
from smithy_buildcheck import (_NO_WINDOW, _is_test, build_problems)
from smithy_notes import (_CORRECTED, _FIX_HEADING, _SAYS_NOT_DONE, _untrue, files_change_lists, mark_untrue,
                          numbered_items, readme_by_code, readme_changes_only, readme_check, readme_items,
                          request_items, sub_points, untrue_not_done)
from smithy_plan import (_BUT, _LEAVE, _LEFT_AS_IS, _OTHERS_STAY, _QUOTED_TEXT, _names, _plan_messages, _q, ask_first,
                         asked_part, left_by_name, load_proposal, parse_plan, plan_changes_nothing, plan_contradictions,
                         request_lock, retest_sentences, run_proposal, slug)
from smithy_verify import (BENCHMARKS_LOG, NOTED, REPEATS_FILE, SIDES, _FAILED_LINE, _PARTLY, _refusal, _root_of,
                           _strip_outer_fence, _verify_build, claims_pass, claims_tests, corrected_paper, deciding,
                           decisions, failing_names, inside, noted, record_decision, review_change, sandbox_files,
                           shrink_for_local, stalled, tested_version, whole_change)
from smithy_prompts import JOOMLA, SYSTEM, SYSTEM_TWO_PART
from smithy_testguard import (REQUEST_TESTS, _SENT, _breaks, _func_nodes, added_invisible, bypasses_flag,
                              changed_test_pairs, skips_as_failures, test_edit_refused, test_rules_refused)
from smithy_write import (_edit_messages,
                          _file_messages)
import worker_cloud
import worker_files
import worker_shared
from worker_cloud import BudgetOut, TooLongForLocal
from worker_engine import NOT_COMPLETE, JobType, plain_summary, save_artifact, split_result
from worker_queue import SMITHY
from worker_shared import USER, redact

log = logging.getLogger("worker")
steps = logging.getLogger("worker.step")     # plain step lines (Progress window, Othos's Task Mode)

# a draft's bad string escape ("\." in a docstring) prints a warning each time a draft is parsed, and floods the log
# (fix 9u, task 99). Only that one warning is hidden, for
# everything this process parses from here on; the build check still runs ruff on the drafts.
warnings.filterwarnings("ignore", message=r"invalid escape sequence", category=SyntaxWarning)


# A backslash lost on the way in: a request saved through an escaping step (a JSON or Python string) turns
# "state\academy-glossary.json" into "state" + a bell character + "cademy-glossary.json" (task 58). These four
# control characters are never typed in a request, so the backslash is put back.
_LOST_BACKSLASH = {"\x07": "\\a", "\x08": "\\b", "\x0b": "\\v", "\x0c": "\\f"}
_LOST_RX = re.compile("[\x07\x08\x0b\x0c]")


def lost_backslashes(t: str) -> tuple[str, int]:
    """(the text with each lost backslash put back, how many were)."""
    return _LOST_RX.sub(lambda m: _LOST_BACKSLASH[m.group(0)], t), len(_LOST_RX.findall(t))


def _repaired(p: dict, key: str) -> dict:
    """{"repaired": N} when the request had lost backslashes (kept when the params are checked again)."""
    n = lost_backslashes(str(p.get(key, "")))[1] or int(p.get("repaired") or 0)
    return {"repaired": n} if n else {}


def _text(p: dict, key: str, what: str, min_words: int = 2) -> str:
    t = lost_backslashes(str(p.get(key, "")))[0].strip()
    if len(t.split()) < min_words:
        raise ValueError(f"it needs {what}")
    return t[:20_000]


def _file(p: dict, key: str = "path") -> str:
    path = str(p.get(key, ""))
    ok, why = worker_files.allowed(path)
    if not ok:
        raise ValueError(why)
    return str(Path(path).resolve())


def _code_block(path: str) -> str:
    lang = Path(path).suffix.lstrip(".") or "text"
    return f"File: {Path(path).name}\n```{lang}\n{worker_files.read_for_model(path)}\n```"


# ---------------------------------------------------------------- one-call tasks
REVIEW_ASK = ("Review this code file: real bugs first, then risks (security, crashes, data loss), "
              "then small improvements. Point to the function or line for each. Don't describe what the "
              "file does, and don't copy or rewrite the file.")


def _review(p):
    # the request is repeated after the code: small models follow the last instruction best
    return [{"role": "system", "content": SYSTEM_TWO_PART + "\n" + REVIEW_ASK},
            {"role": "user", "content": _code_block(p["path"]) + "\n\n" + REVIEW_ASK +
             " Use the two headings SPOKEN SUMMARY: and FULL RESULT:."}]


def _fix(p):
    return [{"role": "system", "content": SYSTEM_TWO_PART + (
                "\nDraft a fix for what's asked, as a unified diff (```diff block, paths relative to the file) "
                "that changes as little as possible. Explain the change after the diff. It will NOT be applied "
                f"automatically: {USER} reviews it first.")},
            {"role": "user", "content": f"What to fix: {redact(p['request'])}\n\n{_code_block(p['path'])}\n\n"
                                        f"Now draft the fix for: {redact(p['request'])}. As a ```diff block, "
                                        "with the two headings SPOKEN SUMMARY: and FULL RESULT:."}]


def _script(p):
    return [{"role": "system", "content": SYSTEM_TWO_PART + (
                "\nWrite the script that's asked for, in one fenced code block (PowerShell unless another "
                "language is asked for), with short comments. Then say how to run it. It will be saved as a "
                "draft; it will not be run.")},
            {"role": "user", "content": redact(p["request"])}]


_BLOCK = re.compile(r"```([\w#+.-]*)[^\n]*\n([\s\S]*?)```")
_LANG_EXT = {"powershell": ".ps1", "ps1": ".ps1", "pwsh": ".ps1", "python": ".py", "py": ".py", "json": ".json",
             "csharp": ".cs", "cs": ".cs", "c#": ".cs"}


def _script_problems(full: str) -> list[str]:
    """Parse problems in a script answer's first code block (PowerShell, Python, JSON, C#). Never run."""
    m = _BLOCK.search(full)
    if not m:
        return ["the answer has no code block"]
    ext = _LANG_EXT.get(m.group(1).lower(), ".ps1" if not m.group(1) else "")
    if not ext:
        return []                                             # a language that can't be checked here
    with tempfile.TemporaryDirectory(prefix="smithy-check-") as tmp:
        (Path(tmp) / f"script{ext}").write_text(m.group(2), encoding="utf-8")
        problems, _ = build_problems(Path(tmp), [f"script{ext}"])
    return problems


def _diff_problems(path: str, full: str) -> list[str]:
    """Does the fix's diff apply cleanly to a copy of the file? (`git apply --check`; nothing is changed.)"""
    blocks = [c for l, c in _BLOCK.findall(full) if l.lower() in ("diff", "patch")] or [c for _, c in _BLOCK.findall(full)]
    if not blocks:
        return ["the answer has no diff block"]
    if shutil.which("git") is None:
        return []                                             # can't check here: say nothing rather than guess
    with tempfile.TemporaryDirectory(prefix="smithy-check-") as tmp:
        shutil.copyfile(path, Path(tmp) / Path(path).name)
        # the diff's line ends as the file's (a \r\n diff never applies to a \n file)
        crlf = b"\r\n" in Path(path).read_bytes()
        (Path(tmp) / "fix.diff").write_text(blocks[0], encoding="utf-8", newline="\r\n" if crlf else "\n")
        last = ""
        for strip in ("-p1", "-p0"):
            r = subprocess.run(["git", "apply", "--check", "--recount", "--unsafe-paths", strip, "fix.diff"], cwd=tmp,
                               capture_output=True, text=True, timeout=60, creationflags=_NO_WINDOW)
            if r.returncode == 0:
                return []
            last = (r.stderr or r.stdout).strip().replace(tmp, "")
    return [f"the diff doesn't apply to {Path(path).name}: {last[:400]}"]


_BARE_HUNK = re.compile(r"(?m)^@@[ \t]*(?:@@)?[ \t]*$")


def repair_diff(path: str, full: str) -> str:
    """A diff whose hunks have no line numbers (a bare "@@"; task 27) rebuilt by The Smithy itself: each hunk's old
    lines (context and "-") are found exactly once
    in the file, the new lines ("+" and context) put in their place, and a real diff is written from the
    result. Anything it can't place exactly leaves the answer as it was, for the check to report."""
    m = next((b for b in _BLOCK.finditer(full) if b.group(1).lower() in ("diff", "patch")), None) or _BLOCK.search(full)
    if not m or not _BARE_HUNK.search(m.group(2)):
        return full
    try:
        lines = Path(path).read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeDecodeError):
        return full
    new = list(lines)
    for hunk in re.split(r"(?m)^@@[^\n]*\n", m.group(2))[1:]:
        old_part, new_part = [], []
        for l in hunk.split("\n"):
            if l.startswith("-"):
                old_part.append(l[1:])
            elif l.startswith("+"):
                new_part.append(l[1:])
            elif l.startswith(" ") or l == "":
                if l == "" and not (old_part or new_part):
                    continue
                old_part.append(l[1:]), new_part.append(l[1:])
        while old_part and new_part and old_part[-1] == "" and new_part[-1] == "":   # the block's trailing newline
            old_part.pop(), new_part.pop()
        if not old_part:
            return full                                  # nothing to find it by
        at = [i for i in range(len(new) - len(old_part) + 1) if new[i:i + len(old_part)] == old_part]
        if len(at) != 1:
            return full
        new[at[0]:at[0] + len(old_part)] = new_part
    name = Path(path).name
    diff = "\n".join(difflib.unified_diff(lines, new, f"a/{name}", f"b/{name}", lineterm="")) + "\n"
    log.info("fix: the diff had no line numbers; rebuilt from its lines")
    steps.info("The diff had no line numbers; The Smithy rebuilt it from its lines.")
    return full[:m.start(2)] + diff + full[m.end(2):]


def _checked_answer(ctx, msgs: list[dict], max_tokens: int, problems_of, what: str,
                    repair=None) -> tuple[str, str, list[str]]:
    """One answer, checked; asked again with the problems (up to build_check_rounds) until it checks clean.
    `repair(full) -> full`: a fix The Smithy can make itself first (a diff with no line numbers).
    Returns (summary, full, problems left)."""
    rounds = max(1, int(ctx.cfg.get("build_check_rounds", 3)))
    text = ctx.chat(msgs, max_tokens)
    summary, full = split_result(text)
    if repair:
        full = repair(full)
    problems = problems_of(full)
    for rnd in range(1, rounds + 1):
        if not problems:
            steps.info("The %s checks clean.", what)
            break
        steps.info("Check round %d of %d: the %s has %d problem%s; asking for a fixed one.", rnd, rounds, what,
                   len(problems), "" if len(problems) == 1 else "s")
        text = ctx.chat(msgs + [{"role": "assistant", "content": text},
                                {"role": "user", "content": f"That {what} doesn't check clean:\n- " + "\n- ".join(problems[:20])
                                 + f"\n\nSend the whole {what} again, fixed, with the same two headings."}], max_tokens)
        summary, full = split_result(text)
        if repair:
            full = repair(full)
        problems = problems_of(full)
    return summary, full, problems


def _not_complete(what: str, summary: str, full: str, problems: list[str]) -> tuple[str, str]:
    if not problems:
        return summary, full
    return (f"The {what} is NOT complete: it still doesn't check clean ({len(problems)} problem"
            f"{'s' if len(problems) != 1 else ''}). It's saved as a draft for your review; nothing was run.",
            f"**{NOT_COMPLETE}:**\n- " + "\n- ".join(problems[:20]) + "\n\n" + full)


def _run_script(ctx, p):
    steps.info("Writing the script.")
    summary, full, problems = _checked_answer(ctx, _script(p), 1500, _script_problems, "script")
    summary, full = _not_complete("script", summary, full, problems)
    return summary, full, save_artifact(SMITHY.results_dir, ctx.row["id"], "script", full)


def _run_fix(ctx, p):
    steps.info("Writing the fix.")
    summary, full, problems = _checked_answer(ctx, _fix(p), 1500, lambda f: _diff_problems(p["path"], f), "fix",
                                              repair=lambda f: repair_diff(p["path"], f))
    summary, full = _not_complete("fix", summary, full, problems)
    # saved with the file's own line ends, so `git apply` takes it as it is (as the check above did)
    try:
        crlf = b"\r\n" in Path(p["path"]).read_bytes()
    except OSError:
        crlf = False
    return summary, full, save_artifact(SMITHY.results_dir, ctx.row["id"], "diff", full,
                                        newline="\r\n" if crlf else "\n")


def _followup_messages(p):
    parent = SMITHY.get(int(p["parent_id"]))
    earlier = redact(Path(parent["result_path"]).read_text(encoding="utf-8", errors="replace"))
    msgs = [{"role": "system", "content": SYSTEM_TWO_PART + "\nAnswer the follow-up question about the earlier result."}]
    path = json.loads(parent["params"] or "{}").get("path")
    if path and worker_files.allowed(path)[0]:
        msgs.append({"role": "user", "content": "The file it was about:\n" + _code_block(path)})
    msgs.append({"role": "user", "content": f"Earlier result (task {parent['id']}):\n{earlier[:30_000]}"})
    msgs.append({"role": "user", "content": f"Follow-up question: {redact(p['question'])}"})
    return msgs


def _check_followup(p):
    try:
        pid = int(p.get("parent_id"))
    except (TypeError, ValueError):
        raise ValueError("it needs the number of the earlier task")
    parent = SMITHY.get(pid)
    if parent is None or not parent["result_path"]:
        raise ValueError(f"Smithy task {pid} has no result to ask about")
    return {"parent_id": pid, "question": _text(p, "question", "a question")} | _repaired(p, "question")


# ---------------------------------------------------------------- builds: where files may go


# ---------------------------------------------------------------- builds: the steps


_SELF_CHECK = re.compile(r"(?i)\b(?:self[- ]?check|check (?:itself|your(?:self| own))|clean[- ]?up|tidy|bloat|"
                         r"bad code|dead code|code smells?|lint)\b")


def earlier_files(parent: dict) -> list[dict]:
    """Every file of the earlier version, as plan entries: its plan's files that are there, then any other file in
    its folder (not the README, which each version writes): the request's tests (test_request.py) are written
    outside the plan, and a self check must not leave them out (task 62)."""
    folder = parent.get("folder")
    if folder is None:
        return [{"path": f["path"], "purpose": f.get("purpose", "")} for f in parent["plan"]["files"]]
    out = [{"path": f["path"], "purpose": f.get("purpose", "")} for f in parent["plan"]["files"]
           if (folder / f["path"]).is_file()]
    have = {f["path"] for f in out}
    for x in sorted(folder.rglob("*")):
        rel = x.relative_to(folder).as_posix()
        hidden = any(part.startswith(".") or part == "__pycache__" for part in rel.split("/"))   # caches, tools' folders
        if x.is_file() and rel not in have and rel.lower() != "readme.md" and not hidden:
            out.append({"path": rel, "purpose": "kept from the earlier version"})
    return out


def is_self_check(change: str) -> bool:
    """A change that asks The Smithy to check and clean the code it has, with no numbered changes of its own."""
    return bool(_SELF_CHECK.search(change)) and not numbered_items(change)


_REMOVE = re.compile(r"(?i)" + _SENT + r"\b(?:remove|delete|drop|get rid of|take out|retire|merge)\b" + _SENT)


worker_cloud.LOCAL_SHRINK = shrink_for_local


def _stage_files(staged: list[str], written: dict, change: str) -> list[str]:
    """The files one stage edits: the long earlier-version files being edited, plus any other file of this build
    that the stage's own changes name, new files too (task 55)."""
    named = sorted(_names(change, [{"path": r} for r in written if r not in staged and not r.lower().endswith(".md")],
                          stems=True))         # a file named without .py counts too (task 56)
    # of the earlier-version files, only the ones the stage's changes name, and the tests when it has lettered
    # checks; all of them when it names none (fix 9s, task 99: each file asked costs a call)
    own = set(_names(change, [{"path": r} for r in staged], stems=True))
    if own:
        own |= {r for r in staged if smithy_langs.is_test(r)} if sub_points(change) else set()
        return [r for r in staged if r in own] + named
    return list(staged) + named


_README_WORD = re.compile(r"(?i)(?<![\w.-])`?readme(?:\.md)?`?(?![\w-])")


def request_keeps_readme(change: str) -> bool:
    """Does the request's own words keep README.md as it is ("Every other project file stays exactly as it is, README.md
    ... included", "README.md stays unchanged", "leave README.md as it is")? Never when its list of files that change
    names the README. The README is no plan file, so request_lock never covers it (fix 9b, task 94)."""
    bare = re.sub(r'"[^"\n]*"', " ", change or "")
    listed = " ".join(files_change_lists(bare))
    if _README_WORD.search(listed):
        return False
    stays = [_BUT.split(m.group(0))[0] for m in _OTHERS_STAY.finditer(bare)]
    left = left_by_name(bare)
    return any(_README_WORD.search(s) for s in stays + left)


def _keep_unasked(plan: dict, parent: dict, change: str) -> None:
    """A new version's plan, checked in code (task 52):
    - a file the earlier version already has is never "new": at most "changed"
    - when the change limits itself to the files it names ("only", "no other file"), every other file is "same".
    Which files it names ("leave them as they are" isn't asking for them, nor "Use only the standard library" an
    "only"; task 54): its "Files:" lines when it has them;
    otherwise every name in it, less those in a "leave them as they are / alone" sentence. A file in its "Files that
    change" list changes, whatever the plan says (request_lock)."""
    before = {f["path"] for f in parent["plan"]["files"]}
    listed, locked = request_lock(change, plan["files"], before)
    for f in plan["files"]:
        if f["path"] in before and f.get("change") == "new":
            f["change"] = "changed"
        if f["path"] in listed and f["path"] not in locked and f.get("change") == "same":
            f["change"] = "changed"
        if f["path"] in locked:
            f["change"] = "same"
    # every file of the earlier version stays unless the change asks for it to go (task 61)
    planned = {f["path"] for f in plan["files"]}
    earlier = earlier_files(parent)
    gone = _names(" ".join(_REMOVE.findall(change)), earlier, stems=True)
    for f in earlier:
        if f["path"] not in planned and f["path"] not in gone:
            plan["files"].append({"path": f["path"], "purpose": f.get("purpose", ""), "change": "same"})
            plan.setdefault("kept_unplanned", []).append(f["path"])


_KEEP_TITLE = re.compile(r"(?i)^\W*(?:keep|leave)\b")
_LEAVE_ALONE = re.compile(r"(?i)\bleave\b.*\b(?:alone|as (?:it|they) (?:is|are)|unchanged)\b")
_CHANGE_VERB = re.compile(r"(?i)^\W*(?:add|remove|delete|drop|make|move|restore|fix|change|rename|replace|write|update|"
                          r"correct|put|split|merge|turn|use|set|return|record|store|accept|refuse|take|show|list|give|"
                          r"create|raise|call)\b")


def keeps_file(text: str) -> bool:
    """A lettered fix that only asks to keep or leave a file as it is: "Keep the README line (academy_readme.py)...
    Leave it exactly as it is". Its files stay the same for the whole task (task 73). Not when any part of it asks for
    a change ("Keep the
    list short: remove duplicates")."""
    t = _QUOTED_TEXT.sub(" ", text or "").replace("*", "")
    if not _KEEP_TITLE.match(t):
        return False
    clauses = [c.strip() for c in re.split(r"[;:,!?\n]|\.(?!\w)", t) if c.strip()]
    if not any(_LEFT_AS_IS.search(c) or _LEAVE_ALONE.search(c) for c in clauses):
        return False
    return not any(_CHANGE_VERB.match(c) for c in clauses)
_SCOPE_STOP = set("about after also answer before check each file from give gives given have must never once only other "
                  "over returns same such than that their them then there these they this used uses using well when "
                  "where which with word words".split())


def fix_points(change: str) -> list[dict]:
    """The lettered fixes of a request: the (a), (b)... lines of a numbered item headed Fixes or Changes
    ([{"item", "key", "text"}]); [] when a request has none, and its plan is then left as it was."""
    out = []
    for n, item in numbered_items(change).items():
        if _FIX_HEADING.fullmatch(item.splitlines()[0]):
            out += [{"item": n, "key": k, "text": v} for k, v in sub_points(item).items()]
    return out


def _scope_words(text: str) -> set[str]:
    return {w.rstrip("s") for w in re.findall(r"[a-z]+", text.lower()) if len(w) >= 4 and w not in _SCOPE_STOP}


def _about_file(rel: str, body: str, purpose: str) -> set[str]:
    """The words a code file says it's about: its name, its purpose, its docstring's first paragraph, and its public
    functions' names with their first lines."""
    said = [PurePosixPath(rel).stem.replace("_", " "), purpose]
    try:
        tree = ast.parse(body)
        said.append((ast.get_docstring(tree) or "").split("\n\n")[0])
        for n in tree.body:
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and not n.name.startswith("_"):
                said += [n.name.replace("_", " "), (ast.get_docstring(n) or "").strip().split("\n")[0]]
    except SyntaxError:
        pass
    return _scope_words(" ".join(said))


def files_for_fix(text: str, files: dict[str, str], purposes: dict[str, str], failing: set[str]) -> list[str]:
    """The earlier version's files one fix needs, with no model; [] when that isn't clear:
    - the files it names, and the one file defining a function it calls (name(...) outside quotes);
    - a fix of the request's own tests: test_request.py and the test files holding the tests that failed before;
    - else the code file that says it's about what the fix talks about (a word few files share counts more), or two
      on a tie. Data files are only changed when named (task 71)."""
    named = _names(asked_part(text), [{"path": r} for r in files], stems=True)
    if retest_sentences("(a) " + text):                 # a fix is a lettered point
        named |= {r for r, b in files.items()
                  if _is_test(r) and (r == REQUEST_TESTS or failing & set(_func_nodes(b)))}
    if named:
        return sorted(named)
    code = {r: b for r, b in files.items() if r.lower().endswith(".py") and not _is_test(r)}
    bare = asked_part(_QUOTED_TEXT.sub(" ", text))
    for fn in re.findall(r"\b([a-z_][a-z0-9_]{2,})\(", bare):
        homes = [r for r, b in code.items() if re.search(rf"(?m)^(?:async )?def {re.escape(fn)}\(", b)]
        if len(homes) == 1:
            named.add(homes[0])
    if named:
        return sorted(named)
    about = {r: _about_file(r, b, purposes.get(r, "")) for r, b in code.items()}
    want = _scope_words(bare)
    df = collections.Counter(w for ws in about.values() for w in ws)
    score = {r: sum(1 / df[w] for w in sorted(ws & want)) for r, ws in about.items()}
    top = max(score.values(), default=0.0)
    best = sorted(r for r, v in score.items() if top - v < 1e-9)
    return best if top >= 1.0 and len(best) <= 2 else []


def scope_to_fixes(plan: dict, parent: dict, change: str, failing: set[str]) -> str:
    """A follow-up with lettered fixes changes only the files those fixes need: plan["fixes"] says which, and every
    other file of the earlier version is "same" (copied, untouched). Returns what it did in words, "" when the
    request has no lettered fixes. When any fix's files aren't clear, the plan stays as it was and that's said.
    Working code isn't rewritten for fixes that don't need it (task 71)."""
    points = fix_points(change)
    if not points:
        return ""
    files = {}
    for f in earlier_files(parent):
        at = parent["folder"] / f["path"]
        if at.is_file():
            files[f["path"]] = at.read_text(encoding="utf-8-sig", errors="replace")
    purposes = {f["path"]: f.get("purpose", "") for f in parent["plan"]["files"]}
    listed = [{"path": r} for r in files]
    kept_by_fix: set[str] = set()
    for pt in points:
        if keeps_file(pt["text"]):                     # "(c) Keep ... (x.py). Leave it exactly as it is"
            pt["files"] = []
            kept_by_fix |= _names(_QUOTED_TEXT.sub(" ", pt["text"]), listed, stems=False)
            continue
        pt["files"] = files_for_fix(pt["text"], files, purposes, failing)
        if not pt["files"]:
            return (f"Which files fix ({pt['key']}) needs isn't clear from the request, so the plan's own list of "
                    "files to change stands.")
    left = _names(" ".join(_LEAVE.findall(change)), listed, stems=True) | kept_by_fix \
        | _names(" ".join(left_by_name(change)), listed)
    need = ({r for pt in points for r in pt["files"]} | _names(asked_part(change), listed, stems=True)) - left
    for f in plan["files"]:
        if f["path"] in files:
            f["change"] = "changed" if f["path"] in need else "same"
    # a new file goes in only when the request names it, or it's the bugfixes entry the request asks for (task 75)
    new = [f["path"] for f in plan["files"] if f["path"] not in files]
    named_new = _names(asked_part(change), [{"path": r} for r in new], stems=False)
    entry = bool(re.search(r"(?i)\bbugfix", change))
    dropped = [r for r in new if r not in named_new and not (entry and r.replace("\\", "/").startswith("bugfixes/"))]
    plan["files"] = [f for f in plan["files"] if f["path"] not in dropped]
    plan["fixes"] = [{**pt, "files": [r for r in pt["files"] if r in need]} for pt in points]
    return (f"Only the files the fixes need change ({len(need)} of {len(files)}): "
            + "; ".join(f"({pt['key']}) {', '.join(pt['files']) or 'none'}" for pt in plan["fixes"])
            + ". The rest are copied as they are."
            + (f" Not asked for, so not added: {', '.join(dropped)}." if dropped else ""))


def fix_request(change: str, fix: dict) -> str:
    """The request as one fix's edit sees it: the items that aren't lists of fixes (the rule, the checks), and that
    one fix."""
    fixed = {pt["item"] for pt in fix_points(change)}
    rest = [t for n, t in numbered_items(change).items() if n not in fixed]
    return "\n\n".join(rest + [f"Make only this fix now, nothing else:\n({fix['key']}) {fix['text']}"])


def near_files(rel: str, files: list[str], written: dict[str, str]) -> dict[str, str]:
    """What one fix's edit is shown: the fix's files and the files `rel` imports, not the whole project."""
    mods = set()
    try:
        for n in ast.walk(ast.parse(written.get(rel, ""))):
            if isinstance(n, ast.ImportFrom) and n.module:
                mods.add(n.module)
            elif isinstance(n, ast.Import):
                mods.update(a.name for a in n.names)
    except SyntaxError:
        pass
    return {r: b for r, b in written.items() if r != rel and (
        r in files or r.lower().endswith(".py") and r[:-3].replace("/", ".") in mods)}


def build_by_fix(ctx, job_id: int, p: dict, desc: str, plan: dict, folder: Path, written: dict[str, str],
                 budget: int, saved: Path) -> list[str]:
    """The lettered fixes made one at a time, each only in its own files; returns the notes. test_request.py isn't
    edited here: it has its own guarded correction step. A test file's edit is kept only if it weakens nothing. Out
    of tokens: stops with the files kept, never this PC's model. What's done is saved, so a pause carries on."""
    change = p.get("change", "")
    state = json.loads(saved.read_text(encoding="utf-8")) if saved.exists() else {"done": [], "notes": []}
    first = str(p.get("request", "")).split("\n\nNew version")[0]     # without the whole change: one fix at a time
    try:
        with worker_shared.no_local_after_limit(bool(ctx.cfg.get("stop_at_cloud_limit", True))):
            for fx in plan.get("fixes") or []:
                for rel in fx["files"]:
                    tag = f"{fx['item']}{fx['key']}:{rel}"
                    if tag in state["done"] or rel == REQUEST_TESTS or rel not in written:
                        continue
                    steps.info("Fix (%s), only in %s.", fx["key"], rel)
                    old = written[rel]
                    msgs = _edit_messages({**p, "request": first, "change": fix_request(change, fx)}, desc, plan, rel,
                                          near_files(rel, fx["files"], written), old,
                                          f"Make only fix ({fx['key']}) in {rel}", budget)
                    body, note = smithy_write._edit_file(ctx, job_id, msgs, rel, old, others=written)
                    why = _breaks(rel, old, body)
                    if not why and body != old and smithy_langs.is_test(rel):
                        why = test_edit_refused(rel, old, body, change)
                        for name, was, now in ([] if why else changed_test_pairs(old, body)):
                            if now is not None and (said := review_change(ctx, change, name, ast.unparse(was),
                                                                          ast.unparse(now))):
                                why = f"{name}: {said}"
                                break
                    if why:
                        note = f"`{rel}`: its edit wasn't kept ({why}); left for the checks"
                    elif body != old:
                        inside(folder, rel).write_text(body, encoding="utf-8")
                        written[rel] = body
                    state["notes"].append(f"fix ({fx['key']}): {note}")
                    state["done"].append(tag)
                    saved.write_text(json.dumps(state, indent=2), encoding="utf-8")
    except (BudgetOut, TooLongForLocal) as e:
        steps.info("The fixes stopped here, with the files kept: %s.", e)
        return state["notes"] + [f"**the fixes stopped early ({e}); the files so far are kept**"]
    return state["notes"]


_RUNTIME_DIRS = {"state", "drafts", "logs", "brain"}      # Othos's own folders a program writes while it runs
_FOLDER_WORDS = re.compile(r"(?i)\b(?:folder|directory|dir)\b")


def not_build_files(files: list[dict]) -> tuple[list[dict], list[str]]:
    """(the plan's files that are files of the build, why each other one was left out). Left out, so no folder is
    written as a file (task 57):
    - a folder: a path another planned path is inside, or one with no file ending whose purpose calls it a folder;
    - a place the program writes to while it runs: under state/, drafts/, logs/ or brain/ (made at run time,
      never shipped in the build)."""
    paths = [f["path"].replace("\\", "/") for f in files]
    kept, left = [], []
    for f, p in zip(files, paths):
        if any(o != p and o.lower().startswith(p.lower().rstrip("/") + "/") for o in paths) \
                or (not PurePosixPath(p).suffix and _FOLDER_WORDS.search(f.get("purpose", ""))):
            left.append(f"{p} (a folder, not a file)")
        elif p.split("/")[0].lower() in _RUNTIME_DIRS:
            left.append(f"{p} (written by the program when it runs, under {p.split('/')[0]}/, not part of the build)")
        else:
            kept.append(f)
    return kept, left


def _join_continued(text: str, more: str) -> str:
    """A cut-off reply plus the model's "continue". When the continuation starts the file over
    (its first code line is the file's first code line), keep the fresh copy instead of both
    (a file can come out twice, joined mid-word). When it repeats the last few lines,
    drop the repeat."""
    if more.lstrip().startswith("```"):                 # "```csharp" opening a new block: drop that whole line
        more = more.lstrip().split("\n", 1)[1] if "\n" in more.lstrip() else ""
    head, sep, code = text.partition("```")
    code_lines = [l for l in code.split("\n")[1:] if l.strip()] if sep else []
    more_lines = [l for l in more.split("\n") if l.strip()]
    if code_lines and more_lines and more_lines[0].strip() == code_lines[0].strip():
        fence_line = code.split("\n", 1)[0]
        fresh = head + "```" + fence_line + "\n" + more.lstrip("\n")
        # keep whichever got further: a fresh copy cut off at the same place again is no progress
        return fresh if len(fresh) > len(text) else text
    for k in range(min(len(text), len(more), 400), 19, -1):   # the overlap: the end of text = the start of more
        if text.endswith(more[:k]):
            return text + more[k:]
    return text + more


def decided(job_id: int) -> dict[str, str]:
    """{test name: "test" (the test is wrong: correct it) | "code" (the test is right: fix the code) | "both"
    (correct the test to the request, and fix the code to it)}."""
    return {k: d["side"] for k, d in decisions(job_id).items()}


def decide(job_id: int, test: str, side: str) -> str:
    """An override, never asked of anyone: The Smithy judges a locked test itself (the user's rule: it's The Smithy's
    problem to solve, not the user's)."""
    if side not in SIDES:
        raise ValueError('say "test" (the test is wrong), "code" (the code is wrong) or "both"')
    if not re.fullmatch(r"test\w*", test or ""):
        raise ValueError(f"{test!r} isn't a test name (they start with test)")
    if SMITHY.get(job_id) is None:
        raise ValueError(f"there's no Smithy task {job_id}")
    record_decision(job_id, test, side, "person")
    return (f"Task {job_id}: {test} is wrong, so the next run corrects the test to match the request (the code isn't "
            "changed to fit it)." if side == "test" else
            f"Task {job_id}: {test} and the code are both wrong, so the next run corrects the test to the request "
            "and fixes the code to do what the request asks." if side == "both" else
            f"Task {job_id}: {test} is right, so the next run fixes the code for it (the test stays as it is).") \
        + f" Carry on with: smithy.py continue {job_id}"


# the reply room of a step that writes a whole file. A model that thinks first (gpt-oss-120b) spends the room on its thinking
# before the file, and 3,000 left none for it (task 114). The whole-file writes of the test files get 8,000.
WRITE_ROOM = 8000


def reads_readme(written: dict[str, str]) -> list[str]:
    """The build's test files that name README.md: they can only pass once the README is written, which is last.
    Python and JavaScript tests both (task 121)."""
    return [r for r in sorted(written) if smithy_langs.is_test(r)
            and re.search(r"(?i)(?<![\w.])readme\.md\b", written[r])]


def ran_after_readme(notes: list[str], sandbox: dict) -> list[str]:
    """The checks' notes with each "**Tests not run...:**" note saying they were run after the README, when that run
    ran (fix 9w). A run after the README that didn't run leaves them as they are."""
    if sandbox.get("status") not in ("passed", "failed", "timeout"):
        return notes
    return [re.sub(r"^\*\*Tests not run( in the Sandbox)?:\*\*", r"**Tests not run during the checks\1:**", x).rstrip()
            + " They were run after the README was written (below)."
            if re.match(r"\*\*Tests not run(?: in the Sandbox)?:\*\*", x) else x for x in notes]


def after_readme(sandbox: dict, before: set[str], left: list[str], before_from: str = "") -> tuple[str, list[str]]:
    """(the note, the new `left`) for the run after the README was written, against the last run's failing tests
    `before`: all passing now takes back "its tests failed in the Sandbox"; a test that passed before and fails now is
    added to `left`; otherwise `left` stays as it was (the checks' own judgment of what failed stands). `before_from`:
    where `before` came from, when it isn't this task's own last run ("task 91's last run")."""
    if sandbox["status"] not in ("passed", "failed", "timeout"):
        return f"**Tests not run again after the README was written:** {sandbox.get('why') or sandbox['status']}.", left
    # they ran now, so "its tests weren't run (...)" is no longer true (fix 9w, task 100)
    left = [x for x in left if not x.startswith("its tests weren't run")]
    said = ", ".join(f"`{t}` {s}" for t, s in sandbox["tests"].items())
    now = failing_names(sandbox)
    note = f"**Tests run again in the Sandbox after the README was written** (a test reads README.md): {said}"
    if sandbox["status"] == "passed":
        return note + "; all passed.", [x for x in left if not re.fullmatch(r"its tests (?:failed|ran out of time) in "
                                                                          r"the Sandbox", x)]
    # a timeout's names can't be read (the file's name stands for them): it says it ran out of time, nothing more
    fixed, broke = (sorted(before - now), sorted(now - before)) if sandbox["status"] == "failed" else ([], [])
    note += (f"; {len(now)} failing ({before_from or 'the run before'}: {len(before)})"
             + (f"; passing now: {', '.join(fixed[:8])}" if fixed else "")
             + (f"; failing now, not before: {', '.join(broke[:8])}" if broke else "") + ". The last lines:\n\n"
             + "\n\n".join(f"`{t}`:\n```\n{o}\n```" for t, o in sandbox["output"].items()
                           if sandbox["tests"].get(t) != "passed"))
    if broke:
        left = left + [f"after the README was written, {len(broke)} test{'s' if len(broke) != 1 else ''} that passed "
                       f"before fail{'s' if len(broke) == 1 else ''} ({', '.join(broke[:4])})"]
    elif sandbox["status"] == "timeout" and not any("in the Sandbox" in x for x in left):
        left = left + ["its tests ran out of time in the Sandbox"]
    return note, left


def repeats_for(job_id: int) -> tuple[str, int]:
    """`smithy.py repeats TASK`: (what to say, how many tests still need a decision)."""
    root = _root_of(int(job_id))
    tasks = smithy_verify.project_tasks(job_id)
    decided = smithy_baseline.load_decisions(SMITHY.results_dir / REPEATS_FILE).get(str(root), {})
    names = smithy_baseline.repeats(tasks, decided)
    return smithy_baseline.repeats_text(f"Project started by task {root}", names,
                                        smithy_baseline.unproven(tasks, set(names)), decided), len(names)


def decide_repeat(job_id: int, test: str, side: str, why: str) -> str:
    tasks = smithy_verify.project_tasks(job_id)
    if not any(test in t for x in tasks for t in x["tests"].values()):
        raise ValueError(f"no task of this project has a test called {test}")
    ran = [t["id"] for t in tasks if t["failing"] is not None]
    smithy_baseline.decide(SMITHY.results_dir / REPEATS_FILE, str(_root_of(int(job_id))), test, side, why,
                           max(ran, default=int(job_id)))
    return f"written down: {test}: {side}"


def scorecard_text(last: int = 6) -> str:
    """`smithy.py scorecard`: the benchmarks log, the last tasks of each project, with a plain trend."""
    rows = []
    try:
        for line in (SMITHY.results_dir / BENCHMARKS_LOG).read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    except OSError:
        pass

    def project_of(task: int) -> str:
        try:
            root = _root_of(task)
            return f"Project started by task {root} ({_plan_name(root) or 'no plan name'})"
        except Exception:
            return f"task {task}"
    for r in rows:                                     # a task from before the numbers were kept: from its history
        if r.get("asked") is None and r.get("task"):
            ends = [e for e in smithy_diagnose.read(SMITHY.results_dir / f"{int(r['task']):05d}-history.jsonl")
                    if e.get("kind") == "end"]
            if got := smithy_course.done_from_left(ends[-1].get("left") if ends else []):
                r["done"], r["asked"] = got
    return smithy_course.scorecard(rows, project_of, last, false_drifts())


DRIFTS_FILE = "false-drifts.json"


def false_drifts() -> dict:
    """{task: why} for self-check drifts that turned out to be The Smithy's own mistake (`smithy.py drift-false`)."""
    return smithy_baseline.load_decisions(SMITHY.results_dir / DRIFTS_FILE)


def mark_false_drift(job_id: int, why: str) -> str:
    if SMITHY.get(int(job_id)) is None:
        raise ValueError(f"there's no Smithy task {job_id}")
    if not why.strip():
        raise ValueError("say why, in a few words")
    got = false_drifts()
    got[str(int(job_id))] = " ".join(why.split())[:300]
    (SMITHY.results_dir / DRIFTS_FILE).write_text(json.dumps(got, indent=2), encoding="utf-8")
    return f"task {job_id}: its drift is marked a false alarm (kept in the scorecard, not counted)"


_TOKENS_SO_FAR = re.compile(r"; [\d,]+ cloud tokens for the task so far;")


def _final_tokens(job_id: int, notes: list[str]) -> list[str]:
    """The Benchmarks line's and log row's cloud tokens, counted again once the README is written: the checks
    end before it, so the line and the result's header would disagree (task 58)."""
    tokens = worker_cloud.task_tokens()
    out = [_TOKENS_SO_FAR.sub(f"; {tokens:,} cloud tokens for the task so far;", n)
           if n.startswith("**Benchmarks:**") else n for n in notes]
    log_path = SMITHY.results_dir / BENCHMARKS_LOG
    if job_id and any(n.startswith("**Benchmarks:**") for n in notes):
        try:
            rows = log_path.read_text(encoding="utf-8").splitlines()
            for i in range(len(rows) - 1, -1, -1):
                row = json.loads(rows[i])
                if row.get("task") == job_id:
                    if row.get("task_tokens") != tokens:
                        row["task_tokens"] = tokens
                        rows[i] = json.dumps(row)
                        log_path.write_text("\n".join(rows) + "\n", encoding="utf-8")
                    break
        except (OSError, ValueError):
            pass
    return out


_LICENCE = re.compile(r"(?im)^(?!.*\b(?:no|without|isn['’]t|not)\b.{0,12}LICEN[SC]E).*(?:\b(?:see|in|under)\s+(?:the\s+)?(?-i:LICEN[SC]E)(?:\.\w+)?(?:\s+file|\s+in\b|\s+for\b|[.)]|$)"
                      r"|`LICEN[SC]E(?:\.\w+)?`|\b(?:see|in|under)\s+(?:the\s+)?licen[sc]e\s+file\b)")


_README_NOT_UPDATED = "This README wasn't updated for this version:"


def limit_why(e: Exception) -> str:
    """A limit's reason, short: its first part without what's in brackets ("this task used its limit of 1,200,000
    cloud tokens")."""
    first = str(e).split(";")[0]
    return (first.split(" (", 1)[0] if "(" in first else first).strip().rstrip(".") or "a limit was reached"


def limit_readme(name: str, old: str, files: list[str], left: list[str], why: str) -> str:
    """The README when a limit stops the README step, written by code. The earlier version's is kept as it was, with
    one line at its top saying so; with none, the files and what's left, in plain words. Never the checks' instructions
    to a model or the plan's own words (task 90)."""
    line = f"> {_README_NOT_UPDATED} {why}. It still describes the earlier version."
    old = re.sub(rf"(?m)^> {re.escape(_README_NOT_UPDATED)}.*\n(?:[ \t]*\n)?", "", old or "")
    if old.strip():
        head, _, rest = old.partition("\n") if old.lstrip().startswith("#") else ("", "", old)
        return (head + "\n\n" if head else "") + line + "\n\n" + rest.lstrip("\n")
    state = ("Not complete: " + "; ".join(left) + ".") if left else "The checks found nothing left to do."
    return (f"# {name}\n\n> This README was written without a model: {why}.\n\n## Files\n\n"
            + "\n".join(f"- `{f}`" for f in files) + f"\n\n## State\n\n{state}\n")


def readme_truths(text: str, truth: str, folder: Path, items: dict[int, str] | None = None) -> str:
    """A README with what the checks found said at its top, when it says otherwise or leaves it out: tests that weren't run, or
    that failed (task 83), or a LICENSE file that isn't there. Written by code. What tells how to run the tests is left as
    it is."""
    m = re.search(rf"(?m)^{re.escape(_FAILED_LINE)} (\d+) tests?; new in this version \((\d+)\): (.*)\.$", truth or "")
    text = re.sub(rf"(?m)^> {re.escape(_CORRECTED)}.*\n(?:[ \t]*\n)?", "", text)      # an earlier version's, said again if still so
    said = []
    if "have NOT been run" in (truth or ""):
        text = corrected_paper(text, False, 0, [], top=True)
    elif m and int(m.group(2)):
        new = [x.strip() for x in m.group(3).split(",")]
        if claims_tests(text) or claims_pass(text) or any(x not in text for x in new):
            said.append(f"{m.group(1)} test{'s' if int(m.group(1)) != 1 else ''} failed when they were run; {len(new)} "
                        f"{'is' if len(new) == 1 else 'are'} new in this version: {', '.join(new)}")
    elif m and int(m.group(1)) and claims_all_pass(text):     # only ones that failed before: "all tests pass" is still untrue
        said.append(f"{m.group(1)} test{'s' if int(m.group(1)) != 1 else ''} failed when they were run, all of them failing "
                    "before this version too")
    # a change with one check not met is never "not done at all" (task 84)
    if _SAYS_NOT_DONE.search(re.sub(r"(?s)```.*?(?:```|\Z)", "", text)):
        said += [f"change {n} is in the files, and only this of it isn't met: {what}"
                 for n, what in re.findall(rf"(?m)^{re.escape(_PARTLY)} (\d+): (.*)\.$", truth or "")]
    # ... and a change the checks found DONE, said not to be (task 91)
    _, names = _untrue(text, truth, items or {})
    if names:
        said.append(f"the checks show {', '.join(f + '()' for f in names)} {'is' if len(names) == 1 else 'are'} done; "
                    "a line below that says otherwise is out of date")
    if _LICENCE.search(re.sub(r"(?s)```.*?(?:```|\Z)", "", text)) and not any(
            f.name.lower().startswith(("license", "licence")) for f in Path(folder).iterdir() if f.is_file()):
        said.append("there is no LICENSE file in this project")
    if not said:
        return text
    line = f"> {_CORRECTED} " + ". ".join(x[:1].upper() + x[1:] for x in said) + "."
    old = re.search(rf"(?m)^> {re.escape(_CORRECTED)}.*$", text)
    if old:                                            # said already that none was run: the new part goes on that line
        return text[:old.end()] + " " + line.split(_CORRECTED + " ", 1)[1] + text[old.end():]
    head, _, rest = text.partition("\n") if text.lstrip().startswith("#") else ("", "", text)
    return (head + "\n\n" if head else "") + line + "\n\n" + rest.lstrip("\n")


_ALL_PASS = re.compile(
    r"(?i)\b(?:all|every|each)\s+(?:of\s+)?(?:the\s+|its\s+)?(?:\d+\s+)?(?:existing\s+|unit\s+|project\s+)?tests?\b(?!\s+(?:except|but|other|apart|besides))(?!(?:[^.;\n]|\.(?=\w)){0,60}?\b(?:of|that|which|for|about)\b)"
    r"(?:[^.;\n]|\.(?=\w)){0,60}?\b(?:pass(?:es|ed|ing)?|(?:are|is)\s+green|succeed(?:s|ed)?|run\s+clean)\b"
    r"|\btests\s+all\s+(?:pass(?:ed)?|succeed(?:ed)?)\b|\beverything\s+pass(?:es|ed)\b"
    r"|\b(?:full|whole|entire|complete)\s+(?:test\s+)?suite\b[^.;\n]{0,60}?\b(?:pass(?:es|ed)?|(?:is|was)\s+green|clean)\b"
    r"|\b(?:\d+)\s+(?:tests?\s+)?passed\W{1,3}(?:0|no|zero)\s+fail|\b(?:0|no|zero)\s+(?:test\s+)?failures?\s*(?:[.,;:!)]|$)|\bno\s+tests?\s+fails?\b")


def claims_all_pass(text: str) -> bool:
    """A README that says every test passes (outside code blocks). "All other tests pass", "all but these", what to look for
    when running them, and a pass of the named ones aren't that."""
    plain = re.sub(r"(?s)```.*?(?:```|\Z)", "", text or "").replace("**", "")
    plain = "\n".join(line for line in plain.splitlines() if not line.startswith(f"> {_CORRECTED}"))
    return any(_ALL_PASS.search(s) and not re.search(
        r"(?i)\b(?:not|never|except|other|apart|besides|if|when|once|until|unless|before you|expect(?:ed)?|that passed|which passed|see that|make sure|ensure|check(?:s)? that)\b|n['’]t\b", s)
        for s in re.split(r"(?<=[.;])\s+|\n", plain))


def md_cut_off(text: str, cap: int) -> bool:
    """A Markdown reply that stops part way: an open code block; a last line that is a heading, a bare bullet, or bold or code
    not closed (in one of 2,000 characters or more); or, in one at least half as long as it may be (about `cap` tokens), prose
    with no end to it (task 81). A list
    item needs no full stop."""
    if text.count("```") % 2:
        return True
    lines = [x for x in text.rstrip().splitlines() if x.strip()]
    last = lines[-1].strip() if lines else ""
    if len(text) >= 2000 and (re.match(r"#{1,6} |[-*+]$", last) or last.count("**") % 2 or last.count("`") % 2):
        return True
    return bool(len(text) / 3.5 >= cap / 2 and len(last.split()) >= 5 and not re.match(r"\||```|[-*+] |\d+[.)] ", last) and not re.search(r"[.!?:;)\]}>`*_|\"'\u2019\u201d]$", last))


_SHOWN_CODE = (".py", ".js", ".mjs", ".cjs", ".ps1", ".bat", ".cmd", ".php", ".cs", ".html")


def readme_code(p: dict, written: dict[str, str], room: int = 12000) -> str:
    """The build's own program files, for the README step, so it doesn't make up the calls and their output (task 116).
    Not the given or generated files or the tests; `room` characters in all."""
    shut = {*smithy_given.given(p), *smithy_given.generated_kw(p).get("generated", {})}
    own = [r for r in written if r.lower().endswith(_SHOWN_CODE) and r not in shut and not smithy_given.is_test(r)]
    parts = []
    for i, rel in enumerate(own):
        share = room // (len(own) - i)            # what a short file leaves goes to the ones after it
        body = redact(written[rel])
        if len(body) > share:
            body = body[:share] + "\n(the rest of this file is not shown)"
        room -= min(len(body), share)
        parts.append(f"{rel}:\n```\n{body}\n```")
    return "\n\n".join(parts)


def readme_output(outs: dict[str, str], first: int = 6, last: int = 4) -> str:
    """What each test really printed in the Sandbox, for the README step: its first and last lines, so it makes none up
    (task 117)."""
    parts = []
    for test, out in outs.items():
        lines = [x for x in redact(out or "").splitlines() if x.strip()]
        if len(lines) > first + last:
            lines = lines[:first] + [f"... ({len(lines) - first - last} more lines)"] + lines[-last:]
        if lines:
            parts.append(f"{test} printed:\n```\n" + "\n".join(x[:200] for x in lines) + "\n```")
    if not parts:
        return ""
    return ("What the tests really printed (copy any output you show from this, and never make a line up; you haven't "
            "seen their code, so of a failure say only that the command ends with an error):\n" + "\n\n".join(parts))


def _readme_messages(p: dict, desc: str, plan: dict, written: dict[str, str], truth: str = "") -> list[dict]:
    flavour = ("\n\n" + JOOMLA) if p.get("joomla") else ""
    listing = "\n".join(f"- {path} ({len(body.splitlines())} lines)" for path, body in written.items())
    shown = readme_code(p, written)
    printed = readme_output(p.get("_test_out") or {})
    return [{"role": "system", "content": SYSTEM + flavour},
            {"role": "user", "content": f"The project: {redact(p['request'])}\n\nThe design:\n{desc[:4000]}\n\n"
                                        f"Its files:\n{listing}\n\n"
                                        + (f"Its code (take every name, call and output from this):\n{shown}\n\n"
                                           if shown else "")
                                        + (f"{printed}\n\n" if printed else "")
                                        + (f"What's checked to be true now:\n{truth}\n\n" if truth else "")
                                        + "Write its README.md: what it is, what each file "
                                        "does, where each file goes in the real project, how to install or use "
                                        "it, and anything to check first. Describe only what the files really do. "
                                        "Always include a \"How to run it\" section and, if there are tests, a "
                                        "\"How to test it\" section: numbered steps a beginner can follow (which "
                                        "folder to open, the exact command to type, what they should see when it "
                                        "works, and what a failure looks like). If a question was asked while "
                                        "planning (\"how do I run the tests?\"), make sure the README answers it. "
                                        "Write it in the tone of the request and any answers given while planning "
                                        "(plain and friendly for someone new, short and technical for a "
                                        "programmer), without leaving out anything that's checked to be true. "
                                        "Never guess a user name or a user folder (a guessed C:\\Users\\<name> "
                                        "is almost never the reader's real folder): write paths from "
                                        "the user's own folder as %USERPROFILE%\\... (cmd) or $env:USERPROFILE\\... "
                                        "(PowerShell), or say \"the folder you copied it to\". Commands for "
                                        "Windows go in ```powershell blocks, never ```bash. "
                                        "Plain markdown, no outer code fence."}]


def first_params(parent_id: int) -> dict:
    """The first version's params (its request, joomla, path), found by walking back through the
    versions (a version's own params hold only its change: from the third version on, "The project:"
    lost what it was)."""
    seen, pid = set(), parent_id
    while pid and pid not in seen:
        seen.add(pid)
        row = SMITHY.get(int(pid))
        if row is None:
            break
        pp = json.loads(row["params"] or "{}")
        if pp.get("request"):
            return pp
        pid = pp.get("parent_id")
    return {}


def _project_key(job_id: int) -> str:
    """One key for a project: its first task's request text, so separate builds of the same request (tasks 37 and
    39 to 42) count as one project, not five."""
    root = SMITHY.get(_root_of(job_id))
    request = json.loads(root["params"] or "{}").get("request", "") if root is not None else ""
    return " ".join(request.split()).lower()[:2000] or f"task {_root_of(job_id)}"


def open_work() -> dict:
    """What is waiting and what has gone stale, for a person who doesn't know to look: versions
    waiting for review that a later kept version of the same project replaced ("superseded"), and tasks that kept
    many fixes and never got better ("stuck"). "others": tasks of any other type waiting for review (a review, a fix),
    which no later version replaces, so "Nothing is waiting" is only said when nothing is.
    Nothing is changed here."""
    every = SMITHY.by_status("review", "kept", limit=500)
    rows = [r for r in every if r["type"] in ("build", "joomla", "followup")]
    kept_by_root: dict[str, int] = {}
    for r in rows:
        if r["status"] == "kept":
            root = _project_key(r["id"])
            kept_by_root[root] = max(kept_by_root.get(root, 0), r["id"])
    out: dict = {"waiting": [], "superseded": [], "stuck": [],
                 "others": [{"id": r["id"], "title": r["title"], "type": r["type"]} for r in every
                            if r["status"] == "review" and r["type"] not in ("build", "joomla", "followup")]}
    for r in rows:
        if r["status"] != "review":
            continue
        later = kept_by_root.get(_project_key(r["id"]), 0)
        item = {"id": r["id"], "title": r["title"]}
        if later > r["id"]:
            out["superseded"].append({**item, "replaced_by": later})
            continue
        out["waiting"].append(item)
        stale = smithy_diagnose.kept_without_gain(smithy_diagnose.read(SMITHY.results_dir / f"{r['id']:05d}-history.jsonl"))
        if stale >= smithy_diagnose.NO_GAIN_LIMIT:
            out["stuck"].append({**item, "kept_fixes": stale})
    return out


def tidy_text(work: dict) -> str:
    lines = []
    for w in work["waiting"]:
        lines.append(f"Waiting for your review: task {w['id']}, {w['title']}")
    for w in work.get("others", []):
        lines.append(f"Waiting for your review: task {w['id']} ({w['type']}), {w['title']}")
    for s in work["superseded"]:
        lines.append(f"Replaced: task {s['id']} ({s['title']}) was replaced by kept task {s['replaced_by']}; "
                     "safe to discard")
    for s in work["stuck"]:
        lines.append(f"Stuck: task {s['id']} kept {s['kept_fixes']} fixes without getting better; a smaller "
                     "follow-up with just the failing parts will do better than another run")
    lines[:0] = finished_lately()
    if (again := restart_needed()):
        lines.insert(0, again)
    return chr(10).join(lines) or "Nothing is waiting."


def discard_superseded() -> list[int]:
    """Discards the replaced versions (their drafts too). Only on the user's say-so: smithy.py tidy --discard."""
    import shutil
    gone = []
    for s in open_work()["superseded"]:
        _mark(s["id"], "discarded", f"replaced by kept task {s['replaced_by']}")
        for p in SMITHY.results_dir.glob(f"{s['id']:05d}-*"):
            shutil.rmtree(p) if p.is_dir() else p.unlink(missing_ok=True)
        gone.append(s["id"])
    return gone


# ---------------------------------------------------------------- builds: read, ask, propose


def _queue_from_plan(prop: dict, params: dict) -> int:
    kind = "joomla" if prop.get("joomla") else "build"
    if prop.get("joomla"):
        params["joomla"] = True
    title = REGISTRY[kind].title(params) if kind in REGISTRY else ""
    return SMITHY.add(kind, params, requested_by="plan reply", title=title)


_GO_AHEAD = re.compile(r"\b(?:go\s+ahead|build\s+it|just\s+(?:build|do|make)\s+it|do\s+it|make\s+it\s+now|"
                       r"start\s+(?:it|building)|sounds?\s+good|looks?\s+good|that'?s\s+fine|fine\s+by\s+me|"
                       r"you\s+can\s+build|please\s+build|let'?s\s+go)\b", re.I)


# a "no" aimed at the building itself ("don't build it", "not yet"), not any "don't" ("I don't get the questions")
_GO_NOT = re.compile(r"\b(?:don'?t|do\s+not|not|never|no\s+need\s+to)\s+(?:\w+\s+){0,3}?(?:go\s+ahead|build|do\s+it|start|make\s+it)"
                     r"|\bnot\s+yet\b|^\W*no\b|\bwait\b|\bhold\s+on\b|\bstop\b", re.I)


def _mark(job_id: int, status: str, text: str) -> None:
    SMITHY._change("UPDATE jobs SET status=?, decided=?, decision_text=? WHERE id=? AND status='review'",
                   (status, time.time(), text[:300], job_id))


def reply_to_proposal(job_id: int, text: str, build_now: bool = False) -> str:
    """The user's reply to a proposal: yes -> the build is queued with that plan; no -> dropped; anything else ->
    a revised proposal is queued. build_now (the app's "Build with these answers"): the answers are added
    and it's built straight away, without a revised plan. Returns what was done, in plain words."""
    prop = load_proposal(job_id)
    row = SMITHY.get(job_id)
    if prop is None or row is None:
        raise ValueError(f"Smithy task {job_id} isn't a plan waiting for an answer")
    if row["status"] != "review":
        raise ValueError(f"Smithy task {job_id}'s plan was already answered ({row['status']})")
    text = (text or "").strip()
    if not text:
        raise ValueError("the reply is empty")
    verdict = None if build_now else worker_shared.answer(text) if len(text.split()) <= 4 else None
    if verdict is None and not build_now and _GO_AHEAD.search(text) and not _GO_NOT.search(text):
        # a longer reply that clearly says to go ahead ("ok I still don't get the questions but go ahead and build
        # it"): built now, its words kept as answers
        build_now = True
    if verdict == "no":
        _mark(job_id, "discarded", text)
        return f"Dropped: Smithy task {job_id}'s plan won't be built."
    if verdict == "yes" or build_now:
        answers = list(prop["answers"]) + ([text] if build_now else [])
        defaults = [f"{q['q']} {q['default']}" for q in map(_q, prop["questions"]) if q.get("default")]
        agreed = ("\n\nAgreed while planning (these override the request where they differ):\n- "
                  + "\n- ".join(answers) if answers else "")
        assumed = ("\n\nAssumed in the plan you said yes to:\n- " + "\n- ".join(prop["assumptions"] + defaults)
                   if prop["assumptions"] or defaults else "")
        params = smithy_given.carry(prop, {"request": prop["request"] + agreed + assumed, "plan_task": job_id,
                                           "path": prop.get("path", "")})
        new = _queue_from_plan(prop, params)
        _mark(job_id, "kept", text)
        return (f"Building it with your answers: Smithy task {new}, with the plan from task {job_id}." if build_now
                else f"Building it: Smithy task {new}, with the plan from task {job_id}.")
    params = smithy_given.carry(prop, {"request": prop["request"], "proposal_of": job_id, "answer": text[:4000],
                                       "path": prop.get("path", "")})
    new = _queue_from_plan(prop, params)
    _mark(job_id, "kept", text)
    return f"Revising the plan with your answers: Smithy task {new}."


def carry_on(job_id: int, force: bool = False) -> str:
    """A stopped or failed build back in the queue, as the same task: it keeps its plan, every file already
    written (an empty one is written again) and its cloud-token count, and carries on from there (task 51)."""
    row = SMITHY.get(job_id)
    if row is None:
        raise ValueError(f"there's no Smithy task {job_id}")
    if row["type"] not in ("build", "joomla", "followup"):
        raise ValueError(f"Smithy task {job_id} isn't a build")
    if "adopted" in json.loads(row["params"] or "{}"):       # recorded by smithy_adopt.py: no model made it
        raise ValueError(f"Smithy task {job_id} was built outside The Smithy, so there's nothing of its own to carry "
                         f"on; to change it, start a follow-up of it")
    # a finished build that didn't check clean (NOT COMPLETE, waiting for review) may carry on too: its checks
    # and fix rounds run again on the files it has, and its README is written again (task 51)
    # so may one that says done but is still waiting for review, not kept yet (task 56)
    unfinished = row["status"] == "review"
    if row["status"] not in ("cancelled", "failed") and not unfinished:
        raise ValueError(f"Smithy task {job_id} is {row['status']}, not stopped or waiting for review")
    if not (SMITHY.results_dir / f"{job_id:05d}-plan.json").exists():
        raise ValueError(f"Smithy task {job_id} stopped before it had a plan, so there's nothing to carry on")
    # a task that kept many fixes and never got better is stopped here, in plain words, not run for another day
    # (task 67); "continue ID --force" overrides
    hist = SMITHY.results_dir / f"{job_id:05d}-history.jsonl"
    stale = smithy_diagnose.kept_without_gain(smithy_diagnose.read(hist))
    if stale >= smithy_diagnose.NO_GAIN_LIMIT and not force:
        raise ValueError(f"Smithy task {job_id} has kept {stale} fixes since it last got better, so more of the same "
                         "won't help. Start a smaller follow-up with just the parts still failing, or add --force "
                         "to run it again anyway")
    # the same for test runs that stopped getting better (task 68)
    try:
        cfg = worker_shared.load_json(Path(__file__).with_name("smithy.json"))
    except Exception:
        cfg = {}
    why = stalled(hist, cfg)
    if why and not force:
        raise ValueError(f"Smithy task {job_id} stopped getting better: {why}")
    if force:
        smithy_diagnose.record(hist, "forced")         # the stall count starts again from here
    # its old result and check are made again at the end; the files and the plan are kept
    for old in (f"{job_id:05d}-check.json",):
        (SMITHY.results_dir / old).unlink(missing_ok=True)
    if unfinished and row["artifact"] and Path(row["artifact"]).is_dir():
        (Path(row["artifact"]) / "README.md").unlink(missing_ok=True)      # told the new truth when it's done
    if unfinished:                                     # a new effort: its cloud-token count starts again
        worker_cloud.reset_task_tokens(f"smithy:{job_id}")
    SMITHY._change("UPDATE jobs SET status='queued', error=NULL, finished=NULL, started=NULL, decided=NULL, "
                   "announced=NULL, priority=priority+1 WHERE id=? AND status IN ('cancelled','failed','review')",
                   (job_id,))
    return (f"Smithy task {job_id} is back in the queue; "
            + ("its checks and fixes run again on the files it has." if unfinished
               else "it carries on from the files it had already written."))


_CODE_DIR = Path(__file__).resolve().parent


def _code_changed_at() -> float:
    """The newest change among the worker's own code files (what a restart would load)."""
    stamps = [p.stat().st_mtime for pat in ("smithy*.py", "worker_*.py") for p in _CODE_DIR.glob(pat)]
    return max(stamps, default=0.0)


_LOADED_AT = _code_changed_at()          # the code this worker started with


def restart_needed() -> str:
    """'' while the worker runs the code on disk; else a plain sentence, so nobody has to remember to restart
    after a fix."""
    now = _code_changed_at()
    if now <= _LOADED_AT + 1:
        return ""
    when = time.strftime("%I:%M %p", time.localtime(now)).lstrip("0")
    return f"The Smithy's code changed at {when}; restart it to use the new version."


def note_restart(cfg: dict) -> None:
    """While idle: write (or remove) smithy-restart-needed.txt in the state folder, which `smithy.py tidy` and the app can show."""
    flag = _CODE_DIR / "state" / "smithy-restart-needed.txt"
    text = restart_needed()
    try:
        if text:
            flag.write_text(text + chr(10), encoding="utf-8")
        else:
            flag.unlink(missing_ok=True)
    except OSError:
        pass


def finished_lately(hours: float = 24, now: float | None = None) -> list[str]:
    """A plain line for each task that finished in the last `hours` and waits for review, newest first: the run
    ended, and how it stands (task 67)."""
    since = (now or time.time()) - hours * 3600
    out = []
    for r in SMITHY.by_status("review", limit=50):
        if not r["finished"] or r["finished"] < since:
            continue
        when = time.strftime("%I:%M %p", time.localtime(r["finished"])).lstrip("0")
        head = " ".join((r["summary"] or "").split())[:160]
        out.append(f"Task {r['id']} ({r['title']}) finished at {when}: {head}")
    return out


def note_finished(cfg: dict) -> None:
    """While idle: smithy-finished.txt in the state folder says which runs ended lately, for the app to show."""
    flag = _CODE_DIR / "state" / "smithy-finished.txt"
    lines = finished_lately()
    try:
        if lines:
            flag.write_text(chr(10).join(lines) + chr(10), encoding="utf-8")
        else:
            flag.unlink(missing_ok=True)
    except OSError:
        pass


def on_idle(cfg: dict) -> None:
    """Everything The Smithy does while it has nothing queued."""
    note_restart(cfg)
    note_finished(cfg)
    answer_waiting_plans(cfg)


def answer_waiting_plans(cfg: dict) -> None:
    """build_ask_wait_hours (0 = off, the default): a plan nobody answered in that long is built on its own
    assumptions and default answers (suggestion 7: requests from other sessions, with nobody to answer).
    Called by the worker while it's idle (worker_engine.Profile.on_idle)."""
    hours = float(cfg.get("build_ask_wait_hours", 0) or 0)
    if hours <= 0:
        return
    for r in SMITHY.by_status("review", limit=50):
        prop = load_proposal(r["id"])
        if prop is None:
            continue
        asked = float(prop.get("asked") or r["finished"] or time.time())
        if time.time() - asked >= hours * 3600:
            said = reply_to_proposal(r["id"], "yes")
            log.info("task %d: no answer in %g hours, built on its assumptions: %s", r["id"], hours, said)
            steps.info("Smithy task %d's plan had no answer in %g hours, so it's being built on its own "
                       "assumptions: %s", r["id"], hours, said)


def _course_yardstick(ctx, job_id: int, p: dict, plan: dict, parent: dict | None, results: Path) -> dict:
    """The self-checks' yardstick, written once the plan is ready, and the first checkpoint: a short model check of
    the plan against the project's purpose (it only adds a note). A task carried on keeps its earlier answer."""
    earlier = parent["folder"] if parent else None
    failing = smithy_verify.parent_failing(results, tested_version(results, int(p["parent_id"]))) if parent else None
    first = (first_params(int(p["parent_id"])).get("request") if p.get("parent_id") else "") or p.get("request", "")
    yard = smithy_course.yardstick(p, plan, first, earlier, failing)
    old = smithy_course.load(results, job_id) if job_id else None
    yard["plan_check"] = (old or {}).get("plan_check")
    if not yard["plan_check"] and job_id:
        summary = "\n".join(f"- {f['path']} ({f.get('change', 'new')}): {f.get('purpose', '')[:160]}"
                            for f in plan.get("files", []))
        state, why = smithy_course.model_check(ctx, yard, "The plan", summary)
        yard["plan_check"] = [state, why]
    state, why = yard["plan_check"] or ["unanswered", ""]
    steps.info("Self-check after the plan: %s%s (%d test%s of the earlier version to hold).",
               state, f": {why}" if why else "", len(yard["held_tests"]), "" if len(yard["held_tests"]) == 1 else "s")
    if job_id:
        smithy_course.save(results, job_id, yard)
    return yard


def _set_own_limit(ctx, job_id: int, plan: dict, p: dict, budget: int, parent: dict | None) -> None:
    """cloud.auto_task_tokens: the build looks at its own plan and sets its own token limit, between
    max_tokens_per_task (the least) and auto_task_tokens_max (the most; the user's ceiling, default 600,000).
    Off, or no cloud: max_tokens_per_task as before."""
    cc = ctx.cfg.get("cloud") or {}
    if not cc.get("auto_task_tokens"):
        return
    import worker_cloud
    parent_chars = 0
    if parent:
        parent_chars = sum(len(x.read_text(encoding="utf-8", errors="replace"))
                           for x in parent["folder"].rglob("*") if x.is_file() and x.suffix.lower() != ".md"
                           and x.relative_to(parent["folder"]).as_posix() not in smithy_given.given(p))
    est, why = smithy_plan.estimate_build_tokens(plan, p.get("request", ""), ctx.cfg, budget, parent_chars,
                                                 len(numbered_items(p.get("change", ""))) if parent else 0,
                                                 smithy_given.shown_size(p))
    least = int(cc.get("max_tokens_per_task", 200_000))
    # each second key that's On adds another ceiling's worth (else a second key would add nothing)
    # ... but not one that just said it has no credit left: it adds no room (fix 10a, tasks 99, 100)
    on = worker_cloud.second_keys_on(cc)
    dry = [n for n in on if worker_cloud.no_credit_now(n)]
    extra = [n for n in on if n not in dry]
    most = max(least, int(cc.get("auto_task_tokens_max", 600_000))) * (1 + len(extra))
    limit = min(max(est, least), most)
    if extra:
        why += f"; the ceiling times {1 + len(extra)} for the second key{'s' if len(extra) != 1 else ''} " \
               f"({', '.join(worker_cloud.PROVIDERS[n].spoken for n in extra)})"
    if dry:
        why += f"; not counted, no credit left: {', '.join(worker_cloud.PROVIDERS[n].spoken for n in dry)}"
    note = ("" if est <= most else f"; the estimate was {est:,}, over the ceiling (auto_task_tokens_max)")
    worker_cloud.set_task_limit(limit, why)
    log.info("build %d: its own token limit: %d (estimated %d from %s)", job_id, limit, est, why)
    steps.info("This task's own token limit: %s cloud tokens (from %s%s).", f"{limit:,}", why, note)


def run_build(ctx, p: dict):
    """Plan, then each file, then the README. Picks up where it left off after a pause."""
    job_id = ctx.row["id"]
    max_files = int(ctx.cfg.get("max_build_files", 20))
    budget = int(ctx.cfg.get("context_tokens", 8192)) * 3 // 2      # characters of earlier files to show
    # a cloud model (or the switch order) reads far more than the laptop's local one: show it
    # enough of the earlier version to keep what it's told to keep (shown a part, a model rewrites the rest).
    # 64,000 characters is about 16,000 tokens,
    # under Cerebras's 30,000 tokens a minute with the answer.
    backend_name = str(getattr(getattr(ctx, "backend", None), "name", ""))
    if "cloud" in backend_name or backend_name.startswith("switching"):
        budget = max(budget, int(ctx.cfg.get("cloud_build_chars", 64000)))
    results = SMITHY.results_dir
    results.mkdir(parents=True, exist_ok=True)
    plan_path = results / f"{job_id:05d}-plan.json"
    parent = smithy_verify._parent_build(p["parent_id"]) if p.get("parent_id") else None
    if p.get("parent_id") and parent is None:
        raise ValueError(f"Smithy task {p['parent_id']} isn't a build I can make a new version of")
    if parent:
        first = {k: v for k, v in first_params(p["parent_id"]).items() if k in ("request", "joomla")}
        p = {**first, **parent["params"], **p, "request": (first.get("request") or
                                                          "(the first version's request wasn't found)")
             + f"\n\nNew version {p.get('version', '')}: {p['change']}"}

    # 0. a new build is a proposal first: questions and a plan, then it waits for the user's yes
    if p.get("proposal_of") or (not parent and ask_first(ctx.cfg, p)):
        return run_proposal(ctx, p)
    if p.get("plan_task") and not plan_path.exists():     # the plan the user said yes to
        agreed = results / f"{int(p['plan_task']):05d}-plan.json"
        if agreed.exists():
            shutil.copyfile(agreed, plan_path)
            steps.info("Building with the plan from task %d, which you said yes to.", int(p["plan_task"]))

    # 1. the plan (kept, so a paused build carries on instead of starting again)
    if plan_path.exists():
        saved = json.loads(plan_path.read_text(encoding="utf-8"))
        summary, desc, plan = saved["summary"], saved["desc"], saved["plan"]
    elif parent and is_self_check(p.get("change", "")):
        # a self check needs no plan from a model: every file as it is, and The Smithy's own checks (no model) say
        # what to fix (task 61)
        files = [{**f, "change": "check"} for f in earlier_files(parent)]
        plan = {"name": parent["plan"].get("name", ""), "files": files}
        summary = (f"A self check of all {len(files)} files: every file is kept as it is, and only what The Smithy's "
                   "own checks find is fixed.")
        desc = ("A self check: The Smithy's own checks, with no model, look through every file (unused code and "
                "copies, lint, types, the tests); only what they find is fixed, and behaviour and the file list stay "
                "as they are.")
        plan_path.write_text(json.dumps({"summary": summary, "desc": desc, "plan": plan}, indent=2), encoding="utf-8")
        steps.info("A self check: all %d files kept as they are; The Smithy's own checks say what to fix.", len(files))
    else:
        ctx.step(0.0, 0.10)
        steps.info("Planning the %s.", "new version" if parent else "build")
        msgs = _plan_messages(p, max_files, parent)
        answer = ctx.chat(msgs, 1200)
        try:
            summary, desc, plan = parse_plan(answer, max_files)
        except ValueError as problem:
            # one more try, saying what was wrong (small models sometimes drift)
            log.info("task %d: plan not usable (%s); asking again", job_id, problem)
            steps.info("The plan couldn't be read; asking again.")
            again = ctx.chat(msgs + [{"role": "assistant", "content": answer},
                                     {"role": "user", "content": f"I can't use that plan: {problem}. Reply with only "
                                      "the corrected ```json block (name and files), with real relative paths, "
                                      "nothing else."}], 3000)   # room for models that think first
            try:
                try:
                    summary, desc, plan = parse_plan(answer + "\n\n" + again, max_files)
                except ValueError:
                    # the first answer's broken plan block comes first and wins: keep its words,
                    # drop its code blocks, and read the corrected plan (tasks 3, 5)
                    words = re.sub(r"```[\s\S]*?(?:```|$)", "", answer)
                    summary, desc, plan = parse_plan(words + "\n\n" + again, max_files)
            except ValueError:
                # kept so it can be looked at; the task fails with the reason
                (results / f"{job_id:05d}-plan-unreadable.txt").write_text(
                    answer + "\n\n---\n\n" + again, encoding="utf-8")
                raise
        if parent:
            wanted = str(p.get("change", ""))

            def settle(new: dict) -> str:
                new["name"] = parent["plan"].get("name") or new["name"]
                _keep_unasked(new, parent, wanted)
                return scope_to_fixes(new, parent, wanted,
                                      smithy_verify.parent_failing(results, int(p["parent_id"])) or set())

            scoped = settle(plan)
            # a plan that changes nothing, or says "same" for a file its own words change: asked once more, then stopped
            # plainly (task 80)
            odd = plan_contradictions(plan, parent, wanted)
            if odd or plan_changes_nothing(plan, wanted):
                why = "; ".join([f"{f['path']} is marked \"same\", but its purpose says: {f['purpose'][:160]}" for f in odd]
                                or ["no file changes, but the request asks for changes"])
                steps.info("The plan doesn't fit the request (%s); asking again.", why)
                again = ctx.chat(msgs + [{"role": "assistant", "content": answer},
                                         {"role": "user", "content": f"That plan doesn't fit the request: {why}. Every "
                                          "file this change needs is \"changed\" or \"new\"; only the rest are \"same\". "
                                          "Reply with only the corrected ```json block (name and files)."}], 3000)
                (results / f"{job_id:05d}-plan-asked-again.txt").write_text(      # kept: what the model itself planned
                    answer + "\n\n--- asked again: " + why + " ---\n\n" + again, encoding="utf-8")
                try:
                    _, _, other = parse_plan(re.sub(r"```[\s\S]*?(?:```|$)", "", answer) + "\n\n" + again, max_files)
                    scoped, plan = settle(other), other
                except ValueError:
                    steps.info("The corrected plan couldn't be read; the first one is used.")
                for f in plan_contradictions(plan, parent, wanted):     # its own words decide
                    f["change"] = "changed"
                if plan_changes_nothing(plan, wanted):
                    locked = request_lock(wanted, plan["files"], {f["path"] for f in parent["plan"]["files"]})[1]
                    raise ValueError("the plan changes no file, though the request asks for changes; it was asked twice. "
                                     + ("The request was read as keeping every file as it is, so nothing could change."
                                        if locked >= {f["path"] for f in plan["files"] if f.get("change") == "same"}
                                        else "Nothing was written.") + f" ({why})")
            if scoped:
                steps.info("%s", scoped)
                desc += "\n\n**Files to change:** " + scoped
            if plan.get("kept_unplanned"):
                steps.info("The plan left out %s; nothing asks for %s to go, so %s kept as %s.",
                           ", ".join(plan["kept_unplanned"]), "them" if len(plan["kept_unplanned"]) > 1 else "it",
                           "they're" if len(plan["kept_unplanned"]) > 1 else "it's",
                           "they were" if len(plan["kept_unplanned"]) > 1 else "it was")
        plan_path.write_text(json.dumps({"summary": summary, "desc": desc, "plan": plan}, indent=2), encoding="utf-8")
        steps.info("Plan ready: %d file%s: %s, and the README.", len(plan["files"]), "" if len(plan["files"]) == 1 else "s",
                   ", ".join(f["path"] for f in plan["files"]))
    # folders and run-time files out of the plan, a saved one too (a task carried on keeps its plan)
    plan["files"], left_out = not_build_files(plan["files"])
    # a request folder's given files are copied in, never written (change A)
    plan["files"], given_planned = smithy_given.drop_from_plan(plan["files"], p)
    left_out += [f"{r} ({'a given file: copied in as it is' if r in smithy_given.given(p) else 'made in the Sandbox by its generator'})"
                 for r in given_planned]
    if left_out:
        steps.info("Left out of the plan (not files of the build): %s.", "; ".join(left_out))
        if "**Left out (not files of the build):**" not in desc:
            desc += "\n\n**Left out (not files of the build):** " + "; ".join(left_out)
        plan_path.write_text(json.dumps({"summary": summary, "desc": desc, "plan": plan}, indent=2), encoding="utf-8")
    if not plan["files"]:
        raise ValueError("the plan has no files of the build left (" + "; ".join(left_out) + ")")
    smithy_sandbox.ABOUT.set(project_words(plan.get("name") or p.get("project") or ""))
    _set_own_limit(ctx, job_id, plan, p, budget, parent)     # set again after a pause: begin_task clears it
    # the strategic self-checks' yardstick: where the program is heading, not just this task
    _course_yardstick(ctx, job_id, p, plan, parent, results)
    version = int(p.get("version", 1))
    name = plan["name"] or slug(p["request"])
    folder = results / (f"{job_id:05d}-{name}" + (f"-v{version}" if version > 1 else ""))
    folder.mkdir(parents=True, exist_ok=True)

    # 2. each file in turn, with the plan and the files so far as context
    written: dict[str, str] = {}
    # A. a request folder's given files: copied in first, checked against their hashes, and locked
    given_texts = smithy_given.place(folder, p) if smithy_given.given(p) else {}
    if given_texts:
        written.update(given_texts)
        p.setdefault("_given_back", [])
        steps.info("Copied in %d given file%s (locked): %s.", len(given_texts), "" if len(given_texts) == 1 else "s",
                   ", ".join(sorted(given_texts)))
        # B, F. a long given data or code file reaches the model by its shape only, in every step of this task
        views = smithy_given.shown(p, given_texts)
        if views:
            steps.info("Shown by shape: %s.", ", ".join(f"{r} ({len(given_texts[r].splitlines())} lines)"
                                                         for r in sorted(views)))
        _chat = ctx.chat
        ctx.chat = lambda msgs, max_tokens, _c=_chat: _c(smithy_given.shaped_messages(msgs, p, given_texts, views),
                                                         max_tokens)
    refused_files: list[str] = []
    cut_files: list[str] = []
    edit_notes: list[str] = []
    # an earlier file this long is changed by edits, not written again (0 turns it off)
    edit_min = int(ctx.cfg.get("edit_min_chars", 4000)) or 10 ** 9
    # A. a version with many numbered changes is built a few at a time (all at once, most are missed). The long
    # files that are edited start as the earlier version; the stages edit them.
    stage_size = max(1, int(ctx.cfg.get("build_stage_items", 3)))
    all_items = numbered_items(p.get("change", "")) if parent else {}
    staged = [f["path"] for f in plan["files"]
              if len(all_items) > stage_size and not plan.get("fixes") and f.get("change") != "same"
              and (parent["folder"] / f["path"]).exists()
              and len(inside(parent["folder"], f["path"]).read_text(encoding="utf-8", errors="replace")) >= edit_min]
    n = len(plan["files"])
    # the earlier version's Python files: what a build edit may not take away is looked for there too, since the
    # tests are written after the code (task 69)
    prev_py = {f["path"]: inside(parent["folder"], f["path"]).read_text(encoding="utf-8", errors="replace")
               for f in plan["files"] if parent and f["path"].lower().endswith(".py")
               and (parent["folder"] / f["path"]).is_file()}
    for i, f in enumerate(plan["files"]):
        rel = f["path"]
        target = inside(folder, rel)
        old_path = inside(parent["folder"], rel) if parent and (parent["folder"] / rel).exists() else None
        if target.is_dir():                                           # never a folder written as a file
            refused_files.append(f"{rel} (a folder)")
            continue
        if target.exists():                                           # done before a pause
            kept = target.read_text(encoding="utf-8", errors="replace")
            if len(kept.strip()) >= 40 or rel.lower().endswith(".md"):
                written[rel] = kept
                continue
            target.unlink()                                           # (nearly) empty: written again
        target.parent.mkdir(parents=True, exist_ok=True)
        if f.get("change") in ("same", "check") and old_path is not None:
            steps.info("%s %s: copied.", rel, "stays the same" if f.get("change") == "same" else "is checked as it is")
            shutil.copyfile(old_path, target)
            written[rel] = target.read_text(encoding="utf-8", errors="replace")
            continue
        if rel in staged or plan.get("fixes") and old_path is not None:       # the stages, or the fixes, change it
            shutil.copyfile(old_path, target)
            written[rel] = target.read_text(encoding="utf-8", errors="replace")
            continue
        if rel == REQUEST_TESTS and old_path is not None:   # its own guarded correction step changes it, nothing else
            steps.info("%s keeps its tests: copied (only its own guarded step corrects them).", rel)
            shutil.copyfile(old_path, target)
            written[rel] = target.read_text(encoding="utf-8", errors="replace")
            continue
        span = 0.40 if staged else 0.80
        ctx.step(0.10 + span * i / n, 0.10 + span * (i + 1) / n)
        old = old_path.read_text(encoding="utf-8", errors="replace") if old_path else None
        if old is not None and len(old) >= edit_min:
            body, note = smithy_write._edit_file(ctx, job_id, _edit_messages(p, desc, plan, rel, written, old), rel,
                                                 old, others=written, callers={**prev_py, **written})
            if body == old and "no edits sent" in note:      # asked once more when the request names it (task 81)
                asked = [t for t in all_items.values() if _names(t, [{"path": rel}], stems=True)] \
                    if f.get("change") == "changed" and not smithy_langs.is_test(rel) else []
                if asked:
                    steps.info("%s: no edits came back, though the request changes it; asking once more.", rel)
                    body, note = smithy_write._edit_file(ctx, job_id, _edit_messages(
                        p, desc, plan, rel, written, old) + [
                        {"role": "user", "content": f"You sent no edits for {rel}, but the request changes this file:\n\n"
                         + "\n\n".join(asked[:3]) + "\n\nCompare each sentence of it with the code above and send the edits "
                         "it needs."}], rel, old, others=written, callers={**prev_py, **written})
                    if body == old:
                        note = (f"`{rel}`: no edits came back, asked twice, though the request changes it; kept as it was "
                                "and left for the checks")
            # the same guards as a fix round (task 73)
            why = (test_edit_refused(rel, old, body, p.get("change", "")) if smithy_langs.is_test(rel)
                   else added_invisible(rel, old, body) or bypasses_flag(rel, old, body))
            if why:
                steps.info("%s: the edit wasn't kept (%s); left for the checks.", rel, why)
                body, note = old, f"`{rel}`: its edit wasn't kept ({why}); left for the checks"
            edit_notes.append(note)
            target.write_text(body, encoding="utf-8")
            written[rel] = body
            continue
        msgs = _file_messages(p, desc, plan, rel, written, budget, old)
        steps.info("Writing %s (file %d of %d).", rel, i + 1, n)
        text = ctx.chat(msgs, WRITE_ROOM)
        # a reply cut off part way (a code block opened but never closed: the model or the provider
        # hit its length limit): ask it to carry on where it stopped, a few times
        for _ in range(4):
            if rel.lower().endswith(".md") or text.count("```") % 2 == 0:
                break
            # cut back to the last whole line first: models resume at the next line, so a line cut
            # in the middle would lose its end. Then name that line, so it carries on from just after it.
            if "\n" in text and not text.endswith("\n"):
                text = text[:text.rindex("\n") + 1]
            last = next((l for l in reversed(text.split("\n")) if l.strip()), "")
            steps.info("%s was cut off part way; asking it to carry on.", rel)
            more = ctx.chat(msgs + [{"role": "assistant", "content": text},
                                    {"role": "user", "content": "That was cut off. The last complete line was:\n"
                                     + last + "\nContinue with the line right after it. Don't start the file over: "
                                     "no repeating, no explanation, and close the code block when the file is "
                                     "done."}], 6000)                   # room for models that think first
            text = _join_continued(text, more)
        if not rel.lower().endswith(".md") and text.count("```") % 2:   # still cut off: say so, don't hide it
            log.warning("build %d: %s is still cut off after 4 tries to continue", job_id, rel)
            steps.info("%s is still cut off after 4 tries; it's marked as needing finishing.", rel)
            cut_files.append(rel)
        body = _strip_outer_fence(text, rel.lower().endswith(".md"))
        if len(body.strip()) < 40:                      # an empty reply (task 49: academy_lesson.py, 2 bytes,
            steps.info("%s came back empty; asking again.", rel)   # saved as "written: 1 line")
            text = ctx.chat(msgs + [{"role": "assistant", "content": text or "(nothing)"},
                                    {"role": "user", "content": f"That reply had no code in it. Write the complete "
                                     f"file {rel} now, in one code block."}], 6000)
            body = _strip_outer_fence(text, rel.lower().endswith(".md"))
            if len(body.strip()) < 40:
                log.warning("build %d: %s left out (empty twice)", job_id, rel)
                steps.info("%s left out: it came back empty twice.", rel)
                refused_files.append(rel)
                continue
        if _refusal(body):                              # the model couldn't write it: leave it out, say so
            log.warning("build %d: %s left out (the model said it can't write it)", job_id, rel)
            steps.info("%s left out: the model said it can't write it.", rel)
            refused_files.append(rel)
            continue
        target.write_text(body, encoding="utf-8")
        written[rel] = body
        edit_notes.extend(filter(None, [smithy_write.fence_note(rel, text, body)]))
        nl = len(body.splitlines())
        steps.info("%s written: %d line%s.", rel, nl, "" if nl == 1 else "s")

    # 2b. the stages (A): a few numbered changes at a time, each stage checked (and fixed) before the
    # next starts. Kept after each stage, so a paused build carries on at the next one.
    stage_notes: list[str] = []
    if staged:
        stage_path = results / f"{job_id:05d}-stages.json"
        nums = sorted(all_items)
        chunks = [nums[k:k + stage_size] for k in range(0, len(nums), stage_size)]
        saved_stages = json.loads(stage_path.read_text(encoding="utf-8")) if stage_path.exists() else {}
        done_stages, stage_notes = int(saved_stages.get("done", 0)), list(saved_stages.get("notes", []))
        for s in range(done_stages, len(chunks)):
            ctx.step(0.50 + 0.36 * s / len(chunks), 0.50 + 0.36 * (s + 1) / len(chunks))
            part = {k: all_items[k] for k in chunks[s]}
            steps.info("Stage %d of %d: changes %s.", s + 1, len(chunks), ", ".join(map(str, chunks[s])))
            # only this stage's changes; the whole change still rules what a file may get (fix 11a)
            ps = {**p, "change": "\n\n".join(part.values()), "whole_change": whole_change(p)}
            for rel in _stage_files(staged, written, ps["change"]):
                body, note = smithy_write._edit_file(ctx, job_id, _edit_messages(
                    ps, desc, plan, rel, written, written[rel],
                    f"This is stage {s + 1} of {len(chunks)}: make only the changes above now (the others come in "
                    f"their own stages). If none of them belong in {rel}, send no edits", budget), rel, written[rel],
                    others=written, callers={**prev_py, **written})
                # a stage's own edit of a test file gets the guards the first writing and the fix rounds have, measured
                # against the earlier version's file for a file allowed only given lines (fix 11b, task 103)
                if body != written[rel] and smithy_langs.is_test(rel):
                    was = inside(parent["folder"], rel) if parent and (parent["folder"] / rel).is_file() else None
                    why = test_edit_refused(rel, written[rel], body, whole_change(p)) or (
                        test_rules_refused(rel, written[rel], body, whole_change(p),
                                           was.read_text(encoding="utf-8-sig", errors="replace")) if was else "")
                    if why:
                        steps.info("%s: the stage's edit wasn't kept (%s); left for the checks.", rel, why[:200])
                        body, note = written[rel], f"`{rel}`: its edit wasn't kept ({why}); left for the checks"
                if body != written[rel]:
                    inside(folder, rel).write_text(body, encoding="utf-8")
                    written[rel] = body
                stage_notes.append(f"stage {s + 1}: {note}")
            notes_s, _, left_s = _verify_build(ctx, job_id, ps, desc, plan, folder, written, budget, only=part,
                                               rounds=int(ctx.cfg.get("build_stage_rounds", 2)))
            stage_notes += stage_fix_notes(notes_s, s + 1, stage_notes)
            stage_notes.append(f"stage {s + 1} (changes {', '.join(map(str, chunks[s]))}): "
                               + ("checks clean" if not left_s else "not clean yet: " + "; ".join(left_s)))
            stage_path.write_text(json.dumps({"done": s + 1, "notes": stage_notes}, indent=2), encoding="utf-8")
        steps.info("All %d stages done; checking the whole version.", len(chunks))

    if plan.get("fixes"):                               # 2c. one lettered fix at a time, each in its own files
        ctx.step(0.50, 0.86)
        edit_notes += build_by_fix(ctx, job_id, p, desc, plan, folder, written, budget,
                                   results / f"{job_id:05d}-fixes.json")

    # 3. the checks: keep fixing until it checks clean (kept, so a paused build doesn't check again)
    check_path = results / f"{job_id:05d}-check.json"
    readme = inside(folder, "README.md")
    if check_path.exists() and readme.exists():
        saved_check = json.loads(check_path.read_text(encoding="utf-8"))
        check_notes, truth, left = saved_check["notes"], saved_check["truth"], saved_check["left"]
    else:
        ctx.step(0.86, 0.90)
        # out of cloud tokens during the checks and fixes: stop with the files kept, not this PC's model
        # (stop_at_cloud_limit, default on; task 68)
        with worker_shared.no_local_after_limit(bool(ctx.cfg.get("stop_at_cloud_limit", True))):
            check_notes, truth, left = _verify_build(ctx, job_id, p, desc, plan, folder, written, budget)
        check_path.write_text(json.dumps({"notes": check_notes, "truth": truth, "left": left}, indent=2),
                              encoding="utf-8")

    # 4. the README, last, told what's true
    # out of tokens here too: a plain list, never this PC's model (tasks 70, 71)
    with worker_shared.no_local_after_limit(bool(ctx.cfg.get("stop_at_cloud_limit", True))):
        old_path = parent["folder"] / "README.md" if parent else None
        if not readme.exists() and old_path is not None and old_path.is_file() \
                and request_keeps_readme(str(p.get("change") or "")):
            # the request keeps the README as it is: the earlier one, byte for byte, and no model (fix 9b)
            readme.write_bytes(old_path.read_bytes())
            edit_notes.append("`README.md`: kept exactly as it was, as the request says.")
            steps.info("The request keeps the README as it is; the earlier one is kept.")
        if not readme.exists() and old_path is not None and old_path.is_file() \
                and readme_changes_only(p, written, parent["folder"]):
            # every change asked is the README's and no other file changed: the earlier README, and only the changes
            # asked made to it below (step 5), not "describe this version" told they aren't done (task 109)
            readme.write_bytes(old_path.read_bytes())
            edit_notes.append("`README.md`: the earlier one, with only the README changes the request asks for made.")
            steps.info("Only README changes are asked: starting from the earlier README.")
        if not readme.exists():
            ctx.step(0.90, 0.95)
            old_readme = parent["readme"] if parent else ""
            text = None
            if len(old_readme) >= edit_min:
                # a new version: the earlier README edited, not written again (a rewrite can describe another program)
                try:
                    text, note = smithy_write._edit_file(ctx, job_id, _edit_messages(
                        p, desc, plan, "README.md", written, old_readme,
                        "Change README.md so it describes this version: what the change wanted alters, and anything "
                        "in it that the files written for this version show is wrong. Describe only what the files "
                        "really do" + (f".\n\nWhat's checked to be true now:\n{truth}\n\nThe README must agree with "
                                       "this" if truth else ""), cap=budget), "README.md", old_readme, none_ok=False)
                    edit_notes.append(note)
                except (BudgetOut, TooLongForLocal) as e:
                    log.info("build %d: README edits stopped by a limit (%s)", job_id, e)
                except ValueError as e:                     # no usable edits: write it whole, as before
                    log.info("build %d: README edits not usable (%s); writing it whole", job_id, e)
                    steps.info("No usable README edits came back; writing it whole instead.")
            if text is None:
                steps.info("Writing the README.")
                try:
                    asked = _readme_messages(p, desc, plan, written, truth)
                    text = ctx.chat(asked, 3000)
                    for _ in range(2):                    # cut off part way: carry on from the last whole line (task 81)
                        kept = text.rstrip()
                        if not md_cut_off(text, 3000) or "\n" not in kept:
                            break
                        kept = kept[:kept.rindex("\n") + 1]
                        steps.info("The README was cut off part way; asking it to carry on.")
                        more = ctx.chat(asked + [{"role": "assistant", "content": kept}, {"role": "user", "content":
                                        "That was cut off. Carry on from just after its last line, and repeat nothing. "
                                        "Plain markdown only."}], 3000)
                        if not more.strip():
                            break
                        text = kept + more.lstrip("\n")
                    if md_cut_off(text, 3000):
                        left = left + ["its README is cut off"]
                    text = _strip_outer_fence(text, True)
                except (BudgetOut, TooLongForLocal) as e:     # a limit: no model; the earlier README kept, or a plain one
                    why = limit_why(e)
                    left = left + [("the README wasn't updated for this version (" if old_readme.strip() else
                                    "the README is a plain list (") + why + ")"]
                    text = limit_readme(name.replace("-", " "), old_readme, [f["path"] for f in plan["files"]],
                                        deciding(left), why)
            readme.write_text(readme_truths(text, truth, folder, request_items(p)), encoding="utf-8")
        # 5. the request's README changes: first what code writes itself (task 112), then checked against the
        # README as written; what's missing gets one round of edits, then is checked again; anything still missing
        # is a note (one gate, base work step 1)
        r_items = readme_items(p)
        outs = p.get("_test_out") or {}
        r_hist = results / f"{job_id:05d}-history.jsonl"     # the check's reply is kept (task 122)
        if readme.exists():
            now = readme.read_text(encoding="utf-8", errors="replace")
            fixed, notes = readme_by_code(now, r_items, outs)
            if fixed != now:
                readme.write_text(fixed, encoding="utf-8")
                edit_notes += notes
        if r_items:
            now = readme.read_text(encoding="utf-8", errors="replace")
            try:
                all_items = request_items(p)
                r_ticks = mark_untrue(readme_check(ctx, r_items, now, outs, r_hist), r_items,
                                      untrue_not_done(now, truth, all_items))
                missing = {n: why for n, (s, why) in r_ticks.items() if s != "DONE"}
                if missing:
                    steps.info("README changes not made yet: %s; one round of edits for them.",
                               ", ".join(map(str, missing)))
                    body, note = smithy_write._edit_file(ctx, job_id, _edit_messages(
                        p, desc, plan, "README.md", written, now,
                        "Make these README changes the request asks for, which aren't in README.md yet:\n"
                        + "\n".join(f"- change {n}: {why}" for n, why in missing.items())
                        + "\n\nThe changes, as asked:\n\n" + "\n\n".join(r_items[n] for n in missing)
                        + "\n\nStart each FIND with a whole line of README.md's own text (a heading or a sentence), never "
                          "a ``` fence, a table border or a one-word line: a FIND that short is refused. To add a new "
                          "section, FIND the heading it goes after (or the last line of that section) and REPLACE it "
                          "with that same text followed by the new section", cap=budget), "README.md", now)
                    edit_notes.append(note)
                    if body != now:
                        body = readme_truths(body, truth, folder, all_items)    # its top line, as true as the body
                        body = readme_by_code(body, r_items, outs)[0]
                        readme.write_text(body, encoding="utf-8")
                        r_ticks = mark_untrue(readme_check(ctx, r_items, body, outs, r_hist), r_items,
                                              untrue_not_done(body, truth, all_items))
            except (BudgetOut, TooLongForLocal) as e:
                r_ticks = {}
                left = left + [NOTED + "the README changes weren't checked (" + str(e).split(";")[0] + ")"]
            if r_ticks:
                bad = [n for n, (s, _) in r_ticks.items() if s != "DONE"]
                check_notes = check_notes + [
                    "**README changes asked:** " + "; ".join(f"{n}: {s}" + (f" - {why}" if why else "")
                                                           for n, (s, why) in r_ticks.items())]
                if bad:                               # read from the request's words: noted, never deciding
                    left = left + [f"{NOTED}README change{'s' if len(bad) != 1 else ''} {', '.join(map(str, bad))} "
                                   "not done"]
    # 5b. the README read (code repairs what it can, exactly) and its examples tried in the Sandbox: notes in the
    # report only, never a test result and never part of the gate
    if readme.exists():
        check_notes = check_notes + smithy_readmecheck.check(
            job_id, folder, ctx.cfg, SMITHY.results_dir, str(p.get("request", "")) + "\n" + str(p.get("change", "")),
            parent["readme"] if parent else "",
            keep="README.md" in given_texts or request_keeps_readme(str(p.get("change") or "")))
    # 6. a test that reads README.md could only fail in the checks' Sandbox runs: the README is written last
    # (task 88). One more run of the files as they are now, no model
    if reads_readme(written) and ctx.cfg.get("sandbox_tests") and readme.exists():
        steps.info("A test reads README.md: running the tests once more in the Sandbox, now that it's written.")
        runs = [e for e in smithy_diagnose.read(results / f"{job_id:05d}-history.jsonl") if e.get("kind") == "sandbox"]
        p.get("_given_back", []).extend(smithy_given.put_back(folder, p, written) if given_texts else [])
        now_files = dict(written, **{"README.md": readme.read_text(encoding="utf-8", errors="replace")})
        sb = smithy_sandbox.run_tests(job_id, folder, sandbox_files([r for r in written if not r.lower().endswith(".md")],
                                                                    now_files), ctx.cfg, SMITHY.results_dir, None, 0,
                                                                    **smithy_given.generated_kw(p))
        earlier = (smithy_verify._parent_build(int(p["parent_id"])) or {}).get("folder") if p.get("parent_id") else None
        skips_as_failures(sb, Path(earlier) if earlier else None, p.get("request", "") + "\n" + p.get("change", ""))
        # this build's test names, written as they are (fix 9h, task 95)
        smithy_diagnose.know_tests(smithy_diagnose._TESTS | {n for r, b in written.items() if _is_test(r)
                                                             for n in _func_nodes(b)})
        if sb["status"] in ("passed", "failed", "timeout"):
            smithy_diagnose.record(results / f"{job_id:05d}-history.jsonl", "sandbox", status=sb["status"],
                                   failing=sorted(failing_names(sb)), after_readme=True)
        # no run of its own before: compare with the earlier version's last run (fix 9h, task 95)
        before_from, before = "", set(runs[-1].get("failing") or []) if runs else set()
        if not runs and p.get("parent_id"):
            base = tested_version(results, int(p["parent_id"]))
            got = smithy_verify.parent_failing(results, base)
            if got is not None:
                before, before_from = got, f"task {base}'s last run"
        note, left = after_readme(sb, before, left, before_from)
        check_notes = ran_after_readme(check_notes, sb) + [note]
    check_notes = _final_tokens(job_id, check_notes)    # the README and its check were the last model calls
    if given_texts:                                   # A: the draft ends with every given file as it was given
        p["_given_back"].extend(smithy_given.put_back(folder, p, written))
        check_notes = check_notes + smithy_given.result_lines(p, p["_given_back"])
    check_notes = check_notes + smithy_given.generated_lines(folder, p)      # C2: the files the Sandbox made

    files = sorted(written) + ["README.md"]
    if cut_files or refused_files:                    # incomplete files count against "checks clean" too
        left = left + [f"{len(cut_files) + len(refused_files)} file(s) cut off or left out"]
    if p.get("repaired"):
        n = int(p["repaired"])
        desc += (f"\n\n**Request repaired:** {n} lost backslash{'es' if n != 1 else ''} put back (a control "
                 "character where a path had \\a, \\b, \\f or \\v); the rest of the request was used as written.")
    if edit_notes:
        desc += "\n\n**Edited, not rewritten:**\n" + "\n".join(f"- {n}" for n in edit_notes)
    if stage_notes:
        desc += "\n\n**Built in stages:**\n" + "\n".join(f"- {n}" for n in stage_notes)
    if check_notes:
        desc += "\n\n**Checks:**\n" + "\n".join(f"- {n}" for n in check_notes)
    if cut_files:
        desc += "\n\n**Cut off (incomplete, needs finishing):** " + ", ".join(f"`{r}`" for r in cut_files)
    if refused_files:
        desc += "\n\n**Left out (the model said it couldn't write them):** " + ", ".join(f"`{r}`" for r in refused_files)
    what = "Joomla override" if p.get("joomla") else "project"
    called = f"{'version ' + str(version) + ' of ' if version > 1 else ''}the {what} called {name.replace('-', ' ')}"
    gate, seen = deciding(left), noted(left)          # one gate: only `gate` keeps it NOT COMPLETE
    look = (f" The checks noted {len(seen)} thing{'s' if len(seen) != 1 else ''} to look at in review (they read the "
            "request's words, so they don't decide).") if seen else ""
    if gate:                                          # never passed as complete until it checks clean
        spoken = (f"{called[:1].upper()}{called[1:]} is NOT complete: it doesn't check clean yet ("
                  f"{'; '.join(gate)}). The draft is in its own folder in The Smithy's drafts. "
                  "Nothing has been installed or run." + look)
    else:
        spoken = (f"I built {called}: {len(files)} files, in its own folder in The Smithy's drafts, and it checks "
                  "clean. Nothing has been installed or run." + look + " " + plain_summary(summary, 2))
    written["README.md"] = readme.read_text(encoding="utf-8", errors="replace")
    listing = "\n".join(f"- `{rel}` ({len(written[rel].splitlines())} lines)" for rel in files)
    full = ((f"**{NOT_COMPLETE}:** {'; '.join(gate)}. Details under Checks.\n\n" if gate else "")
            + (f"**Noted by the checks (they read the request's words; they don't decide):** {'; '.join(seen)}. "
               "Look at these in review.\n\n" if seen else "")
            + f"**Folder:** `{folder}`\n\n{desc}\n\n### Files\n\n{listing}\n\n"
            "Copy what you want into place yourself; nothing here has been installed, run or applied.")
    return spoken, full, folder


# ---------------------------------------------------------------- params for builds
def _check_build(p, joomla: bool = False):
    out = {"request": _text(p, "request", "what to build", 3)} | _repaired(p, "request")
    if joomla:
        out["joomla"] = True
    if p.get("path"):                                        # a file to base it on (optional)
        out["path"] = _file(p)
    if p.get("no_ask"):                                      # build straight away, no plan to answer first
        out["no_ask"] = True
    # a plan's links, kept: the worker checks every task's params again before it runs (tasks 44-46)
    for key in ("plan_task", "proposal_of"):
        if p.get(key):
            out[key] = int(p[key])
    if p.get("answer"):
        out["answer"] = str(p["answer"])[:4000]
    out.update(smithy_given.checked(p, SMITHY.results_dir))     # a request folder's locked files (change A)
    return out


def stage_fix_notes(notes: list[str], stage: int, said: list[str]) -> list[str]:
    """What a stage's fix rounds did to files (the "`file`: ..." notes of its checks), for the result's stage lines;
    none already said (task 92)."""
    have = {s.split(": ", 1)[-1] for s in said}
    out = []
    for n in notes:
        if n.startswith("`") and n not in have and n not in out:
            out.append(n)
    return [f"stage {stage}, its fix rounds: {n}" for n in out]


def project_words(name: str) -> str:
    """A plan's name in plain words: "academy-lessons" is "academy lessons"."""
    return " ".join(re.sub(r"[^A-Za-z0-9]+", " ", str(name or "")).split()).lower()


def _plan_name(job_id: int) -> str:
    try:
        return str(json.loads((SMITHY.results_dir / f"{job_id:05d}-plan.json").read_text(encoding="utf-8"))
                   ["plan"].get("name") or "")
    except (OSError, ValueError, KeyError, AttributeError):
        return ""


def _subject_of(parent) -> str:
    """What a task is, for the titles of its new versions: the root build's own title ("the build: academy error
    test runner"), kept from version to version ("version 6 of Smithy task 63" means nothing a day later)."""
    pp = json.loads(parent["params"] or "{}")
    if pp.get("subject"):
        return str(pp["subject"])
    jt = REGISTRY.get(parent["type"])
    try:
        title = str(parent["title"] or (jt.title(pp) if jt else ""))
    except (KeyError, TypeError, ValueError, AttributeError):
        return ""
    return re.sub(r"^the (?:revised )?plan for ", "", title)       # it's the build that went ahead, not the plan


def _check_followup_any(p):
    """A follow-up question, or on a build, a new version of it."""
    out = _check_followup(p)
    parent = SMITHY.get(out["parent_id"])
    if load_proposal(out["parent_id"]) is not None and not parent["artifact"]:   # a plan, not a build yet
        raise ValueError(f"task {out['parent_id']} is a plan waiting for your answer: reply to it instead "
                         f"(smithy.py reply {out['parent_id']} yes, no, or your answers)")
    if parent["type"] in ("build", "joomla") or "change" in json.loads(parent["params"] or "{}"):
        pp = json.loads(parent["params"] or "{}")
        subject = _subject_of(parent)
        project = project_words(pp.get("project") or _plan_name(out["parent_id"]))
        out = {"parent_id": out["parent_id"], "change": out["question"], "version": int(pp.get("version", 1)) + 1,
               "question": out["question"]} | {k: out[k] for k in ("repaired",) if k in out}
        if subject and not subject.lower().startswith("version "):
            out["subject"] = subject
        if project:
            out["project"] = project
    return out


def _run_followup(ctx, p):
    if "change" in p:                                        # a new version of a build
        return run_build(ctx, p)
    steps.info("Writing the answer.")
    summary, full = split_result(ctx.chat(_followup_messages(p), 1000))
    return summary, full, None


def _with_base_file(build):
    """A build that also gets a file to base it on (an existing layout to override)."""
    def run(ctx, p):
        if p.get("path"):
            p = {**p, "request_given": p["request"], "request": p["request"] + "\n\nBase it on this existing file (don't change the original):\n"
                 + _code_block(p["path"])}
        return build(ctx, p)
    return run


def _proposes(p) -> bool:
    try:
        cfg = worker_shared.load_json(Path(__file__).with_name("smithy.json"))
    except Exception:
        cfg = {}
    return ask_first(cfg, p)


def _title_build(p):
    every = re.sub(r"^(?:me\s+)?(?:a|an|the)\s+", "", p["request"].strip(), flags=re.I).split()
    words = every[:7]
    # "...tool called" is no title: the name after it comes too (task 51)
    if len(every) > len(words) and words[-1].lower() in ("called", "named", "titled"):
        words.append(every[len(words)].strip("`'\"“”‘’,.;:"))
    while len(words) > 2 and words[-1].lower().strip(",.") in _SMALL_WORDS:   # don't end on "the"
        words.pop()
    what = ("the Joomla task: " if p.get("joomla") else "the build: ") + " ".join(words).rstrip(",.;:")
    if p.get("proposal_of"):
        return "the revised plan for " + what
    return ("the plan for " + what) if _proposes(p) else what


_SMALL_WORDS = {"a", "an", "the", "and", "or", "of", "in", "on", "to", "for", "that", "which", "with", "my", "your",
                "it", "its", "is", "are", "from", "by", "at", "as"}


_WEAK = re.compile(r"(?i)this PC|20b|flash|8b|3b|mini|small")


def see_me_text(job_id: int, minutes: float, on: str) -> str:
    """The "See me" check-in on a long build, in plain words: how long, where the tests stand against the best so
    far this run, the model it's on, and whether it's getting better, holding or going backwards (task 58)."""
    events = smithy_diagnose.read(SMITHY.results_dir / f"{job_id:05d}-history.jsonl")
    start = max((i for i, e in enumerate(events) if e.get("kind") == "run"), default=-1)
    runs = [e for e in events[start + 1:] if e.get("kind") == "sandbox"]
    head = f"Task {job_id} has been running {minutes:.0f} minutes, now on {on}."
    if not runs:
        return head + " No test run yet."
    sets = [set(e.get("failing") or []) if e.get("status") != "passed" else set() for e in runs]
    fails = [len(s) for s in sets]
    best = min(fails)
    b = fails.index(best)
    best_at = time.strftime("%I:%M %p", time.localtime(runs[b].get("ts", 0))).lstrip("0")
    now = fails[-1]
    broke = sorted(sets[-1] - sets[b])               # failing now, though they passed in the best run
    where = "all tests pass" if now == 0 else f"{now} failing test{'s' if now != 1 else ''}"
    if now > best or broke:
        trend = (f"Going backwards: the best this run was {best or 'none'} failing, at {best_at}"
                 + (f", and {', '.join(broke[:3])} passed then" if broke else "") + ". "
                 + ("It's on a weaker model now; stopping it until the stronger ones are back may be best."
                    if _WEAK.search(on) else "Worth a look."))
    elif len(fails) > 1 and now < fails[-2]:
        trend = "Getting better."
    else:
        trend = "Holding steady."
    return f"{head} Last test run: {where}. {trend}"


REGISTRY: dict[str, JobType] = {
    "review": JobType("review", "Review a code file for bugs and risks.", "code",
                      _review, lambda p: {"path": _file(p)},
                      lambda p: f"your {Path(p['path']).name} review", max_tokens=1500, coding=True),
    "fix": JobType("fix", "Draft a fix for a code file, as a diff (never applied).", "code",
                   _fix, lambda p: {"path": _file(p), "request": _text(p, "request", "what to fix")},
                   lambda p: f"the fix for {Path(p['path']).name}", max_tokens=1500, artifact="diff", coding=True,
                   run=_run_fix),                     # the diff is checked to apply (git apply --check), never applied
    "script": JobType("script", "Write a script (saved as a draft, never run).", "code",
                      _script, lambda p: {"request": _text(p, "request", "what the script should do", 3)},
                      lambda p: "the script you asked for", max_tokens=1500, artifact="script", coding=True,
                      run=_run_script),               # parsed until it checks clean, never run
    "joomla": JobType("joomla", "A Joomla / YOOtheme override or CSS, in its own folder.", "code",
                      None, lambda p: _check_build(p, joomla=True), _title_build,
                      max_tokens=3000, run=_with_base_file(run_build), minutes_key="max_build_minutes", coding=True,
                      see_me=lambda j, m, on: see_me_text(j, m, on)),
    "build": JobType("build", "Build a project from scratch: plan, files, README (never run).", "code",
                     None, _check_build, _title_build,
                     max_tokens=3000, run=_with_base_file(run_build), minutes_key="max_build_minutes", coding=True,
                     see_me=lambda j, m, on: see_me_text(j, m, on)),
    "followup": JobType("followup", "A follow-up question; on a build, a new version of it.", "code",
                        None, _check_followup_any,
                        lambda p: (f"version {p['version']} of {p.get('subject') or 'Smithy task ' + str(p['parent_id'])}" if "change" in p
                                   else f"the answer about Smithy task {p['parent_id']}"),
                        max_tokens=1000, run=_run_followup, minutes_key="max_build_minutes", coding=True,
                        see_me=lambda j, m, on: see_me_text(j, m, on)),
}
if smithy_check is not None:                     # not in the shared copy of Othos
    REGISTRY["check"] = JobType(
        "check", "Study a program with REA/Ghidra: FEATURES, SPECS and AGENT for a clean-room rebuild.",
        "code", None, smithy_check.check_params, lambda p: f"the check of {Path(p['path']).name}",
        max_tokens=1500, run=smithy_check.run_check, minutes_key="max_check_minutes", coding=True)
