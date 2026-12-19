"""What Firestarter and the Smithy share, in one place, so a safety fix reaches both.

- RULES: what every worker model is told (it only writes text; nothing is sent,
  published, run or applied; results wait for the user's review).
- answer(): the Yes/No gate for keep/discard, checked in code against the user's own
  words from the real transcript (never decided by a model or a prompt).
- redact(): what may be sent to a model (key-like strings removed).
- load_json(): settings files, read with or without a BOM (Notepad++ / PowerShell).
- game_mode(): pause or hold back while a game runs (gaming.json, same as voice Othos).
- CpuLock: the two workers take turns on the CPU when both have work. Alone, a
  worker gets the full thread count; they never run tasks side by side.
"""
from __future__ import annotations

import json
import os
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

import gaming
import personal

# The shape an answer must have (a JSON schema), for the calls made inside `with answer_shape(schema):`. Ollama,
# llama-server and the cloud providers that support it hold the model to it; others answer as before, so the
# caller still reads a plain answer (Nov 16, checkers plan phase 2: weak models answered "no edits" or broke the
# edit format).
ANSWER_SCHEMA: ContextVar = ContextVar("answer_schema", default=None)


@contextmanager
def answer_shape(schema: dict | None):
    token = ANSWER_SCHEMA.set(schema)
    try:
        yield
    finally:
        ANSWER_SCHEMA.reset(token)


# The smallest model (billions of parameters, from its name: "gpt-oss-120b" = 120) that may take the calls made
# inside `with strong_models(70):`. Switching skips smaller cloud models and this PC's model for them, and says so
# (worker_cloud.NoStrongModel) instead of falling to one; a model whose name gives no size counts as strong
# (Nov 16, task 56: a whole-file rewrite fell to NVIDIA's gpt-oss-20b, which kept the wrong test). 0 = any.
MIN_MODEL_B: ContextVar = ContextVar("min_model_b", default=0)


# Inside `with no_local_after_limit():` a task whose own cloud-token limit runs out stops (BudgetOut) instead of going
# on with this PC's model (Nov 20, The Smithy's task 68: its limit ran out 37 minutes in and the fix rounds went on with
# the 3B model, which made no progress, as in task 67). Off by default: other workers keep their fallback.
NO_LOCAL_AFTER_LIMIT: ContextVar = ContextVar("no_local_after_limit", default=False)


@contextmanager
def no_local_after_limit(on: bool = True):
    token = NO_LOCAL_AFTER_LIMIT.set(bool(on))
    try:
        yield
    finally:
        NO_LOCAL_AFTER_LIMIT.reset(token)


@contextmanager
def strong_models(min_b: float):
    token = MIN_MODEL_B.set(float(min_b or 0))
    try:
        yield
    finally:
        MIN_MODEL_B.reset(token)


HERE = Path(__file__).parent
STATE_DIR = HERE / "state"
USER = personal.name() or "the user"  # personal.json's name, for the prompts
USERS = f"{USER}'s"

RULES = ("You cannot run code, send, publish, install or change anything, and you can't see any file "
         "you aren't shown: you only write text. Everything you write is saved as a draft and waits for "
         f"{USERS} review; they apply anything themselves, on screen. Don't invent facts, features or "
         "file paths; say when you are unsure.")


# ---------------------------------------------------------------- the Yes/No gate
_YES = re.compile(r"^\W*(?:(?:othos|osos)\W+)?(?:yes|yeah|yep|yup|do it|go ahead|ok(?:ay)?|sure|please do)\b", re.I)
_NO = re.compile(r"\b(?:no|nope|don't|do not|cancel|never mind|wait|stop)\b", re.I)
# A keep/discard question takes a WHOLE reply only (Nov 21: any reply starting yes, okay or sure was a yes, so
# "Okay, what does task 68 do?" kept it and "Yes, keep task 12 please" kept 68): a yes by itself, "keep it", or
# "keep/accept task N" for the task being decided, with at most a name or a please/thanks around it. Nothing else.
_SAID_YES = r"(?:yes|yeah|yep|yup|ok|okay|sure|do it|go ahead|please do)"
_AROUND = r"(?: (?:please|thanks|thank you|othos|osos))*"
_BARE_YES = re.compile(rf"(?:(?:othos|osos) )?{_SAID_YES}{_AROUND}")
_N = r"(?:(?:smithy|firestarter) )?(?:task )?(?:number )?(\d+)"
_ACTION = {v: re.compile(rf"(?:(?:othos|osos) )?(?:{_SAID_YES}(?: and)? )?(?:please )?(?:{act}){_AROUND}") for v, act in {
    "kept": rf"keep (?:it|that|them)|(?:keep|accept) {_N}",
    "discarded": rf"(?:discard|delete|bin|scrap) (?:(?:it|that|them)|{_N})",
    # "Shall I start it?" for a task started by voice (precept 2, Nov 21): the same whole replies, nothing added;
    # the empty-able group stands for a task number, which a start never has (group 1 is None)
    "start": r"(?:start|queue|send) (?:it|that)(?: (?:now|off))?(\d+)?"}.items()}
_STARTS_ANSWER = re.compile(r"^\W*(?:(?:othos|osos)\W+)?(?:yes|yeah|yep|yup|ok|okay|sure|keep|accept|discard|delete|bin|"
                            r"scrap|start|go ahead|do it)\b", re.I)
# a task number spoken in words, 0-999 ("sixty eight", "sixty-eight", "a hundred and five", "one oh five"), as
# speech-to-text may write it (Nov 21, Othos main's note: only digits counted, so the user was asked again)
_UNITS = {w: i for i, w in enumerate("zero one two three four five six seven eight nine".split())} | {"oh": 0}
_TEENS = {w: 10 + i for i, w in enumerate("ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen "
                                          "nineteen".split())}
_TENS = {w: 20 + 10 * i for i, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split())}
_NUM_WORD = "|".join(sorted([*_UNITS, *_TEENS, *_TENS, "hundred", "a"], key=len, reverse=True))
_SPOKEN_TASK = re.compile(rf"(\btask\W+(?:number\W+)?)((?:{_NUM_WORD})(?:[\s-]+(?:{_NUM_WORD}|and))*)\b", re.I)


def _spoken_number(words: str) -> int | None:
    """0-999 from number words; None when they aren't one number ("twenty thirty", "five and")."""
    toks = [t for t in re.split(r"[\s-]+", words.lower()) if t]
    if len(toks) >= 2 and all(t in _UNITS for t in toks):          # "one oh five", digit by digit
        return int("".join(str(_UNITS[t]) for t in toks)) if len(toks) <= 3 else None
    total, i = 0, 0
    if len(toks) >= 2 and toks[1] == "hundred" and (toks[0] == "a" or toks[0] in _UNITS):
        total, i = 100 * (1 if toks[0] == "a" else _UNITS[toks[0]]), 2
        if total == 0:
            return None
        if i < len(toks) and toks[i] == "and":
            i += 1
            if i == len(toks):
                return None
    rest = toks[i:]
    if not rest:
        return total if total else None
    if len(rest) == 1 and (rest[0] in _UNITS or rest[0] in _TEENS or rest[0] in _TENS):
        return total + {**_UNITS, **_TEENS, **_TENS}[rest[0]]
    if len(rest) == 2 and rest[0] in _TENS and rest[1] in _UNITS and _UNITS[rest[1]] and rest[1] != "oh":
        return total + _TENS[rest[0]] + _UNITS[rest[1]]
    return None


def _task_digits(text: str) -> str:
    """The number after "task" (or "task number") written in digits when it was spoken in words; the rest unchanged."""
    def one(m: re.Match) -> str:
        n = _spoken_number(m.group(2))
        return m.group(1) + str(n) if n is not None else m.group(0)
    return _SPOKEN_TASK.sub(one, text)


def answer(transcript: str, verdict: str | None = None, task: int | None = None) -> str | None:
    """'yes', 'no', or None for the user's reply to a yes/no question. Any 'no' word wins.
    verdict ('kept' or 'discarded', a keep/discard question; 'start', "Shall I start it?"): only a whole reply is a
    yes (_BARE_YES, _ACTION); a
    question, a condition, anything added or the other action is None, so nothing changes and it's asked again.
    task: the number of the task being decided; "keep task N" is a yes only when N is that task.
    Without a verdict (other yes/no questions): a reply starting with a yes word is a yes, as before."""
    text = (transcript or "").strip()
    if _NO.search(text):
        return "no"
    if verdict is None:
        return "yes" if _YES.search(text) else None
    if verdict not in _ACTION or "?" in text:
        return None
    said = " ".join(re.findall(r"[^\W_]+(?:'[^\W_]+)?", _task_digits(text).lower().replace("\u2019", "'")))
    if _BARE_YES.fullmatch(said):
        return "yes"
    m = _ACTION[verdict].fullmatch(said)
    if not m:
        return None
    return "yes" if m.group(1) is None or (task is not None and int(m.group(1)) == int(task)) else None


def unclear_answer(transcript: str) -> bool:
    """A reply to a keep/discard question that begins like an answer but isn't one: said so, never acted on."""
    text = (transcript or "").strip()
    return "?" not in text and bool(_STARTS_ANSWER.search(text))


# ---------------------------------------------------------------- what may go to a model
# key-like strings: provider prefixes, long random tokens, and NAME=value lines for keys/secrets
_REDACT = [
    # WordPress wp-config.php: define( 'DB_PASSWORD', '...' ), define('AUTH_KEY', '...'), the salts. The
    # whole second argument, whatever it holds (salts have spaces and symbols); Firestarter, Nov 14.
    re.compile(r"(?i)\bdefine\s*\(\s*(['\"][A-Z0-9_]*(?:PASSWORD|PASS|SECRET|KEY|SALT|TOKEN)[A-Z0-9_]*['\"]\s*,\s*)"
               r"(?:'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\")"),
    re.compile(r"\b(?:sk|pk|rk|tvly|ghp|gho|ghs|github_pat|xox[abpr]|AKIA|AIza|hf)[-_][A-Za-z0-9_\-]{12,}\b"),
    # an AWS access key ID: AKIA (or ASIA, a temporary one) and 16 capitals or digits, with no dash after it,
    # so the rule above missed every real one (Nov 13 review, item 7; fixed Nov 18)
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    # NAME = value, where the value isn't code: a call, index or attribute after it (`total_tokens =
    # sum(...)`, `passed = data.get(...)`) is left alone (Nov 14, Smithy task 39: the model saw
    # `total_tokens=[REDACTED]`, called it placeholder code, and its edits couldn't find the real lines)
    # The name, the = or : and the value stay on one line (task 40: `if tokens > max_tokens:` took the
    # colon as a separator and hid the next line).
    # passed, passing, passes aren't password names (task 41: {"passed": passed} was hidden)
    re.compile(r"(?i)\b([A-Z0-9_]*(?:API_?KEY|_KEY|KEY_|SECRET|TOKEN|PASSWORD|PASSWD|PASS(?!ED|ING|ES))[A-Z0-9_]*)['\"]?([ \t]*[:=][ \t]*)['\"]?"
               r"([^\s'\"#()\[\]{},]{6,})(?![\w(\[.])['\"]?"),
    # a WordPress application password, "abcd EFGH ijkl MNOP qrst UVWX", after a PASSWORD / PASS /
    # SECRET name (the spaces stopped the rule above; Firestarter, Nov 14). The name has to be there,
    # so a sentence of 4-letter words is left alone.
    re.compile(r"(?i)\b([A-Z0-9_]*(?:PASSWORD|PASSWD|PASS(?!ED|ING|ES)|SECRET)[A-Z0-9_]*)['\"]?[ \t]*[:=][ \t]*['\"]?"
               r"[A-Za-z0-9]{4}(?: [A-Za-z0-9]{4}){3,7}\b['\"]?"),
    # long random-looking runs; a long snake_case name (`test_disallowed_filenames_and_key_redaction`) isn't one
    re.compile(r"\b(?![a-z]+(?:_[a-z]+)+\b)[A-Za-z0-9+/_\-]{40,}={0,2}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
]
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_PW_NAME = re.compile(r"(?i)PASS|SECRET")


def _hide(m: re.Match) -> str:
    if not m.re.groups:
        return "[REDACTED]"
    if m.re is _REDACT[0]:                       # define('NAME', '...'): keep the call, hide the value
        return m.group(0)[:m.end(1) - m.start()] + "'[REDACTED]'"
    if m.re.groups >= 3:
        name, sep, value = m.group(1), m.group(2), m.group(3)
        # Python code, not a secret: a lowercase name, " = " with spaces, and a bare name as the value
        # (`max_tokens = tokens`; unquoted, a real secret wouldn't be valid Python). .env (NAME=value),
        # YAML (name: value), JSON and quoted values are still hidden.
        # Never for a password or secret name: in an .ini file `password = sunshinesky` is the real thing
        # (Firestarter, Nov 14: d2f2d4c showed it). Only TOKEN / KEY names (`max_tokens = tokens`).
        if name != name.upper() and not _PW_NAME.search(name) and sep.strip() == "=" \
                and sep.startswith((" ", "\t")) \
                and sep.endswith((" ", "\t")) and _IDENT.fullmatch(value) and m.group(0).endswith(value):
            return m.group(0)
    return m.group(1) + "=[REDACTED]"


def redact(text: str) -> str:
    for rx in _REDACT:
        text = rx.sub(_hide, text)
    return text


# ---------------------------------------------------------------- settings
def load_json(path: Path) -> dict:
    path = Path(path)
    example = path.with_name(path.stem + ".example.json")
    if path.name == "worker.json" and not path.exists() and example.exists():   # first run: start from the starter copy
        path.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


# ---------------------------------------------------------------- games
def game_mode(cfg: dict, gcfg: gaming.Config) -> tuple[str, dict, str]:
    """('normal'|'pause'|'throttle', settings, why)."""
    override = gaming.read_override()
    game = None if override == "off" else gaming.detect(gcfg)
    if game:
        profile, why = game.profile, game.name
    elif override == "on":
        profile, why = gcfg.override_profile, "gaming mode turned on by hand"
    else:
        return "normal", {}, ""
    s = cfg.get("gaming", {}).get(profile, {"action": "pause"})
    return s.get("action", "pause"), s, f"{why} ({profile})"


# ---------------------------------------------------------------- calls come first
# voice Othos writes state\call-on.json ({"ts": ...}) every few seconds while a call is on and removes it after; the
# workers hold their heavy local steps (a Sandbox run, the local checks, this PC's model) at step boundaries until it
# ends. Cloud steps carry on. A stale file (no refresh for CALL_FRESH s, say after a crash) counts as no call, so a
# dead agent never holds the workers. (Nov 21: in the 10:56 call the slowest reply, 0.7 tokens/s written, came during
# The Smithy's Sandbox run 10:57-11:00; the user's OK, with Othos main writing the flag)
CALL_FLAG = STATE_DIR / "call-on.json"
CALL_FRESH = 60


def call_on(path: Path | None = None, now: float | None = None) -> bool:
    """True while a call is on: the flag file exists and was refreshed within its own "stale_after_s" seconds (the
    agent writes it; CALL_FRESH when it's missing), so the writer and the readers can't drift apart."""
    try:
        d = json.loads((path or CALL_FLAG).read_text(encoding="utf-8"))
        ts = float(d.get("ts") or 0)
        fresh = float(d.get("stale_after_s") or CALL_FRESH)
    except (OSError, ValueError, TypeError, AttributeError):
        return False
    return 0 <= (time.time() if now is None else now) - ts <= fresh


# set by the worker round a task: beat(seconds held since the last beat) keeps its heartbeat, stops the hold's time
# counting against the task's limit, and raises when the task is cancelled (Nov 21: the code checkers had none)
_WHILE_HELD: ContextVar = ContextVar("while_held", default=None)


@contextmanager
def while_held(beat):
    token = _WHILE_HELD.set(beat)
    try:
        yield
    finally:
        _WHILE_HELD.reset(token)


def wait_while_call(what: str, note=None, should_stop=None, poll: float = 5.0, most: float = 3600.0,
                    path: Path | None = None) -> float:
    """At a step boundary, before a heavy local step (`what`, in words): wait while a call is on, at most `most`
    seconds; returns how long it waited (0.0 when no call). `note(text)` says so when it starts and ends;
    `should_stop(0)` is called while waiting, so a cancelled task stops at once. Never interrupts a step already going."""
    if not call_on(path):
        return 0.0
    if note:
        note(f"Holding {what} until your call ends (calls come first).")
    start = last = time.monotonic()
    beat = _WHILE_HELD.get()
    while call_on(path) and time.monotonic() - start < most:
        now = time.monotonic()
        if beat:
            beat(now - last)
        elif should_stop:
            should_stop(0)
        last = now
        time.sleep(poll)
    if beat:
        beat(time.monotonic() - last)
    waited = time.monotonic() - start
    if note:
        note(f"{'The call ended' if not call_on(path) else 'Still on a call after the longest hold'}; carrying on "
             f"with {what} (held {round(waited)} s).")
    return waited


# ---------------------------------------------------------------- taking turns on the CPU
def _alive(pid) -> bool:
    try:
        import psutil
        return psutil.pid_exists(int(pid))
    except Exception:
        return True


class CpuLock:
    """One task at a time across both workers (state\\cpu-lock.json).

    A worker holds it for one task. When the other worker is waiting, the one that
    just finished lets it go first, so neither can starve the other. A lock left by
    a worker that has stopped (its process is gone) is ignored.
    """
    PATH = STATE_DIR / "cpu-lock.json"
    WAITING_FRESH = 15          # a "waiting" note older than this is ignored

    def __init__(self, me: str):
        self.me = me
        self.held = False

    def _read(self) -> dict:
        try:
            return json.loads(self.PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _write(self, d: dict) -> None:
        STATE_DIR.mkdir(exist_ok=True)
        tmp = self.PATH.with_suffix(f".{self.me}.tmp")
        tmp.write_text(json.dumps(d), encoding="utf-8")
        for attempt in range(10):
            try:
                tmp.replace(self.PATH)
                return
            except PermissionError:
                time.sleep(0.05 * (attempt + 1))
        self.PATH.write_text(json.dumps(d), encoding="utf-8")

    def _owner_alive(self, d: dict) -> bool:
        return bool(d.get("owner")) and _alive(d.get("pid", 0))

    def holder(self) -> str | None:
        """Which worker has the CPU now (None = free)."""
        d = self._read()
        return d.get("owner") if self._owner_alive(d) else None

    def try_acquire(self) -> bool:
        """Take the CPU if it's free and it's our turn. Call again until True."""
        # a small file lock around the check-and-set, so both can't take it at once
        guard = STATE_DIR / "cpu-lock.guard"
        STATE_DIR.mkdir(exist_ok=True)
        try:
            fd = os.open(guard, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:   # a guard left by a crash
                if time.time() - guard.stat().st_mtime > 10:
                    guard.unlink(missing_ok=True)
            except OSError:
                pass
            return False
        try:
            os.close(fd)
            d = self._read()
            waiting = d.get("waiting", {})
            others_waiting = [w for w, ts in waiting.items()
                              if w != self.me and time.time() - float(ts) < self.WAITING_FRESH]
            if self._owner_alive(d) and d.get("owner") != self.me:
                waiting[self.me] = time.time()
                self._write({**d, "waiting": waiting})
                return False
            if others_waiting and d.get("last_owner") == self.me:
                # we just had a turn and the other is waiting: let it go first
                waiting[self.me] = time.time()
                self._write({**d, "owner": None, "pid": None, "waiting": waiting})
                return False
            waiting.pop(self.me, None)
            self._write({"owner": self.me, "pid": os.getpid(), "since": time.time(),
                         "last_owner": d.get("last_owner"), "waiting": waiting})
            self.held = True
            return True
        finally:
            guard.unlink(missing_ok=True)

    def release(self) -> None:
        if not self.held:
            return
        self.held = False
        d = self._read()
        if d.get("owner") == self.me:
            self._write({**d, "owner": None, "pid": None, "last_owner": self.me})

    def stop_waiting(self) -> None:
        """No task queued any more: take our 'waiting' note away."""
        d = self._read()
        if self.me in d.get("waiting", {}):
            d["waiting"].pop(self.me, None)
            self._write(d)
