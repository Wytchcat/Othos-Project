"""Questions about Othos itself, answered by code from its own settings, never by the model (Nov 23 call: "Can you
tell me what model you're working on?" got "I don't know", then "It's probably not relevant, anyway").

kind(text) says which question it is ('model', 'version', 'online', 'busy') or '' for none. Only a turn that asks counts
(a question, or "tell me / give me"), so "we fixed the memory usage" or "I'm online shopping" are left alone.
The replies say only what the settings show; nothing is looked up and nothing leaves the computer.
"""
import os
import re
import subprocess
from pathlib import Path

import searchgate

HERE = Path(__file__).resolve().parent
_I = re.I


_MODEL = re.compile(
    r"\b(?:what|which)\s+(?:(?:ai|language|llm|voice|kind\s+of|sort\s+of)\s+)*(?:model|llm)\s+"
    r"(?:(?:are|do)\s+you|you'?re|you\s+are)\s*"
    r"(?:using|running(?:\s+on)?|run(?:\s+on)?|use|on|working\s+(?:on|with)|built\s+on|based\s+on|powered\s+by|\W*$)|"
    r"\b(?:what|which)\s+(?:(?:ai|language)\s+)?model\s+(?:is|runs?|powers?)\s+(?:othos|you)\b|"
    r"\bwhat'?s\s+your\s+(?:ai\s+|language\s+)?model\b|\bwhat\s+(?:ai|llm)\s+are\s+you\b", _I)
_VERSION = re.compile(
    r"\bwhat\s+version\s+(?:of\s+othos\s+)?(?:are\s+you|is\s+othos)\b|\bwhat\s+version\s+of\s+(?:you|othos)\b|"
    r"\bwhich\s+version\s+(?:are\s+you|of\s+othos)\b|\bwhat'?s\s+your\s+version\b|\byour\s+version\s+number\b", _I)
_ONLINE = re.compile(
    r"\bare\s+you\s+(?:online|offline|on\s+the\s+internet|connected\s+to\s+the\s+internet|in\s+the\s+cloud|"
    r"running\s+(?:locally|local|on\s+this\s+computer)|cloud[\s-]based)\b(?!\s+(?:shopping|gaming|dating|banking))|"
    r"\b(?:do|does|will|did)\s+(?:you|othos)\s+(?:send|upload|share)\s+(?:my|our)\s+(?:voice|audio|speech|words|"
    r"conversations?|calls?)\b|"
    r"\bwhere\s+(?:does|do)\s+(?:my|our)\s+(?:voice|audio|speech|words)\s+go\b|"
    r"\b(?:does|is)\s+my\s+(?:voice|audio|speech)\s+(?:leave|go(?:ing)?\s+(?:out|anywhere|online)|sent|being\s+sent)\b", _I)
_BUSY = re.compile(
    r"\bhow\s+(?:busy|loaded|hard[\s-]working)\s+(?:is|are)\s+(?:my|the|this|your|our)\s+"
    r"(?:computer|pc|laptop|machine|system|processor|cpu)\b|"
    r"\bhow\s+hard\s+is\s+(?:my|the|this|your|our)\s+(?:computer|pc|laptop|machine|processor|cpu)\s+working\b|"
    r"\b(?:cpu|processor|memory|ram)\s+(?:usage|use|load)\b|"
    r"\bhow\s+much\s+(?:memory|ram)\s+(?:is\s+)?(?:free|left|being\s+used|in\s+use|used)\b", _I)


def kind(text: str) -> str:
    t = (text or "").replace("’", "'").strip()
    if not searchgate.asks(t):          # the same "does this turn ask?" test the search gate uses
        return ""
    for name, rx in (("busy", _BUSY), ("model", _MODEL), ("version", _VERSION), ("online", _ONLINE)):
        if rx.search(t):
            return name
    return ""


def spoken_model(name: str) -> str:
    """'huihui_ai/llama3.2-abliterate:3b' -> 'llama 3.2 abliterate, 3B'; easier to hear than the raw name."""
    base, _, size = (name or "").rpartition("/")[2].partition(":")
    base = re.sub(r"([a-z])(\d)", r"\1 \2", base.replace("-", " ").replace("_", " "), flags=_I).strip()
    if size and size != "latest":
        base += ", " + size.upper()
    return base or "a local model"


def model_reply(model: str, engine: str, gaming: bool = False) -> str:
    where = "llama.cpp" if engine == "llama-server" else "Ollama"
    lead = "In gaming mode I'm on the lighter model, " if gaming else "I'm running "
    return (f"{lead}{spoken_model(model)}, on this computer through {where}. "
            "My thinking happens here; it isn't sent to an online AI.")


_version_cache: list[str] = []


def version() -> str:
    """'version 0.10.1, plus 480 changes since' from the code's git tags; '' when this copy has none."""
    if not _version_cache:
        try:
            out = subprocess.run(["git", "-C", str(HERE), "describe", "--tags"], capture_output=True, text=True,
                                 timeout=3, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()
        except Exception:
            out = ""
        m = re.match(r"v?(\d+(?:\.\d+)*)(?:-(\d+)-g[0-9a-f]+)?$", out)
        _version_cache.append("" if not m else f"version {m.group(1)}" + (
            f", plus {m.group(2)} change{'s' if m.group(2) != '1' else ''} since" if m.group(2) else ""))
    return _version_cache[0]


def version_reply() -> str:
    v = version()
    return f"I'm {v}." if v else "This copy of me doesn't carry a version number."


def online_reply(speech: str, livekit_local: bool) -> str:
    """What leaves the computer, from the settings: speech mode, the call server, and searching."""
    if speech == "local":
        voice = "Your voice stays on this computer: hearing you and speaking both happen here."
    else:
        voice = ("Your voice does go online: Deepgram, an online service, turns your speech into text, "
                 "and Rime, another one, turns my replies into speech.")
    call = "" if livekit_local else " The call itself also runs through an online call server."
    return (f"My thinking runs on this computer. {voice}{call} "
            "I search the web by myself only for weather, news, scores, shops near you, help lines and what to do "
            "in an emergency like an overdose, and a few checks like earthquakes, air quality and Twitch; "
            "anything else, I ask you first.")


def busy_reply() -> str:
    import psutil
    cpu = round(psutil.cpu_percent(interval=0.5))
    mem = psutil.virtual_memory()
    free = mem.available / 1024 ** 3
    level = "barely busy" if cpu < 25 else "fairly busy" if cpu < 60 else "very busy" if cpu < 90 else "flat out"
    return (f"The processor is {level}, at {cpu} percent, and memory is {round(mem.percent)} percent used, "
            f"with about {free:.0f} gigabytes free.")


def livekit_is_local() -> bool:
    """True when the call server is on this computer (only the host is looked at, never logged or said)."""
    url = os.getenv("LIVEKIT_URL", "ws://127.0.0.1:7880")
    host = re.sub(r"^\w+://", "", url).split("/")[0].rsplit(":", 1)[0].strip("[]").lower()
    return host in ("127.0.0.1", "localhost", "::1")
