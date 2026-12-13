"""Move secret-looking settings out of .env into the keys saved with Windows' protection (env_import.py).

    python env_import.py                    dry run: names and what would happen, nothing changes
    python env_import.py --apply NAME ...   move these names
    python env_import.py --apply-all        move every name the dry run says "would move"
    python env_import.py --present          every name set in .env or saved (names only; for doctor.ps1)

Close Othos first. For each name: the key is saved (worker_keys.py, %LOCALAPPDATA%\\Othos\\keys.dat), read back and
compared, and only then is its line taken out of .env (a side file swapped in; every other line, comment and line ending is
kept byte for byte). A name that doesn't read back stays in .env. No copy of the keys is made anywhere: a copy would be
the leak this removes. Only the last 4 characters of a key are ever shown. othos_common.load_env() then finds the saved
keys, saved first, so nothing else needs to change.
"""
from __future__ import annotations

import os
import re
import secrets
import sys
from pathlib import Path

import env_audit
import worker_keys

HERE = Path(__file__).resolve().parent
# names other code reads straight out of the .env file (not through load_env), so they must stay there for now
KEEP = {"WP_APP_PASSWORD": "site_wordpress.py (a site-work file) reads .env by itself; it moves once that file reads the saved keys"}
_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_.-]*)\s*=(.*)$")


def _clean(value: str) -> str:
    """The value as worker_keys.set_key will keep it."""
    return value.strip().strip('"').strip("'")


def _scan(text: str) -> tuple[list[str], dict[str, list[int]], set[str]]:
    """(lines, {name: [line numbers]}, names whose value runs over several lines)."""
    lines = text.splitlines(keepends=True)
    where: dict[str, list[int]] = {}
    multi: set[str] = set()
    i = 0
    while i < len(lines):
        m = _LINE.match(lines[i].lstrip("﻿"))
        if m:
            name, rest = m.group(1), m.group(2).strip()
            where.setdefault(name, []).append(i)
            if rest[:1] in ('"', "'") and rest.count(rest[0]) < 2:        # a quote opened and not closed on this line
                multi.add(name)
                q = rest[0]
                while i + 1 < len(lines):                                  # skip the continuation lines
                    i += 1
                    where[name].append(i)
                    if q in lines[i]:
                        break
        i += 1
    return lines, where, multi


def make_plan(env_path: Path, saved: dict[str, str] | None = None) -> list[dict]:
    """[{name, action: 'move'|'keep', why, last4}] for every secret-looking name that has a real value."""
    from dotenv import dotenv_values
    env_path = Path(env_path)
    saved = worker_keys.saved() if saved is None else saved
    values = dotenv_values(env_path) if env_path.exists() else {}
    _, _, multi = _scan(env_path.read_bytes().decode("utf-8", "replace")) if env_path.exists() else ([], {}, set())
    rows = []
    for name in env_audit.secret_names(env_path):
        v = _clean(values.get(name) or "")
        row = {"name": name, "action": "move", "why": "", "last4": worker_keys.last4(v)}
        if name in KEEP:
            row.update(action="keep", why=KEEP[name])
        elif name in multi:
            row.update(action="keep", why="its value runs over several lines; move it by hand")
        elif not v or any(c.isspace() for c in v) or len(v) > 500:
            row.update(action="keep", why="the store takes a key with no spaces and under 500 characters")
        elif name in saved and saved[name] != v:
            row.update(action="keep", why="a different key is already saved under this name (the saved one is used); "
                                           "delete the .env line by hand if it is the old one")
        elif name in saved:
            row["why"] = "already saved, same key: only the .env line goes"
        rows.append(row)
    return rows


def apply(env_path: Path, names: list[str]) -> tuple[list[str], list[str]]:
    """Move these names. Returns (moved, failed); a failed name keeps its .env line."""
    from dotenv import dotenv_values
    env_path = Path(env_path)
    original = env_path.read_bytes()
    values = dotenv_values(env_path)
    todo = {r["name"] for r in make_plan(env_path) if r["action"] == "move" and r["name"] in names}
    moved, failed = [], []
    for name in sorted(todo):
        v = _clean(values[name] or "")
        try:
            if worker_keys.saved().get(name) != v:
                worker_keys.set_key(name, v)
            ok = worker_keys.saved().get(name) == v                       # read back and compare
        except Exception:
            ok = False
        (moved if ok else failed).append(name)
    if moved:
        text = original.decode("utf-8")
        lines, where, _ = _scan(text)
        drop = {i for n in moved for i in where.get(n, [])}
        new = "".join(line for i, line in enumerate(lines) if i not in drop).encode("utf-8")
        tmp = env_path.with_name(f"{env_path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        try:
            tmp.write_bytes(new)
            os.replace(tmp, env_path)
        finally:
            tmp.unlink(missing_ok=True)
        after = dotenv_values(env_path)
        good = (all(n not in after for n in moved)
                and all(after.get(k) == v for k, v in values.items() if k not in moved))
        if not good:                                                      # never leave a file that lost anything else
            env_path.write_bytes(original)
            return [], sorted(todo)
    return moved, failed


def main(argv: list[str] | None = None, env_path: Path | str | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    env = Path(env_path) if env_path else HERE / ".env"
    if "--present" in args:
        from dotenv import dotenv_values
        names = set(dotenv_values(env)) if env.exists() else set()
        names |= set(worker_keys.saved())
        print("\n".join(sorted(names)))
        return 0
    if not args:
        rows = make_plan(env)
        print(f"{env}  ->  {worker_keys.STORE}\nClose Othos before applying.\n")
        for r in rows:
            print(f"{'would move' if r['action'] == 'move' else 'kept':<11}{r['name']:<24}{r['last4']:<14}{r['why']}")
        print(f"\n{sum(r['action'] == 'move' for r in rows)} would move, {sum(r['action'] == 'keep' for r in rows)} kept."
              if rows else "no secret-looking setting in .env: nothing to move")
        return 0
    if args[0] not in ("--apply", "--apply-all"):
        print("usage: env_import.py | --apply NAME ... | --apply-all | --present")
        return 2
    rows = {r["name"]: r for r in make_plan(env)}
    if args[0] == "--apply-all":
        names = [n for n, r in rows.items() if r["action"] == "move"]
    else:
        names = args[1:]
        if not names:
            print("--apply needs at least one name (see the dry run), or use --apply-all")
            return 2
        for n in names:
            if n not in rows:
                print(f"{n}: not a secret-looking setting with a value in .env: left alone")
                return 2
            if rows[n]["action"] == "keep":
                print(f"{n}: stays in .env: {rows[n]['why']}")
                return 2
    moved, failed = apply(env, names) if names else ([], [])
    for n in moved:
        print(f"moved   {n}  {rows[n]['last4']}")
    for n in failed:
        print(f"FAILED  {n}: not saved or didn't read back; its .env line is untouched")
    if moved:
        print(f"\n{len(moved)} moved. Start Othos and make one call. A key that sat in .env in plain text for a while "
              "may be in old copies or backups: making a new one at its provider is the only cure for that.")
    elif not failed:
        print("nothing to move")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
