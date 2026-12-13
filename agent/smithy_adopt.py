"""Record a version built outside The Smithy as a Smithy task.

A build made by a trusted worker, not by The Smithy (first: the Academy's request on task 91). To make that build the
next version (the parent of the next request), it is recorded here as a follow-up task of the kept parent:
its own draft folder, plan and result file, like any version The Smithy made. No model is called and nothing is run.

It refuses unless the build is exactly the parent plus the listed files: every other file byte-for-byte the parent's,
no file of the parent missing, each listed file different from the parent (or new) with the hash given. Hashes are
git's blob hashes of the raw bytes (`git hash-object --no-filters`), at least 7 hex characters of each.

The new task is put in review, never kept: keeping it goes through SMITHY.decide with the owner's own words.

    smithy.py adopt PARENT_ID FOLDER --request FILE --by WHO --expect PATH=HASH [--expect PATH=HASH ...] [--log FILE]
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import time
from pathlib import Path

import smithy_jobs
import smithy_plan
from worker_queue import SMITHY, Queue

_SKIP_DIRS = {"__pycache__"}                     # made by running Python; never part of a version
_REFUSED_PARTS = re.compile(r"^(?:state|\.git|\.venv|\.env(?:\..*)?)$", re.IGNORECASE)
_HEX = re.compile(r"^[0-9a-f]{7,40}$")


def blob_hash(data: bytes) -> str:
    """git's blob hash of the raw bytes (what `git hash-object --no-filters` prints)."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _files(root: Path) -> dict[str, Path]:
    """Every file under root by its relative path with "/", leaving out __pycache__ folders."""
    out = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if any(part in _SKIP_DIRS for part in rel.parts) or not p.is_file():
            continue
        out[rel.as_posix()] = p
    return out


def parse_expect(items: list[str]) -> dict[str, str]:
    """PATH=HASH pairs; the path with "/", the hash lowercase hex of 7 to 40 characters. Raises ValueError."""
    out: dict[str, str] = {}
    for item in items:
        path, sep, h = str(item).rpartition("=")
        path, h = path.strip().replace("\\", "/"), h.strip().lower()
        if not sep or not path or not _HEX.match(h):
            raise ValueError(f"'{item}' isn't PATH=HASH (a hash of 7 to 40 hex characters)")
        if path in out:
            raise ValueError(f"{path} is listed twice")
        out[path] = h
    if not out:
        raise ValueError("no files listed: give each changed or new file as --expect PATH=HASH")
    return out


def compare(parent_dir: Path, source: Path, expect: dict[str, str]) -> dict[str, list[str]]:
    """What differs between the parent's folder and the build, checked against the list. Raises ValueError."""
    old, new = _files(parent_dir), _files(source)
    problems = []
    for rel in new:
        bad = [part for part in Path(rel).parts if _REFUSED_PARTS.match(part)]
        if bad:
            problems.append(f"{rel} is a private or run-time file ({bad[0]}); it can't be part of a version")
            continue
        try:
            smithy_plan.safe_rel(rel)
        except ValueError as e:
            problems.append(f"{rel}: {e}")
    missing = sorted(set(old) - set(new))
    if missing:
        problems.append("missing from the build (in the parent): " + ", ".join(missing))
    changed = sorted(r for r in set(old) & set(new) if old[r].read_bytes() != new[r].read_bytes())
    added = sorted(set(new) - set(old))
    for rel in changed + added:
        if rel not in expect:
            problems.append(f"{rel} differs from the parent but isn't listed")
    for rel, h in expect.items():
        if rel not in new:
            problems.append(f"{rel} is listed but isn't in the build")
        elif rel not in changed and rel not in added:
            problems.append(f"{rel} is listed but is the same as the parent's")
        elif not blob_hash(new[rel].read_bytes()).startswith(h):
            problems.append(f"{rel}: hash {blob_hash(new[rel].read_bytes())[:len(h)]}, not the {h} listed")
    if problems:
        raise ValueError("; ".join(problems))
    return {"changed": changed, "new": added, "same": sorted(set(old) & set(new) - set(changed))}


def adopt(parent_id: int, source, request_path, by: str, expect: dict[str, str], log_path=None,
          queue: Queue = SMITHY) -> str:
    """Record the build in SOURCE as the next version of kept task PARENT_ID. Returns what was done.
    Raises ValueError (nothing recorded) when anything doesn't hold."""
    by = " ".join(str(by or "").split())
    if not by:
        raise ValueError("say who built it (--by)")
    parent = queue.get(int(parent_id))
    if parent is None:
        raise ValueError(f"there is no Smithy task {parent_id}")
    if parent["status"] != "kept":
        raise ValueError(f"task {parent_id} is {parent['status']}, not kept: only a kept version can have a next one")
    if parent["type"] not in ("build", "joomla", "followup") or not parent["artifact"] \
            or not Path(parent["artifact"]).is_dir():
        raise ValueError(f"task {parent_id} has no build folder")
    plan_path = queue.results_dir / f"{parent['id']:05d}-plan.json"
    try:
        saved = json.loads(plan_path.read_text(encoding="utf-8"))
        plan = dict(saved["plan"])
    except (OSError, ValueError, KeyError, TypeError):
        raise ValueError(f"task {parent_id} has no saved plan ({plan_path.name})")
    parent_dir = Path(parent["artifact"]).resolve()
    source = Path(source).resolve()
    if not source.is_dir():
        raise ValueError(f"{source} isn't a folder")
    results = queue.results_dir.resolve()
    if source == parent_dir or source.is_relative_to(results):
        raise ValueError("the build must be a folder outside The Smithy's drafts (a copy someone worked on)")
    request_path = Path(request_path)
    if not request_path.is_file():
        raise ValueError(f"the request file {request_path} isn't there")
    request = request_path.read_text(encoding="utf-8", errors="replace")
    if not request.strip():
        raise ValueError("the request file is empty")
    if log_path is not None and not Path(log_path).is_file():
        raise ValueError(f"the log {log_path} isn't there")

    found = compare(parent_dir, source, expect)

    pp = json.loads(parent["params"] or "{}")
    params = {"parent_id": parent["id"], "change": request, "question": request,
              "version": int(pp.get("version", 1)) + 1,
              "adopted": {"by": by, "from": str(source), "request": str(request_path),
                          "request_hash": blob_hash(request_path.read_bytes()),
                          "log": str(log_path) if log_path else "",
                          "files": {r: blob_hash((source / r).read_bytes()) for r in found["changed"] + found["new"]}}}
    subject = smithy_jobs._subject_of(parent)
    if subject and not subject.lower().startswith("version "):
        params["subject"] = subject
    project = smithy_jobs.project_words(pp.get("project") or plan.get("name") or "")
    if project:
        params["project"] = project
    title = smithy_jobs.REGISTRY["followup"].title(params)
    model = f"none: built outside The Smithy by {by}"

    now = time.time()
    con = queue.connect()
    try:
        with con:                    # "failed" until every file is in place: never picked up or re-queued as work
            job_id = con.execute(
                "INSERT INTO jobs (type, params, status, requested_by, created, started, finished, title, parent_id, "
                "model, error) VALUES ('followup', ?, 'failed', 'cli', ?, ?, ?, ?, ?, ?, ?)",
                (json.dumps(params), now, now, now, title, parent["id"], model,
                 "being recorded (smithy.py adopt); not finished")).lastrowid
    finally:
        con.close()

    try:
        name = plan.get("name") or "build"
        folder = results / f"{job_id:05d}-{name}-v{params['version']}"
        if folder.exists():
            raise ValueError(f"{folder.name} is already there")
        shutil.copytree(source, folder, ignore=shutil.ignore_patterns(*_SKIP_DIRS))
        copied = _files(folder)
        if set(copied) != set(_files(source)) or any(
                copied[r].read_bytes() != (source / r).read_bytes() for r in copied):
            raise ValueError("the copy in the draft folder doesn't match the build")

        changes = {**{r: "changed" for r in found["changed"]}, **{r: "new" for r in found["new"]}}
        files = [{**f, "change": changes.get(str(f.get("path", "")).replace("\\", "/"), "same")}
                 for f in plan.get("files", [])]
        planned = {str(f.get("path", "")).replace("\\", "/") for f in files}
        files += [{"path": r, "purpose": "added by the outside build", "change": "new"}
                  for r in found["new"] if r not in planned]
        summary = f"Version {params['version']}, built outside The Smithy by {by}, recorded as task {job_id}."
        desc = (f"{summary} The Smithy called no model and ran nothing. Changed: "
                f"{', '.join(found['changed']) or 'none'}; new: {', '.join(found['new']) or 'none'}; "
                f"{len(found['same'])} files byte-for-byte task {parent['id']}'s.")
        (results / f"{job_id:05d}-plan.json").write_text(
            json.dumps({"summary": summary, "desc": desc, "plan": {**plan, "files": files}}, indent=2),
            encoding="utf-8")
        listed = "\n".join(f"- `{r}` ({changes[r]}): {params['adopted']['files'][r]}" for r in sorted(changes))
        report = (f"# Task {job_id}: {title}\n\n{summary}\n\n"
                  f"**Not built or checked by The Smithy.** No model was called, no build check or Sandbox test was run "
                  f"by The Smithy. What was checked and what wasn't is the builder's to say"
                  + (f": `{log_path}`" if log_path else "") + ", and the version's own `bugfixes\\` entry.\n\n"
                  f"**What The Smithy checked when recording it:** task {parent['id']} is kept; every file of the "
                  f"build except those below is byte-for-byte task {parent['id']}'s ({len(found['same'])} files); "
                  f"no file of task {parent['id']} is missing; each file below has the hash given (git blob hash of "
                  f"its raw bytes); the copy in the draft folder matches the build.\n\n"
                  f"**Files that differ from task {parent['id']}:**\n{listed}\n\n"
                  f"**Built from:** `{source}`\n\n**The request:** `{request_path}` "
                  f"(hash {params['adopted']['request_hash'][:12]})\n\n"
                  f"It waits in review: keeping it is the owner's word, as for any version.\n")
        result_path = results / f"{job_id:05d}-followup.md"
        result_path.write_text(report, encoding="utf-8")
    except Exception as e:
        queue._change("UPDATE jobs SET error=? WHERE id=?", (f"recording failed: {e}"[:500], job_id))
        raise ValueError(f"task {job_id} couldn't be recorded and is left failed: {e}") from e

    n = queue._change("UPDATE jobs SET status='review', finished=?, result_path=?, artifact=?, summary=?, error=NULL "
                      "WHERE id=? AND status='failed'",
                      (time.time(), str(result_path), str(folder), summary, job_id))
    if n != 1:
        raise ValueError(f"task {job_id} changed while it was being recorded; check it with smithy.py list")
    return (f"Recorded as Smithy task {job_id} ({title}), in review: {folder}\n"
            f"Changed: {', '.join(found['changed']) or 'none'}; new: {', '.join(found['new']) or 'none'}; "
            f"{len(found['same'])} files the same as task {parent['id']}. Report: {result_path}")


def cli(argv: list[str]) -> str:
    """smithy.py adopt PARENT_ID FOLDER --request FILE --by WHO --expect PATH=HASH ... [--log FILE]"""
    usage = ("usage: smithy.py adopt PARENT_ID FOLDER --request FILE --by WHO "
             "--expect PATH=HASH [--expect PATH=HASH ...] [--log FILE]")
    if len(argv) < 2 or not argv[0].isdigit():
        raise ValueError(usage)
    opts: dict[str, list[str]] = {"--request": [], "--by": [], "--expect": [], "--log": []}
    rest = argv[2:]
    while rest:
        key = rest.pop(0)
        if key not in opts or not rest:
            raise ValueError(usage)
        opts[key].append(rest.pop(0))
    if len(opts["--request"]) != 1 or len(opts["--by"]) != 1 or len(opts["--log"]) > 1:
        raise ValueError(usage)
    return adopt(int(argv[0]), argv[1], opts["--request"][0], opts["--by"][0], parse_expect(opts["--expect"]),
                 opts["--log"][0] if opts["--log"] else None)
