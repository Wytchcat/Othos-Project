"""The owner PIN: powerful actions need something only the owner has.

Othos can't tell voices apart, so a spoken yes is a yes from whoever is talking: a guest, a kid, anyone on the call.
When the owner has set a PIN, the actions in ACTIONS need it, TYPED in a window (never spoken: a spoken PIN would be
heard in the room, go through the cloud speech-to-text service and land in the log).

- Only a salted PBKDF2-SHA256 hash is stored (state\\owner-pin.json), never the PIN.
- 5 wrong tries pause entry for 15 minutes; the pause is kept in state\\ so a restart doesn't clear it.
- Approvals are one-shot: request(action) makes a pending request, a window approves it with the PIN, take(id, action)
  uses it once. A request expires after 2 minutes. Pending requests say what action and when, never anyone's words.
- No PIN set: needs_pin() is False and nothing changes.
- Logs say "owner PIN asked for <action>", "approved" or "refused", never a PIN.

Command line (for the windows, and for setting the PIN at the PC). The PIN is read from a hidden prompt, or from
stdin when a window pipes it in; never from an argument, since arguments are visible to other programs:
    python ownerpin.py set               set or change the PIN (changing it asks for the current one)
    python ownerpin.py approve <id>      approve one pending request
    python ownerpin.py pending           list the pending requests (id, action, seconds left)
A forgotten PIN: delete state\\owner-pin.json at the PC (that is the owner's own computer).
Plan: Othos_future\\code\\Owner PIN plan 2026-11-22.md (the owner's OK, Nov 22 2026).
"""
import hashlib
import hmac
import json
import logging
import os
import secrets
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATE_DIR = HERE / "state"
log = logging.getLogger("othos.ownerpin")

# Every session uses this one list. The words are what a PIN box shows.
ACTIONS = {
    "smithy_task": "start a Smithy task",
    "site_task": "start a website task (the site worker)",
    "code_chat": "switch to code chat",
    "cloud": "use a cloud AI provider",
    "spend": "spend money or credits",
    "install": "install or download something",
    "send_off_pc": "send something off this computer",
}
ROUNDS = 200_000
MAX_TRIES = 5
LOCK_SECONDS = 15 * 60
REQUEST_TTL = 2 * 60


def _now() -> float:
    return time.time()     # wall clock, so a lockout and an expiry survive a restart


def _pin_file() -> Path:
    return STATE_DIR / "owner-pin.json"


def _lock_file() -> Path:
    return STATE_DIR / "owner-pin-tries.json"


def _req_file() -> Path:
    return STATE_DIR / "owner-approvals.json"


def _read(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except (OSError, ValueError):
        log.warning("owner PIN: %s couldn't be read", path.name)
        return default


def _write(path: Path, data) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    for attempt in range(30):          # Windows: os.replace fails while another process has the file open
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 29:
                tmp.unlink(missing_ok=True)
                raise
            time.sleep(0.05)


class _Locked:
    """A lock file shared by the agent and the PIN window's command line (both change the same files)."""

    def __enter__(self):
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        self.path = STATE_DIR / "owner-pin.lock"
        deadline = time.monotonic() + 3
        while True:
            try:
                os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                return self
            except FileExistsError:
                try:
                    if time.time() - self.path.stat().st_mtime > 10:     # left by a crash
                        self.path.unlink(missing_ok=True)
                        continue
                except OSError:
                    pass
                if time.monotonic() > deadline:
                    raise TimeoutError("owner PIN files are busy")
                time.sleep(0.02)

    def __exit__(self, *exc):
        try:
            self.path.unlink()
        except OSError:
            pass


def valid_pin(pin: str) -> bool:
    """4-12 digits, or a passphrase of at least 6 characters. No spaces at either end (a PIN typed with a stray
    space is a different PIN, so it isn't allowed to be one)."""
    if not isinstance(pin, str) or not pin or pin != pin.strip():
        return False
    if pin.isdigit():
        return 4 <= len(pin) <= 12
    return len(pin) >= 6 and pin.isprintable()


def _hash(pin: str, salt: bytes, rounds: int) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt, rounds)


def has_pin() -> bool:
    return _pin_file().exists()     # a damaged file still counts: fail closed, never open


def needs_pin(action: str) -> bool:
    return action in ACTIONS and has_pin()


def _matches(pin: str) -> bool:
    saved = _read(_pin_file(), None)
    try:
        want = bytes.fromhex(saved["hash"])
        got = _hash(pin if isinstance(pin, str) else "", bytes.fromhex(saved["salt"]), int(saved["rounds"]))
    except (TypeError, KeyError, ValueError):
        return False
    return hmac.compare_digest(want, got)


def set_pin(pin: str, current: str | None = None) -> None:
    """Store a new PIN. Changing one needs the current PIN (ValueError: not a PIN; PermissionError: wrong current)."""
    if not valid_pin(pin):
        raise ValueError("a PIN is 4-12 digits, or a passphrase of at least 6 characters")
    if has_pin() and check(current or "") != "ok":
        log.info("owner PIN change refused")
        raise PermissionError("changing the PIN needs the current PIN")
    salt = secrets.token_bytes(16)
    _write(_pin_file(), {"v": 1, "salt": salt.hex(), "rounds": ROUNDS, "hash": _hash(pin, salt, ROUNDS).hex()})
    _write(_lock_file(), {"fails": 0, "until": 0})
    log.info("owner PIN set")


def check(pin: str) -> str:
    """'ok', 'wrong', 'locked' (5 wrong tries: 15 minutes) or 'no_pin'."""
    if not has_pin():
        return "no_pin"
    with _Locked():
        tries = _read(_lock_file(), {"fails": 0, "until": 0})
        if _now() < float(tries.get("until", 0)):
            return "locked"
        if _matches(pin):
            _write(_lock_file(), {"fails": 0, "until": 0})
            return "ok"
        fails = int(tries.get("fails", 0)) + 1
        until = _now() + LOCK_SECONDS if fails >= MAX_TRIES else 0
        _write(_lock_file(), {"fails": 0 if until else fails, "until": until})
        if until:
            log.info("owner PIN: %d wrong tries, entry paused for %d minutes", MAX_TRIES, LOCK_SECONDS // 60)
        return "wrong"


def _live(reqs: dict) -> dict:
    t = _now()
    return {k: v for k, v in reqs.items() if isinstance(v, dict) and t - float(v.get("at", 0)) <= REQUEST_TTL}


def request(action: str) -> str:
    """A pending request for one action; returns its id for the PIN box."""
    if action not in ACTIONS:
        raise ValueError(f"not an owner-PIN action: {action}")
    rid = secrets.token_hex(8)
    with _Locked():
        reqs = _live(_read(_req_file(), {}))
        reqs[rid] = {"action": action, "at": _now(), "approved": False}
        _write(_req_file(), reqs)
    log.info("owner PIN asked for %s", ACTIONS[action])
    return rid


def pending() -> list:
    """Requests waiting for the PIN: id, action, the action's words, seconds left."""
    reqs = _live(_read(_req_file(), {}))
    t = _now()
    return [{"id": k, "action": v["action"], "words": ACTIONS.get(v["action"], v["action"]),
             "seconds_left": int(REQUEST_TTL - (t - float(v["at"])))}
            for k, v in reqs.items() if not v.get("approved")]


def approve(rid: str, pin: str) -> str:
    """'approved', 'wrong', 'locked', 'expired', 'unknown' or 'no_pin'."""
    reqs = _read(_req_file(), {})
    if rid not in reqs:
        return "unknown"
    if rid not in _live(reqs):
        return "expired"
    verdict = check(pin)
    if verdict != "ok":
        log.info("owner PIN refused (%s)", verdict)
        return verdict
    with _Locked():
        reqs = _live(_read(_req_file(), {}))
        if rid not in reqs:
            return "expired"
        reqs[rid]["approved"] = True
        _write(_req_file(), reqs)
    log.info("owner PIN approved %s", ACTIONS.get(reqs[rid]["action"], "an action"))
    return "approved"


def take(rid: str, action: str) -> bool:
    """True once, if the request for this action was approved and hasn't expired. It's used up either way it ends."""
    with _Locked():
        all_reqs = _read(_req_file(), {})
        reqs = _live(all_reqs)
        got = reqs.get(rid)
        ok = bool(got and got.get("approved") and got.get("action") == action)
        if ok:
            del reqs[rid]
        if ok or reqs != all_reqs:
            _write(_req_file(), reqs)
    return ok


def cancel(rid: str) -> None:
    with _Locked():
        reqs = _live(_read(_req_file(), {}))
        if reqs.pop(rid, None) is not None:
            _write(_req_file(), reqs)


def _read_pin(prompt: str) -> str:
    if sys.stdin.isatty():
        import getpass
        return getpass.getpass(prompt)
    line = sys.stdin.readline()
    return line[:-1] if line.endswith("\n") else line     # only the line break; spaces stay part of what was typed


def main(argv: list) -> int:
    if argv[:1] == ["set"] and len(argv) == 1:
        current = _read_pin("Current PIN: ") if has_pin() else None
        new = _read_pin("New PIN (4-12 digits, or a passphrase of 6+ characters): ")
        if sys.stdin.isatty() and _read_pin("Type it again: ") != new:
            print("The two didn't match. Nothing changed.")
            return 1
        try:
            set_pin(new, current)
        except ValueError as e:
            print(f"Not set: {e}.")
            return 1
        except PermissionError:
            print("Not set: the current PIN was wrong (or entry is paused after too many tries).")
            return 1
        print("Owner PIN set.")
        return 0
    if argv[:1] == ["approve"] and len(argv) == 2:
        verdict = approve(argv[1], _read_pin("Owner PIN: "))
        print({"approved": "Approved.", "wrong": "That PIN isn't right.",
               "locked": "Too many wrong tries. Entry is paused for 15 minutes.",
               "expired": "That request has expired.", "unknown": "There's no such request.",
               "no_pin": "No owner PIN is set."}[verdict])
        return 0 if verdict == "approved" else 1
    if argv[:1] == ["pending"] and len(argv) == 1:
        print(json.dumps(pending()))
        return 0
    print("Use: ownerpin.py set | approve <id> | pending   (the PIN is typed when asked, never given here)")
    return 2


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    sys.exit(main(sys.argv[1:]))
