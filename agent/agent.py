import asyncio
import atexit
import base64
import hashlib
import json
import logging
import math
import os
import re
import ssl
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated
from urllib.parse import urlparse

import httpx
import psutil
from pydantic import BeforeValidator

from othos_common import load_env

load_env()  # .env, then the keys saved with Windows' protection; must run before anything reads environment variables

from livekit import agents, rtc
from livekit.agents import inference, llm
from livekit.agents import (
    Agent,
    APIConnectOptions,
    AgentServer,
    AgentSession,
    AutoSubscribe,
    JobContext,
    JobProcess,
    RunContext,
    SessionConnectOptions,
    TurnHandlingOptions,
    function_tool,
    get_job_context,
)
from livekit.agents.utils.images import EncodeOptions, ResizeOptions, encode as encode_image
from livekit.agents.types import FlushSentinel
from livekit.agents.tokenize.basic import split_words   # LiveKit's own word count for its min_words rule
from livekit.plugins import deepgram, openai, rime, silero
from tavily import AsyncTavilyClient

import gaming  # gaming mode: gaming.py + gaming.json
from workers_voice import WorkersVoice  # Firestarter (site work) and the Smithy (coding) by voice
import workers_voice  # (its INSTALLED list, for the self-check)
import selfcheck  # the quiet self-check behind "How are you?"
import voices  # who is speaking, when speech-to-text labels speakers (feeds guest mode)
import about_othos  # "what model are you on?", version, online, how busy the PC is: answered by code
import notes_intent  # what the user wants done with notes, from their own words
import llm_server  # the conversation on llama-server when voice-llm.json says so (a prompt top that never changes)
import searchctx  # searches keep the topic and the user's town: searchctx.py
import searchgate  # turns that must not start a web search (it only takes searches away): searchgate.py
import search_flow  # one search action per turn, from the new understanding (SEARCH_FLOW)
import understand_model  # ...rules first, the small model only for what they call plain talk
from search_state import Offer, Request, SearchState  # where the search stands
import opera_browser  # the AI-only Opera, driven over its local debug port (opera_browser.py)
import turnguard  # what stops what: one table for the guards code checks before it acts (turnguard.py)
import library  # the user's own saved reference pages: library.py
import google_tools  # Google Calendar (read-only) once connected: google_tools.py, google-connect.ps1
import held as holdon  # what the user asked Othos to hold on to (held.py: permanent disability, pronouns, names): caught by code, kept in state\held.json
import ownerpin  # the owner PIN, typed in a window, for powerful actions (code chat first): ownerpin.py
from othos_common import write_atomic  # a whole file or nothing
import humor  # hints about the jokes ("go easy on the puns"): caught by code, kept in state\humor.json
import sources  # free sources tried before Tavily: sources.py
import personal  # the user's name, town, feeds and respellings: personal.json
import env_audit  # which secret-looking settings still sit in plain text in .env (names only): env_audit.py

# The assistant's own name: "Othos" unless personal.json's assistant.name says otherwise.
# The code that recognises "Othos, ..." in what the user says (addressing, stop words,
# end the call, the workers) is written for "Othos", so the chosen name and what
# speech-to-text hears for it are turned into "Othos" for those checks only: the model
# and the transcript keep the user's real words.
ASSISTANT = personal.assistant_name()
_called_as = [w for w in [ASSISTANT, *personal.assistant_heard_as()] if w.lower() != "othos"]
_CALLED = (re.compile(r"\b(?:" + "|".join(re.escape(w).replace(r"\ ", r"\s+") for w in
                                         sorted(_called_as, key=len, reverse=True)) + r")\b", re.I)
           if _called_as else None)


def _as_othos(text: str) -> str:
    """'Jarvis, stop' -> 'Othos, stop', for code checks (personal.json assistant.name)."""
    return _CALLED.sub("Othos", text) if _CALLED and text else text

# ---------------------------------------------------------------- paths/settings
BASE_DIR = Path(__file__).parent
PROFILE_PATH = BASE_DIR / "profile.md"
BRAIN_DIR = Path(os.getenv("BRAIN_DIR") or BASE_DIR / "brain")
NOTES_DIR = BRAIN_DIR / "notes"
NOTES_DIR.mkdir(parents=True, exist_ok=True)

_tavily = None  # AsyncTavilyClient, made on first search
# SEARCH_ENGINE=opera in .env: web searches try the AI-only Opera first (opera_browser.search); when it errors or finds
# nothing (a robot check), the same search goes to Tavily/Brave as before. Unset = as before.
USE_OPERA = os.getenv("SEARCH_ENGINE", "").strip().lower() == "opera"
# Tavily credits (the user, Nov 10): free sources come first (sources.py); Othos says so
# at call start once the month's use reaches OTHOS_TAVILY_WARN, and stops using Tavily at
# the limit (the plan's, or OTHOS_TAVILY_LIMIT) instead of running into paid overage.
TAVILY_WARN = int(os.getenv("OTHOS_TAVILY_WARN", "1400") or 1400)
TAVILY_LIMIT = int(os.getenv("OTHOS_TAVILY_LIMIT", "0") or 0)  # 0 = the plan's own limit
_tavily_used: int | None = None   # Tavily's count at call start, plus this call's searches
_tavily_limit: int | None = None


def _tavily_out() -> bool:
    return bool(_tavily_used is not None and _tavily_limit and _tavily_used >= _tavily_limit)


async def _tavily_search(**kw) -> dict:
    """Every Tavily search goes through here, so the month's credits are counted."""
    global _tavily, _tavily_used
    if USE_OPERA:    # Opera first (same answer shape; news-style asks get the past week); Tavily when it can't
        recent = bool(kw.get("topic") == "news" or kw.get("time_range") or kw.get("start_date"))
        try:
            got = await opera_browser.search(kw.get("query", ""), int(kw.get("max_results") or 5), recent)
            if got.get("results"):
                return got
            log.info("Opera search found nothing (robot check?); using Tavily")
        except Exception as e:
            log.info("Opera search failed (%s); using Tavily", e)
    if _tavily_out():
        raise RuntimeError("this month's Tavily credits are used up")
    if _tavily is None:
        _tavily = AsyncTavilyClient(api_key=os.getenv("TAVILY_API_KEY"))
    result = await _tavily.search(**kw)
    if _tavily_used is not None:
        _tavily_used += 2 if kw.get("search_depth") == "advanced" else 1
    return result


FETCH_N = 12   # results pulled per search
MAX_PAGE = 8   # most results read aloud at once
# When the user asked a question (not for a list), the model answers from the
# results with this instruction. Lists of results are read out by code instead:
# the 3B model read one result per turn, took ~25 s, and mislabelled sites.
_ANSWER_FROM_RESULTS = (
    "\nAnswer the user's question from these results only, in one or two sentences, "
    "the way you'd tell a friend. Don't mention 'the results' or number them. "
    "If they don't answer it, say so."
)
# Pages from the user's own library (reference copies saved on this PC; they can be out of date)
_ANSWER_FROM_LIBRARY = (
    "\nThese are pages the user saved in their own library. Answer the user's question from them only, in one to three "
    "sentences, and say it comes from their library (name the page if that helps). They may be out of date: if they "
    "don't answer the question, say so."
)
# Answers from Stack Exchange (free) are people's advice, not checked facts: said that way
_ANSWER_FROM_QA = (
    "\nThese are questions people asked on {where}, each with the answer others voted best. "
    "If one fits the user's question, tell the user in one to three sentences what people there suggest, "
    "the way you'd tell a friend (like 'People who've done it say...'). Use only what these answers "
    "actually say; never add steps or facts of your own. Don't number them or mention votes. "
    "If none is about the user's question, say you couldn't find a good answer there and ask if they want you "
    "to search the web."
)
# "Search the web for it" / "look it up online": skip the free sources
_SEARCH_ONLINE = re.compile(r"\b(?:search|look|check)\b[^.?!]*\b(?:the web|online|the internet|tavily)\b", re.I)
# "What is permaculture?", "Who was Nikola Tesla?": the Wikipedia article's opening
_DEFINITION = re.compile(r"^\W*(?:what(?:'s| is| are| was| were)\s+(?:an?\s+)?|who(?:'s| is| was| were)\s+|"
                         r"tell me (?:a little bit |a little |a bit |something |more |all )?about\s+)"
                         r"(?P<x>[^?.!]{2,60}?)\W*$", re.I)


def _say_title(t: str) -> str:
    """A video or pattern title as it can be spoken: no brackets, hashtags or emoji."""
    t = re.sub(r"\[[^\]]*\]|\([^)]*\)|#\w+", " ", t or "")
    t = re.sub(r"[^\w\s,.'&:!?+-]", " ", t)
    t = re.sub(r"\s+", " ", t).strip(" -:|,")
    return " ".join(t.split()[:14])


def _twitch_line(t: dict) -> str:
    name, n, viewers = t["name"], t["streams"], t["viewers"]
    many = t.get("more") and n >= 90
    lead = (f"Right now there are more than 100 live {name} streams on Twitch. The top hundred have"
            if many else f"Right now there {'is' if n == 1 else 'are'} {n} live {name} stream{'' if n == 1 else 's'} on Twitch, with")
    if not n:
        return f"Nobody's streaming {name} on Twitch right now."
    text = f"{lead} about {viewers:,} viewers between them"
    if t.get("top"):
        text += f", and the biggest, {t['top']}, has {t['top_viewers']:,}"
    text += "."
    if t.get("small"):
        text += f" {t['small']} of those have fewer than 20 viewers."
    return text


def _videos_line(vids: list) -> str:
    parts = [f"\"{_say_title(v['title'])}\" from {_say_title(v['channel'])}" for v in vids]
    listed = parts[0] if len(parts) == 1 else "; ".join(parts[:-1]) + f"; and {parts[-1]}"
    return f"On YouTube, a few that look good: {listed}."


def _patterns_line(pats: list) -> str:
    lines = []
    for p in pats[:4]:
        bits = [b for b in (p.get("level"), "free" if p.get("free") else "") if b]
        desc = f" ({', '.join(bits)})" if bits else ""
        by = f" by {p['designer']}" if p.get("designer") else ""
        lines.append(f"{_say_title(p['title'])}{by}{desc}")
    listed = lines[0] if len(lines) == 1 else "; ".join(lines[:-1]) + f"; and {lines[-1]}"
    return f"From Ravelry, some popular ones: {listed}. Want more on any of them?"


# Said while Tavily searches (2-3 s of silence otherwise), like "Let me look." for the camera.
# Fits what the user asked and never repeats back to back ("Good question, let me look." every
# other turn sounded canned).
_LOOKUP_LEADS = {
    "news": ["Let me pull up the headlines.", "Okay, checking the news.", "One sec, grabbing the latest."],
    "weather": ["Let me check the forecast.", "Checking the weather.", "One sec, looking at the forecast."],
    "sports": ["Let me check how that went.", "One sec, checking the score.", "Let me look that game up."],
    "general": ["One sec.", "Let me find out.", "Hmm, let me check.", "Let me look into that.",
                "Give me a second.", "Let me see.", "Checking now."],
}
_LEAD_KIND = [
    ("news", re.compile(r"\b(?:news|headlines?|current events|what'?s happening|elections?|vote|votes|"
                        r"ballot|congress|senate|president|governor|mayor|court|war|politic\w*)\b", re.I)),
    ("weather", re.compile(r"\b(?:weather|forecast|rain|snow|temperature|sunny|windy|degrees)\b", re.I)),
    ("sports", re.compile(r"\b(?:game|score|match|won|lost|beat|playoffs?|quarterback|season|team|race)\b", re.I)),
]
_last_lead = ""


def _lookup_lead(text: str = "") -> str:
    global _last_lead
    import random
    kind = next((k for k, rx in _LEAD_KIND if rx.search(text)), "general")
    choices = [c for c in _LOOKUP_LEADS[kind] if c != _last_lead] or _LOOKUP_LEADS[kind]
    _last_lead = random.choice(choices)
    return _last_lead


# Result lists read like someone telling you, in order (so "the second one" still works)
_ORDINALS = ["First", "Next", "Then", "Also", "And", "Plus", "And", "Lastly"]


# ---------------------------------------------------------------- helpers
def load_profile() -> str:
    try:
        return PROFILE_PATH.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""


def _slug(text: str, limit: int = 40) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:limit].rstrip("-") or "note"


_WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
# "tomorrow", "next Sunday", ... unless a date already follows it
_RELATIVE_DAY = re.compile(
    r"\b(day after tomorrow|tomorrow|today|tonight|(?:this |next )?(" + "|".join(_WEEKDAYS) + r"))\b"
    r"(?!\s*\()(?!,?\s+(?:the\s+)?\d)"
    r"(?!,?\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec))",
    re.IGNORECASE,
)


# Notes never hold secrets (save_note): checked in code, not left to the model (the tool's description said so, but
# only the model read it). A password or PIN given with its value, a card number (passes the card check), a bank
# account or routing number, a social security number. "My password manager is great" has no value, so it's fine.
# Where a password is kept isn't the password ("the wifi password is on the fridge", gauntlet Nov 26): only a place, in
# lower-case words, with nothing after it ("on the fridge, it's Bluebell42" and "in capitals: SPARROW" are refused).
_PASS_IS = re.compile(r"\bpass(?:word|code|phrase)\s*(?:is|was|=|:)\s*(?P<rest>\S[^.!?]*)", re.I)
_PLACE_ONLY = re.compile(
    r"(?i:(?:(?:written|stuck|taped|kept|stored|saved|pinned)\s+)?(?:on|in|under|behind|inside|beside|by|near|next to|"
    r"on the back of|at the back of))\s+(?i:the|my|a|our|your)(?:\s+(?!(?:and|but|it|its|is|was|which|that)\b)[a-z]+){1,5}")
_SECRET_WORDS = re.compile(
    r"\bpin(?:\s+(?:number|code))?\s*(?:is|was|=|:)\s*\d"          # "the pin is in the cushion" is sewing
    r"|\b(?:account|routing|acct)\s*(?:number|no\.?|#)?\s*(?:is|:)?\s*\d[\d\s-]{4,}"
    r"|\bsocial\s+security\b[^.]{0,30}\d|\b\d{3}-\d{2}-\d{4}\b", re.I)
_CARD_DIGITS = re.compile(r"\b\d(?:[ -]?\d){12,18}\b")


def _passes_card_check(digits: str) -> bool:
    """The Luhn check every payment card number passes (so a phone number or date rarely looks like one)."""
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch) * (2 if i % 2 else 1)
        total += d - 9 if d > 9 else d
    return total % 10 == 0


def _secret_in(text: str) -> bool:
    """True when a note would hold a password, PIN, card, bank or social security number."""
    t = (text or "").replace("’", "'")
    if _SECRET_WORDS.search(t):
        return True
    if any((rest := m.group("rest").strip()) and not _PLACE_ONLY.fullmatch(rest) for m in _PASS_IS.finditer(t)):
        return True
    return any(_passes_card_check(re.sub(r"\D", "", m.group(0))) for m in _CARD_DIGITS.finditer(t))


# Notes saved and found by code from the user's own words (model output fixes plan, fix 2): in the Nov 23 Granite trial
# the model said "I've saved Jane's birthday" and saved nothing; a model can't be trusted to call the tool. What the words
# ask for is worked out in notes_intent.py, whatever order they come in.
def _save_ask(text: str, before: str = "") -> str | None:
    """The note to save when the user's own words ask for one ('' when they didn't say what), else None.
    before: the user's turn just before, for a turn that is only "save that"."""
    if turnguard.blocks("save", text, before):
        return None                      # never kept as a note, nor said back ("Saved: you want to ...")
    return notes_intent.save_request(text, before)


def _find_ask(text: str) -> str | None:
    """What to look for in the notes when the user asks what they told Othos, else None."""
    return notes_intent.question(text)


def _to_you(text: str) -> str:
    """The user's words said back to them, mid-sentence: "My dentist is Tuesday" -> "your dentist is Tuesday"."""
    swaps = [(r"\bI am\b", "you are"), (r"\bI'm\b", "you're"), (r"\bI've\b", "you've"), (r"\bI'll\b", "you'll"),
             (r"\bI'd\b", "you'd"), (r"\bI\b", "you"), (r"\bmy\b", "your"), (r"\bmine\b", "yours"),
             (r"\bme\b", "you"), (r"\bmyself\b", "yourself"), (r"\bwe\b", "you"), (r"\bour\b", "your")]
    t = text.replace("’", "'")
    for a, b in swaps:
        t = re.sub(a, b, t, flags=re.I)
    return t


def _resolve_dates(text: str, base: datetime) -> str:
    """Pin relative days to real dates, relative to when the note was saved:
    'appointment tomorrow morning' -> 'appointment tomorrow (Sunday, November 8) morning'.
    Safe to run twice: words already followed by '(' are skipped."""
    def sub(m: re.Match) -> str:
        phrase = m.group(1).lower()
        if phrase == "day after tomorrow":
            offset = 2
        elif phrase == "tomorrow":
            offset = 1
        elif phrase in ("today", "tonight"):
            offset = 0
        else:
            offset = (_WEEKDAYS.index(m.group(2).lower()) - base.weekday()) % 7
            if offset == 0 and not phrase.startswith("this"):
                offset = 7  # "Saturday" said on a Saturday means next week
            day = base + timedelta(days=offset)
            return f"{m.group(0)} ({day:%B} {day.day})"
        day = base + timedelta(days=offset)
        return f"{m.group(0)} ({day:%A}, {day:%B} {day.day})"
    return _RELATIVE_DAY.sub(sub, notes_intent.british_days(text, base))


def _clean_tags(tags) -> str:
    tags = str(tags or "").replace("\n", " ").strip()
    return "" if tags.lower() in ("null", "none", "n/a") else tags


def _read_note(path: Path) -> dict:
    try:
        raw = path.read_text(encoding="utf-8")
        meta, body = {}, raw
        if raw.startswith("---"):
            _, head, body = raw.split("---", 2)
            for line in head.strip().splitlines():
                k, _, v = line.partition(":")
                meta[k.strip()] = v.strip()
        saved = datetime.strptime(meta.get("date", "")[:16], "%Y-%m-%d %H:%M")
        return {
            "saved": saved,
            "tags": _clean_tags(meta.get("tags")),
            # also fixes notes saved before dates were resolved
            "text": _resolve_dates(body.strip(), saved),
        }
    except Exception:
        return None


def _when_saved(saved: datetime) -> str:
    return f"saved {saved:%A}, {saved:%B} {saved.day} at {saved:%I:%M %p}".replace(" 0", " ")


# words that say nothing about which note is wanted
_FILLER = set(
    "the and for you your my mine me what whats when where who which have has had do did does "
    "any anything something going got about tell please can could would will with that this "
    "there are is was were been know remember told note notes saved "
    "say said saying mention mentioned anyone ask asked hey othos okay".split()
)
# asking about plans should find appointments and the like
_SYNONYMS = {
    w: ["appointment", "meeting", "plan", "event"]
    for w in ("schedule", "plans", "plan", "calendar", "events", "busy", "agenda", "happening")
}


# ---------------------------------------------------------------- note meanings (embeddings)
# Each note also gets a vector from a small local embedding model in Ollama, so
# "what did I say about the generator?" finds "the Honda needs an oil change"
# even with no word in common. Keyword search still runs and is blended in; if
# Ollama or the model is unavailable, notes search is keyword-only as before.
# Vectors live in brain/note_vectors.json (one entry per note file).
EMBED_MODEL = os.getenv("EMBED_MODEL", "nomic-embed-text")
# How long Ollama keeps a model loaded after a request. Negative = until Ollama
# stops, so neither model reloads mid-conversation (default is 5 minutes).
KEEP_ALIVE = os.getenv("OLLAMA_KEEP_ALIVE", "-1m")
_OLLAMA_ROOT = re.sub(r"/v1/?$", "", os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1"))
# Camera "look": a small local vision model in Ollama. Images go only from the
# browser to the local LiveKit server to this agent to Ollama, all on this laptop.
# The vision model loads when asked to look and unloads after VISION_KEEP_ALIVE.
VISION_MODEL = os.getenv("VISION_MODEL", "moondream:1.8b")
VISION_KEEP_ALIVE = os.getenv("VISION_KEEP_ALIVE", "5m")
VECTORS_PATH = BRAIN_DIR / "note_vectors.json"
SEM_MIN = float(os.getenv("NOTES_SEM_MIN", "0.60"))  # at or above: clearly about it
# Short questions score lower ("what did I say about the backup power?" vs the
# generator note: 0.53, but "car insurance" scores the same). When nothing is
# clearly about it, a best note of at least SEM_FLOOR that stands ahead of the
# next one is offered to the model to judge, instead of the recent notes.
SEM_FLOOR = float(os.getenv("NOTES_SEM_FLOOR", "0.45"))
SEM_MARGIN = float(os.getenv("NOTES_SEM_MARGIN", "0.07"))
_vectors_lock = threading.Lock()


def _note_doc(n: dict) -> str:
    """The text embedded for a note (nomic needs the 'search_document:' prefix)."""
    return f"search_document: {n['text']} {n['tags']}".strip()


def _doc_key(doc: str) -> str:
    return hashlib.sha1(f"{EMBED_MODEL}\n{doc}".encode("utf-8")).hexdigest()[:16]


def _load_vectors() -> dict:
    try:
        return json.loads(VECTORS_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _store_vectors(updates: dict, keep: set | None = None) -> None:
    """Merge {note file name: {key, v}} into the vectors file. keep = names of
    notes that still exist (others are dropped). Written whole, then swapped in."""
    with _vectors_lock:
        data = _load_vectors()
        data.update(updates)
        if keep is not None:
            data = {k: v for k, v in data.items() if k in keep}
        write_atomic(VECTORS_PATH, json.dumps(data))


def _embed_body(texts: list[str]) -> dict:
    return {"model": EMBED_MODEL, "input": texts, "keep_alive": KEEP_ALIVE}


def _embed_sync(texts: list[str], timeout: float = 30) -> list | None:
    try:
        if llm_server.others_enabled():
            # the notes model on its own llama-server (llm_server.py, Dec 18); started here if it isn't running yet
            if not llm_server.other_start("embed", wait=timeout):
                return None
            r = httpx.post(f"{llm_server.other_root('embed')}/v1/embeddings", json={"input": texts}, timeout=timeout)
            r.raise_for_status()
            vecs = llm_server.embeddings_from(r.json())
            return vecs if vecs and len(vecs) == len(texts) else None
        r = httpx.post(f"{_OLLAMA_ROOT}/api/embed", json=_embed_body(texts), timeout=timeout)
        r.raise_for_status()
        return r.json()["embeddings"]
    except Exception as e:
        log.info("embedding unavailable (%s): notes search is keyword-only", e)
        return None


_embed_client = None  # made once per process: setting one up costs ~250 ms here
_embed_start_asked = False  # the notes model is asked to start once per process when a search finds it not running


async def _embed_async(texts: list[str], timeout: float = 3) -> list | None:
    global _embed_client, _embed_start_asked
    try:
        if _embed_client is None:
            _embed_client = httpx.AsyncClient()
        if llm_server.others_enabled():
            try:
                r = await _embed_client.post(f"{llm_server.other_root('embed')}/v1/embeddings", json={"input": texts},
                                             timeout=httpx.Timeout(timeout, connect=0.5))  # local
            except httpx.ConnectError:
                if not _embed_start_asked:      # not running: start it for the next search; this one is keyword-only
                    _embed_start_asked = True
                    asyncio.get_running_loop().run_in_executor(None, llm_server.other_start, "embed")
                raise
            r.raise_for_status()
            vecs = llm_server.embeddings_from(r.json())
            return vecs if vecs and len(vecs) == len(texts) else None
        r = await _embed_client.post(f"{_OLLAMA_ROOT}/api/embed", json=_embed_body(texts),
                                     timeout=httpx.Timeout(timeout, connect=0.5))  # Ollama is local
        r.raise_for_status()
        return r.json()["embeddings"]
    except Exception as e:
        log.info("embedding unavailable (%s): notes search is keyword-only", e)
        return None


def _cosine(a: list, b: list) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def _missing_vectors(notes: list, vectors: dict) -> list:
    """(name, doc, key) for notes with no vector, or one made from older text."""
    out = []
    for name, n in notes:
        doc = _note_doc(n)
        key = _doc_key(doc)
        if vectors.get(name, {}).get("key") != key:
            out.append((name, doc, key))
    return out


# Notes removed by voice (Proposal 1, step 1; the user, Dec 2: "Clear after some days"): moved to deleted\ inside the
# notes folder, named with the time they were removed, and erased DELETED_DAYS later. Every notes reader takes only
# *.md in the notes folder itself, so a removed note is never found or read out.
DELETED_DAYS = 30


def _deleted_dir() -> Path:
    return NOTES_DIR / "deleted"


def _remove_note_file(path: Path, now: datetime | None = None) -> Path:
    """Moves a note to deleted\\ and drops its vector, so the meaning search can't find it; returns where it went."""
    now = now or datetime.now()
    folder = _deleted_dir()
    folder.mkdir(exist_ok=True)
    dest = folder / f"{now:%Y-%m-%d-%H%M%S}--{path.name}"
    os.replace(path, dest)
    _store_vectors({}, keep={p.name for p in NOTES_DIR.glob("*.md")})
    return dest


def _put_back_file(removed: Path) -> Path | None:
    """A removed note back in the notes folder (its vector is made again at the next search); None if it can't be."""
    name = removed.name.partition("--")[2]
    target = NOTES_DIR / name
    if not name or not removed.exists() or target.exists():
        return None
    os.replace(removed, target)
    return target


def _newest_removed() -> Path | None:
    folder = _deleted_dir()
    files = sorted(folder.glob("*--*.md")) if folder.is_dir() else []
    return files[-1] if files else None


# Start clean (Proposal 1, step 1b): every note moved at once into one dated folder in deleted\, so "put my notes back"
# can bring that clean-out back whole. No PIN (Proposal 1 question 2, as proposed): a yes to the count, and undoable.
def _clean_out(paths: list, now: datetime | None = None) -> Path:
    """Moves these notes into deleted\\<time>--clean-out and drops their vectors; returns that folder."""
    now = now or datetime.now()
    folder = _deleted_dir() / f"{now:%Y-%m-%d-%H%M%S}--clean-out"
    folder.mkdir(parents=True, exist_ok=True)
    for p in paths:
        if p.exists():
            os.replace(p, folder / p.name)
    _store_vectors({}, keep={p.name for p in NOTES_DIR.glob("*.md")})
    return folder


def _newest_clean_out() -> Path | None:
    folder = _deleted_dir()
    dirs = sorted(d for d in folder.glob("*--clean-out") if d.is_dir()) if folder.is_dir() else []
    return dirs[-1] if dirs else None


def _put_back_all(folder: Path) -> tuple[int, int]:
    """A clean-out's notes back in the notes folder (vectors made again at the next search); (put back, left there
    because a note of that name is there now)."""
    back = kept = 0
    for p in sorted(folder.glob("*.md")):
        target = NOTES_DIR / p.name
        if target.exists():
            kept += 1
            continue
        os.replace(p, target)
        back += 1
    if not kept:
        try:
            folder.rmdir()
        except OSError:
            pass
    return back, kept


def empty_old_deleted(days: int = DELETED_DAYS, now: datetime | None = None) -> int:
    """Erases removed notes more than `days` old (by the removal time in their name, or their clean-out folder's);
    returns how many. A name without that time is left alone."""
    folder = _deleted_dir()
    if not folder.is_dir():
        return 0
    cutoff = (now or datetime.now()) - timedelta(days=days)
    gone = 0
    for p in [*folder.glob("*--*.md"), *(d for d in folder.glob("*--clean-out") if d.is_dir())]:
        try:
            removed = datetime.strptime(p.name[:17], "%Y-%m-%d-%H%M%S")
        except ValueError:
            continue
        if removed >= cutoff:
            continue
        if p.is_dir():
            for f in p.glob("*.md"):
                f.unlink(missing_ok=True)
                gone += 1
            try:
                p.rmdir()                # only notes are erased: a folder holding anything else stays
            except OSError:
                pass
        else:
            p.unlink(missing_ok=True)
            gone += 1
    return gone


def backfill_note_vectors() -> int:
    """Embed every note that has no vector yet; drop vectors of deleted notes; erase removed notes past their days.
    Runs in the background when the worker starts. Returns notes embedded."""
    try:
        if erased := empty_old_deleted():
            log.info("erased %d removed note(s) older than %d days", erased, DELETED_DAYS)
    except OSError as e:
        log.info("removed notes not emptied: %s", type(e).__name__)
    notes = [(p.name, n) for p in NOTES_DIR.glob("*.md") if (n := _read_note(p))]
    missing = _missing_vectors(notes, _load_vectors())
    done = {}
    for i in range(0, len(missing), 32):
        batch = missing[i:i + 32]
        vecs = _embed_sync([doc for _, doc, _ in batch])
        if vecs is None:
            break
        done.update({name: {"key": key, "v": v} for (name, _, key), v in zip(batch, vecs)})
    _store_vectors(done, keep={name for name, _ in notes})
    if done:
        log.info("embedded %d note(s) for meaning search", len(done))
    return len(done)


def _warm_models() -> None:
    """Load both models in Ollama and keep them loaded (runs in a background
    thread at worker start, so it never holds up a call)."""
    try:
        if llm_server.enabled():
            # the conversation runs on llama-server (llm_server.py): start it; Ollama keeps notes search and the camera
            if not llm_server.start(llm_server.model_name()):
                log.warning("llama-server isn't running: calls can't get replies until it does (voice-llm.json)")
            elif not llm_server.others_enabled():
                # Ollama's own copy of the same model would stay loaded (keep_alive -1m) and double the memory
                httpx.post(f"{_OLLAMA_ROOT}/api/generate", timeout=30,
                           json={"model": llm_server.model_name(), "keep_alive": 0})
        else:
            httpx.post(f"{_OLLAMA_ROOT}/api/generate", timeout=60,
                       json={"model": llm_server.model_name(), "keep_alive": KEEP_ALIVE})
        if not backfill_note_vectors():
            _embed_sync(["search_query: warm up"])
    except Exception as e:
        log.info("model warm-up skipped: %s", e)


# Tools only code calls: the gate may allow them (code's own notes search checks for "search_notes"), but the model is
# never handed them (speed of tool turns, Nov 26: their definitions cost 11-30 s of reading a turn)
_CODE_ONLY_TOOLS = frozenset({"save_note", "search_notes"})


# ---------------------------------------------------------------- tool-call leak guard
# Small local models sometimes write a tool call as plain text, e.g.
#   "name": "search_notes", "parameters": {"query": "..."}}
# instead of making a real call. Unchecked, the voice reads that aloud.
log = logging.getLogger("othos")
# A tool name said as a word at the start of a reply, on a turn with no tools:
# "Save_note Yam would be funnier." (live call 04:23) -> "Yam would be funnier."
# (only the underscore names: "look" is an ordinary word, as in "Look at that!")
_TOOL_WORD = re.compile(r"^\s*(?:save_note|search_notes|web_search|more_results)\b[\s:(\"']*", re.I)
_LEAK_START = re.compile(r'^\s*[\[{]?\s*"?(name|function|tool_call)"?\s*[:=]', re.IGNORECASE)
_LEAK_CHECK_CHARS = 12  # characters held back before deciding it is normal speech
# Replies that say Othos is searching right now. On a turn with no search, a reply is held back only while it could
# still turn out to be one of these, so "I'm glad..." or "Let me think" is spoken at once.
_CLAIMS = ("let me check", "let me look", "let me search", "let me see if i can find", "let me find", "let me google",
           "let me do a search", "let me do a web search", "let me do a quick search", "let me do a quick web search",
           "i'll search", "i'll check", "i'll look that up", "i'll look it up", "i'll do a search", "i'll do a web search",
           "i'll do a quick search", "i'll do a quick web search", "i'll run a search", "i'll run a web search",
           "i'll run a quick search", "i will search", "i will check", "i will do a web search", "i'm searching",
           "i'm checking", "i'm looking that up", "i'm looking it up", "searching now", "searching for", "checking now",
           # said as done, with nothing searched (Nov 19, 13:34: "I've looked up some options for you" after a yes)
           "i've looked up", "i have looked up", "i've searched", "i have searched", "i've done a search",
           "i've done a web search", "i've run a search",
           # Dec 16 call: "I've looked it up for you." with nothing searched
           "i've looked it up", "i've looked that up", "i have looked it up", "i have looked that up", "i looked it up",
           "i looked that up",
           # Dec 8 and Dec 9 calls: "I'll keep looking.", "I was just re-running my search.", "I'll try to find the
           # current prices for you." with nothing searched (Proposal 4 A1)
           "i'll try to find the current", "i'll try to find the latest", "i'll try to find the prices",
           "i'll try to look that up", "i'll try to look it up", "i'll try to search", "i'll keep looking",
           "i'll keep searching", "i'm going to look that up", "i'm going to look it up", "i'm going to search",
           "i was just re-running my search", "i'm re-running my search",
           # Dec 10 fresh sentences: "Let me try that search again."
           "let me try that search", "let me try the search", "let me run that search", "let me run the search")
# words before a claim that don't change it: "Okay, hang on, I'm searching now." (Dec 10: "Hang on," hid the claim)
_LEADS = ("okay", "ok", "sure", "alright", "all right", "bear with me", "i'm still looking") + tuple(
    f"{a} {b}" for a in ("one", "just a", "give me a", "hang on a", "hold on a") for b in ("moment", "second", "minute"))
_CLAIM_LEAD = re.compile(r"^(?:(?:ok(?:ay)?|sure|alright|all right|no|bear with me|"
                         r"(?:hang|hold) on(?: a (?:moment|second|sec|minute))?|"
                         r"(?:one|just a|give me a) (?:moment|second|sec|minute))\b\W*)+")
# "I'm looking... Emma is ..." (Dec 9 23:52 call, nothing searched); "I'm looking forward" / "I'm looking." are not
_LOOKING = re.compile(r"i'm (?:still )?looking\b")


def _claim_state(held: str, final: bool = False) -> str:
    """'yes' (the reply claims a lookup), 'maybe' (it still could) or 'no'. final: nothing more of the reply is coming."""
    t = re.sub(r"\s+", " ", held.replace("’", "'").lower()).lstrip(" \t\n\"'.,!?-")
    if t and any(w.startswith(t) for w in _LEADS):
        return "maybe"
    t = _CLAIM_LEAD.sub("", t)
    if t and not final and any(w.startswith(t) for w in _LEADS):
        return "maybe"           # "Okay, h" may be "Okay, hang on, ..."
    if searchgate.not_a_promise(t):
        return "no"              # "I'll check in with you later", "Let me find the right words"
    if m := _LOOKING.match(t):
        rest = t[m.end():].lstrip()
        if not rest or (rest == "." and not final):
            return "yes" if final else "maybe"   # "." may be the start of "..."
        if rest[0] in ",…-—:;" or rest.startswith(".."):
            return "yes"
    for c in _CLAIMS:
        if t.startswith(c) and (len(t) == len(c) or not t[len(c)].isalnum()):
            return "maybe" if not final and searchgate.promise_unclear(t, c) else "yes"
    return "maybe" if any(c.startswith(t.rstrip()) for c in _CLAIMS) and not t.endswith((".", "!", "?")) else "no"


# llama3.2 sometimes starts a reply with its own role label: "assistant\n\nHello..."
_ROLE_PREFIX = re.compile(r"^\s*assistant\s*:?\s*\n+", re.IGNORECASE)
_ROLE_ONLY = re.compile(r"^\s*assistant\s*[:.!]?\s*$", re.IGNORECASE)  # checked once the reply has ended


# The model said "Good morning" at 12:19 AM even with the time in its
# instructions (by the clock it is morning), so code picks the phrase.
_TIME_GREETING = re.compile(r"\bgood (morning|afternoon|evening|day)\b", re.I)


def _greeting_for(hour: int) -> str:
    if 5 <= hour < 12:
        return "Good morning"
    if 12 <= hour < 17:
        return "Good afternoon"
    if 17 <= hour < 22:
        return "Good evening"
    return "Hello"  # late at night


_OPENING_ASKS = ("How's it going?", "How's your day going so far?", "What's new?", "How are things?")


def _opening_line(hour: int, name: str | None, pick: int | None = None) -> str:
    """The call's first words, by code: 'Good afternoon, Sam. How's it going?'"""
    import random
    asks = _OPENING_ASKS if 5 <= hour < 22 else ("How's it going?", "What's new?", "How are things?")   # no "so far" late at night
    ask = asks[pick % len(asks)] if pick is not None else random.choice(asks)
    return f"{_greeting_for(hour)}{', ' + name if name else ''}. {ask}"


def _fix_greeting(text: str, hour: int | None = None) -> str:
    phrase = _greeting_for(datetime.now().hour if hour is None else hour)
    return _TIME_GREETING.sub(lambda m: phrase if m.group(0)[0].isupper() else phrase.lower(), text)


# A plain thank-you or goodbye, with nothing else asked. Anything longer, or
# with a question or request in it, still goes to the model.
_THANKS = re.compile(r"\b(thank you|thanks|thank u|cheers|much appreciated|appreciate it)\b", re.I)
_ASKS_SOMETHING = re.compile(
    r"\?|\b(what|which|who|where|when|why|how|can|could|would|will|please|but|tell|search|look|find|"
    r"remember|remind|save|note|more|next)\b", re.I)
_THANKS_REPLIES = ["You're welcome!", "Happy to help!", "Anytime!"]
_quick_turn = 0


_WHATS_UP_REPLIES = ["Not much on my end, just here and ready to help. What's on your mind?",
                     "All quiet here. What can I do for you?",
                     "Not much, just ready when you are. What's up with you?"]
_HOW_ARE_YOU_REPLIES = ["I'm doing well, thanks for asking! How about you?",
                        "All good here, thanks! How are you doing?",
                        "Doing great, thanks! How's your day going?"]


# "Othos, stop." (heard as "Oh, this stop." on the 8:48 AM call), "never mind", "that's enough"
_STOP = re.compile(
    r"^\W*(?:(?:oh|ok|okay|hey|um|uh|othos|otis|osos|azus|azis|this|please|just|alright|all right)\W+)*"
    r"(?:stop(?: talking| it| that| there)?|never ?mind|that'?s (?:enough|fine)|enough|cancel(?: that)?|"
    r"forget it|quiet|shh+|hush|hold on|wait)(?:\W+(?:please|othos|thanks|thank you))*\W*$", re.I)


# After Othos asks how the user is: "Well, thank you." got "Happy to help!" (9:05 AM call)
_ASKED_HOW = re.compile(r"\bhow(?:'s| is| are| was)\b[^?]*\b(?:you|your|day|morning|afternoon|evening|"
                        r"going|doing|shaping|starting)\b[^?]*\?\s*$", re.I)
_DOING_WELL = re.compile(
    r"^\W*(?:(?:oh|yeah|yes|it'?s|i'?m|we'?re|all|so far)\W+)*(?:(?:going|doing|been|pretty|very|really|quite|so)\W+)*"
    r"(?:well|good|great|fine|okay|ok|alright|not bad|so good|wonderful|excellent)\b", re.I)
_GLAD_REPLIES = ["Glad to hear it! What's on your mind?", "Good to hear. What can I do for you?",
                 "Nice. What are you up to?"]
# "Okay. I'm a little tired." got "Good to hear." (12:07 PM call)
_NOT_WELL = re.compile(r"\b(?:tired|exhausted|sleepy|worn out|sick|ill|unwell|rough|bad|awful|terrible|"
                       r"stressed|sad|down|meh|so-so|not (?:great|good|well|so good|the best)|could be better|"
                       r"hurts?|headache|sore|achy|cold|grumpy|cranky|frustrated|anxious|overwhelmed)\b", re.I)
_SORRY_REPLIES = ["Sorry to hear that. Anything I can do to make it easier?",
                  "Ah, that's rough. Want to take it easy, or is there something I can help with?",
                  "Sorry you're feeling that way. I'm here if you need anything."]
# "That's everything you found?" after "That's everything I found." got "I don't know what else to say."
_ALL_FOUND_Q = re.compile(r"^\W*(?:is\s+)?(?:that'?s|that is|is that)\s+(?:everything|all|it)\b", re.I)
# "No." to "Want to hear more?" / "Want the headlines?" went to the model (9:05 AM call)
_ASKED_MORE = re.compile(r"\b(?:want to hear more|want the headlines|want me to keep going|"
                         r"want (?:me to read )?(?:more|the rest))\?\s*$", re.I)
_NO_WORD = re.compile(r"\b(?:no|nope|nah|naw|enough|not now|not right now|i'm good|we're good|that'll do|that's (?:it|all|plenty)|no more|stop)\b", re.I)
# every word of a no is one of these, so a no that asks for something else ("No, look up red thread instead.") still does it
_NO_WORDS = frozenset(
    "no nope nah naw not now right i'm we're you're i i've that that's that'll it's it'll is this it do all plenty enough more stop for me us you "
    "thanks thank cheers ta mate love dear pal dude ok okay oh ah aw well um uh hmm so god jesus christ hell fuck fucking damn bloody shit bugger of "
    "good fine grand great done please othos really honestly just heard think then yet today tonight can there needed need leave skip alright "
    "anymore the moment at".split())


def _says_no(text: str) -> bool:
    """A no and nothing else, in any words ("Okay. No.", "Hell no.", "No, you're grand.")."""
    t = (text or "").replace("\u2019", "'").lower()
    words = re.findall(r"[a-z0-9']+", t)
    return (len(words) <= 10 and "?" not in t and all(w in _NO_WORDS for w in words) and bool(_NO_WORD.search(t))
            and not re.search(r"(?<!no )(?<!any )\bmore\b|\bnot (?:good |really )?enough\b", t))      # "That's all good, more please."


_NO_THANKS = re.compile(r"^\W*(?:no|nope|nah|no thanks|no thank you|not now|that'?s all|i'?m good|"
                        r"that'?s (?:it|enough))\W*(?:othos|thanks|thank you)?\W*$", re.I)
# a turn that's only a filler word ("Also,") while the user gathers their thoughts
_FILLER_ONLY = re.compile(r"^\W*(?:also|and|so|um+|uh+|hmm+|er+|well|but|oh|like|okay so|ok so|"
                          r"othos|otis|orthos|othus)\W*$", re.I)


# A turn cut off mid-question: it ends on a word that can't end a sentence and has no closing mark ("What are its",
# Nov 19 call: the rest, "last two task results?", came as its own turn and neither half was understood)
_CUT_OFF = re.compile(r"\b(?:its|the|a|an|my|your|our|their|of|with|and|or|but|from|some|any|if|because|than|into|"
                      r"to|about|for|whether|which|whose|what|why|how|when|where|who)\s*,?\s*$"
                      r"|\b(?:can|could|shall|should|will|would|do|does|did|may|might)\s+(?:we|you|i|they)\s*,?\s*$"
                      r"|\b(?:what|who|where|when|why|how|which)\s+(?:is|was|are|were|do|does|did|can|could|would|should|will|has|have|had)"
                      r"\s*,?\s*$",
                      re.I)   # the second half: "Okay. Can we" (Nov 19, 13:34: answered with "Sorry, I didn't catch...")


# "I do, though, have": someone + do/also/still... + have/need/want, then nothing (Nov 24 call: answered by the model,
# and the rest came as its own turn). Not "That's all I have" (a word before says what), not "No, I really have".
_HAVE_CUT = re.compile(r"(?P<who>\b(?:\w+ and i|i|we|they|he|she|you))\s+"
                       r"(?:(?:do|did|also|still|really|actually|just|definitely|though|um+|uh+)\s*,?\s*){1,3}"
                       r"(?:have|has|had|need|needs|needed|want|wants|wanted|got)\s*,?\s*$", re.I)
_HAVE_SAYS_WHAT = {"what", "all", "whatever", "everything", "anything", "that", "which", "where", "how"}
_SHORT_ANSWER = re.compile(r"^(?:yes|no|yeah|yep|yup|nope|nah)$", re.I)


def _have_cut(t: str) -> bool:
    m = _HAVE_CUT.search(t)
    if not m:
        return False
    before = re.split(r"[.?!]", t[:m.start("who")])[-1]      # this sentence, up to the speaker
    words = re.findall(r"[\w']+", before.lower())
    if words and words[-1] in _HAVE_SAYS_WHAT:
        return False
    return not (len(words) == 1 and _SHORT_ANSWER.match(words[0]))


def _dangling(text: str) -> bool:
    """True for a turn the user hasn't finished ("What are its", "Can you tell me about the", "I do, though, have")."""
    t = (text or "").strip()
    return bool(t) and not re.search(r"[.?!]\W*$", t) and bool(_CUT_OFF.search(t) or _have_cut(t))


def _filler_turn(text: str, pending: list[str]) -> str | None:
    """A turn that's only "Oh," / "Also,": 'silent' (the user is still talking), or 'answer_pending' when the turn
    before it is still unanswered (Nov 18: the user's "Oh," dropped the reply to Sam's "Hello, Othos. How are you?").
    None when it isn't a filler-only turn."""
    if not _FILLER_ONLY.match(text.strip()):
        return None
    real = [p for p in pending if not _FILLER_ONLY.match(p.strip())]   # "Also," then "um": still waiting
    if real and re.match(r"^\W*othos\W*$", _as_othos(text).strip(), re.I):
        return "name"      # "Othos." said to stop it: never a reason to go back over the turn before (Dec 17 call)
    return "answer_pending" if real else "silent"


_PRESENCE = re.compile(r"\b(?:are you (?:still )?(?:there|listening|awake)|(?:can|do) you hear me)\b", re.I)
# "Can you give me the opening hours for ...?": a thing asked for, though no question word
_ASKS_FOR_THING = re.compile(r"\b(?:can|could|would|will) you (?:please )?(?:give|get|tell|show|find) me (?=(?:the|a|an|some)\b)",
                             re.I)


def _earlier_question(chat_ctx, consented: bool = True) -> str | None:
    """The search query for the user's last real question before this turn (skipping "Please do." and "Go ahead."),
    or None. For a yes to Othos's own "Can I look that up?" (Nov 19 call: "Please do" never searched).
    A short fragment between ("Plant nurseries.", said to sharpen the question) is skipped and added to the query
    (Nov 19, 13:33: the walk stopped at the fragment, found nothing, and no search ran).
    consented=False: nobody said yes (the model only promised a lookup), so nothing private is looked back to."""
    fragments: list[str] = []
    for i in reversed(chat_ctx.items[:-1]):
        if not (isinstance(i, llm.ChatMessage) and i.role == "user"):
            continue
        said = (i.text_content or "").strip()
        if not said or _YES_ONLY.match(said) or _FILLER_ONLY.match(said):
            continue
        # self-harm and this computer: not searched, whoever says yes (this computer is answered from this PC); private
        # only with a yes
        if turnguard.blocks("search_earlier", said, skip=frozenset({"private"}) if consented else frozenset()):
            return None
        if _PRESENCE.search(said):
            continue   # "Are you there?" asks nothing to look up (Dec 16 call: a yes searched it)
        q = _searchable(said, chat_ctx)
        if q:
            if not consented and searchgate.why_not(said):
                return None
            extra = " ".join(re.sub(r"[.?!,]+$", "", f).strip() for f in reversed(fragments))
            return f"{extra} {q}".strip() if extra else q
        if _ABOUT_OTHOS.search(said) and _QUESTION.search(said):
            continue   # "What resource did you pull that from?": about Othos, not the topic (Nov 20, 7:52 call)
        if len(said.split()) <= 5:
            fragments.append(said)
            continue
        return None
    return None


# "The topic we were just talking about." to "What would you like me to search for?" (Nov 24 call: searched nothing)
_SAME_TOPIC = re.compile(
    r"^\W*(?:(?:um|uh|well|okay|ok|just|oh)\W+)*(?:(?:the|that|this) (?:(?:same|last|first) )?(?:topic|subject|thing|question)"
    r"(?: (?:that )?(?:we(?:'re| were)|you(?:'re| were)|i(?:'m| was)) (?:just )?(?:talking|asking|discussing|speaking)(?: about)?| i (?:just )?asked(?: about)?)?|"
    r"what (?:we(?:'re| were)|i(?:'m| was)) (?:just )?(?:talking|asking|discussing)(?: about)?|what i (?:just )?asked(?: about)?)\W*$", re.I)


def _same_topic_question(chat_ctx) -> str | None:
    """The user's last real question before this turn, as a query, for "the topic we were just talking about". Unlike
    _earlier_question, short answers given in between ("It's about the size of a quarter.") are passed over, at most four;
    nothing private, about self-harm or this computer is looked back to. Never past a web search: that question was
    answered (Dec 9 call: a "Yes." to "Can I check the prices?" searched the weather asked two minutes before)."""
    passed = 0
    for i in reversed(chat_ctx.items[:-1]):
        if isinstance(i, llm.FunctionCall) and i.name == "web_search":
            return None
        if not (isinstance(i, llm.ChatMessage) and i.role == "user"):
            continue
        said = (i.text_content or "").strip()
        if turnguard.blocks("search_earlier", said):
            return None
        if said and not _YES_ONLY.match(said) and (_QUESTION.search(said) or _SEARCH_WORDS.search(said)) and (
                q := _searchable(said, chat_ctx)):
            return q
        passed += 1
        if passed > 4:
            return None
    return None


def _searchable(said: str, chat_ctx) -> str | None:
    """The search query for a turn that asks something ("Any new businesses in X?"), or None for small talk, so a
    promised lookup never searches "It's a sunny morning"."""
    said = _heard(_as_othos(said))
    if not (_QUESTION.search(said) or _SEARCH_WORDS.search(said) or _LOCAL_NEW.search(said) or _DEFINITION.search(said)
            or _ASKS_SEARCH.search(said) or _ASKS_FOR_THING.search(said)):
        return None
    return _query_from(_ASKS_FOR_THING.sub("", said), chat_ctx)


def _offered_lookup(chat_ctx) -> bool:
    """Othos's last reply offered to look something up, or said it would."""
    said = next((i.text_content or "" for i in reversed(chat_ctx.items[:-1])
                 if isinstance(i, llm.ChatMessage) and i.role == "assistant"), "")
    return bool(_OFFERS_LOOKUP.search(said))


# what Othos's own offer said it would look up: "Would you like me to search for more specific information on plants
# for dappled shade?" -> "plants for dappled shade" (Nov 20 call: the user's "Yes." searched nothing)
_OFFER_TOPIC = re.compile(
    r"\b(?:search(?:\s+the\s+web)?\s+for|look\s+up|look\s+into|find(?:\s+out)?(?:\s+more)?\s+about|check\s+on|"
    r"(?:information|info|details|recommendations|suggestions)\s+(?:on|about|for))\s+"
    r"(?:(?:some|more|specific|detailed|the\s+latest|current)\s+)*(?:(?:information|info|details)\s+(?:on|about)\s+)?"
    r"(?P<t>[^.?!]{3,90})", re.I)
_OFFER_TAIL = re.compile(r"\s+(?:for you|if you(?:'d| would) like|if you want|online|on the web|right now|now)\b.*$",
                         re.I)


_REMIND = re.compile(r"\bremind me\b|\breminder\b", re.I)


def _user_before(chat_ctx) -> str:
    """The user's turn just before this one ("I have a vet appointment." then "Can you save that?")."""
    return next((i.text_content or "" for i in reversed(chat_ctx.items[:-1])
                 if isinstance(i, llm.ChatMessage) and i.role == "user"), "")


def _last_said(chat_ctx) -> str:
    """Othos's last reply before this turn."""
    return next((i.text_content or "" for i in reversed(chat_ctx.items[:-1])
                 if isinstance(i, llm.ChatMessage) and i.role == "assistant"), "")


def _last_reply_searched(chat_ctx) -> bool:
    """Did Othos's last reply come from a search (a tool result between the user's question and that reply)?"""
    seen_reply = False
    for i in reversed(chat_ctx.items[:-1]):
        if isinstance(i, llm.ChatMessage) and i.role == "assistant":
            seen_reply = True
        elif isinstance(i, llm.FunctionCallOutput) and seen_reply:
            return True
        elif isinstance(i, llm.ChatMessage) and i.role == "user" and seen_reply:
            return False
    return False


# Othos asked what to search ("I haven't looked anything up yet. What would you like me to search for?")
_ASKED_WHAT_TO_SEARCH = re.compile(r"\bwhat (?:would you like|do you want|should|shall) (?:me to |i )?(?:search|look up|"
                                   r"look for|find)\b", re.I)
_NOTHING_TO_SEARCH = re.compile(r"^\W*(?:no|nope|nothing|never ?mind|forget (?:it|about it)|not now|that's (?:ok|okay|"
                                r"fine|all)|it's (?:ok|okay|fine)|skip it)\b", re.I)
# "Can you cite your source on that?", "Where did you get that?" (Nov 20, 8:47 call)
_ASKS_WHERE_FROM = re.compile(r"\b(?:cite (?:your|the|a|any) sources?|(?:what(?:'s| is| was| are)|which (?:is|was)) (?:your|the) "
                          r"sources?|where did you (?:get|find|hear|learn|read|pull|see) (?:that|this|it)|what (?:resource|"
                          r"source|website|site) did you|sources? (?:on|for) that|how do you know (?:that|this))\b", re.I)


# "What did you find?", "Read me that search", "What did you save?" after "save it for later" (Decision 2, Nov 22)
_ASKS_SAVED = re.compile(r"\bwhat did you (?:find|save|get)\b|\b(?:read|tell) me (?:that|the|what you) "
                         r"(?:search|results?|found|saved)\b|\bwhat(?:'s| is| was) in (?:that|the) search\b", re.I)


def _bare_topic(text: str) -> str | None:
    """A turn that is only a topic ("Broadforks."), as a query; None for anything longer than a few words."""
    t = re.sub(r"^\W*(?:(?:um|uh|well|okay|ok|so)\W+)*(?:othos\W+)?", "", _as_othos(text or ""), flags=re.I)
    t = re.sub(r"[\s.!?,]+$", "", t).strip()
    words = re.findall(r"[\w'-]+", t)
    if not words or len(words) > 6 or _PERSONAL.search(t) or _REFERS_BACK.fullmatch(t):
        return None
    return t


def _offer_topic(chat_ctx) -> str | None:
    """The topic Othos named in its last reply's offer to look something up, or None."""
    said = next((i.text_content or "" for i in reversed(chat_ctx.items[:-1])
                 if isinstance(i, llm.ChatMessage) and i.role == "assistant"), "")
    if not _OFFERS_LOOKUP.search(said):
        return None
    found = [m.group("t") for m in _OFFER_TOPIC.finditer(said)]
    for t in reversed(found):                      # the offer itself usually comes last
        t = _OFFER_TAIL.sub("", t).strip(" ,;:")
        if len(re.findall(r"\w+", t)) >= 2 and not re.fullmatch(r"(?i)(?:it|that|this|anything|something|more)\b.*", t):
            return t
    return None


# "Othos, what happened to your search?": only that question, as a whole turn, is answered from what really happened
# (it never starts a search). Wider wordings took "The jar lid, it's stuck" and "sources for the last search" too
# (Nov 21 handoff check); widen this only with tests/test_should_not_trigger.py passing.
_ASKS_SEARCH_STATUS = re.compile(
    r"^\W*(?:(?:othos|osos|okay|ok|so)\W+)*what(?:'s| has| is)? happen(?:ed|ing) (?:to|with) (?:your|the|that) "
    r"(?:last )?search(?:\W+othos)?\W*$", re.I)


_NAMES_SEARCH = re.compile(r"\b(?:search(?:ed|ing)?|googl\w+|online|look(?:ed|ing)? (?:it|that|this|them) up)\b", re.I)
_POINTS_AT_SEARCH = re.compile(r"\bwith (?:that|it)\W*$|\bwhat did you (?:find|turn up)\W*$", re.I)


def _asks_search_status(text: str) -> bool:
    return bool(_ASKS_SEARCH_STATUS.match(text or ""))


SOURCE_LOOKBACK_TURNS = 3   # "cite your source" can mean a search this many of the user's turns back


def _searched_lately(chat_ctx, turns: int) -> bool:
    """A web search ran within the user's last `turns` turns (not counting this one)."""
    seen = 0
    for i in reversed(chat_ctx.items[:-1]):
        if isinstance(i, llm.FunctionCall) and i.name == "web_search":
            return True
        if isinstance(i, llm.ChatMessage) and i.role == "user":
            seen += 1
            if seen >= turns:
                return False
    return False


def _search_status(chat_ctx) -> str:
    """What really happened to Othos's last search on this call, in plain words, ending with an offer a yes can
    search (_offer_topic reads "search for X")."""
    outputs = {i.call_id: i for i in chat_ctx.items if isinstance(i, llm.FunctionCallOutput)}
    call = next((i for i in reversed(chat_ctx.items) if isinstance(i, llm.FunctionCall) and i.name == "web_search"),
                None)
    if call is None:
        topic = _earlier_question(chat_ctx)
        return ("I haven't run a search on this call yet. " +
                (f"Would you like me to search for {topic.rstrip('?.!')}?" if topic
                 else "What would you like me to search for?"))
    try:
        q = str(json.loads(call.arguments or "{}").get("query") or "").strip().rstrip("?.!")
    except (ValueError, AttributeError):
        q = ""
    out = outputs.get(call.call_id)
    if not q:
        return "My last search didn't go through. What would you like me to search for?"
    if out is None or out.is_error:
        return f"My search for {q} didn't go through: it failed before it could run. Would you like me to search for {q} now?"
    return (f"My last search was for {q}, and what I told you came from it. If that wasn't what you wanted, "
            "what would you like me to search for?")


READ_OUT_NOTE ="(Read out to the user word for word: see the next reply.)"


def _for_model(chat_ctx):
    """The conversation as the model reads it: a tool result that Othos then read out word for word (code-worded
    search results) isn't sent twice; the reply holds the words (Nov 21, 00:51 call: each readout was read twice).
    Decided from the items alone, so every turn sends the same text and llama-server's cache keeps matching."""
    items = chat_ctx.items
    swap = {}
    for n, item in enumerate(items):
        if not isinstance(item, llm.FunctionCallOutput) or item.is_error or len(item.output or "") < 40:
            continue
        reply = next((i for i in items[n + 1:] if isinstance(i, llm.ChatMessage)), None)
        if reply is None or reply.role != "assistant":
            continue
        said = " ".join((reply.text_content or "").split())
        if len(said) >= 15 and " ".join(item.output.split()).startswith(said):   # whole, or cut off by the user
            swap[n] = item.model_copy(update={"output": READ_OUT_NOTE})
    if not swap:
        return chat_ctx
    ctx = chat_ctx.copy()
    ctx.items[:] = [swap.get(n, item) for n, item in enumerate(items)]
    return ctx


SELF_CHECK_MEMORY_S = 600  # "Could you expand on that?" is about the self-check for this long after it
SEARCH_SILENCE_S = 3.0     # a turn that may search says "One moment." after this long with nothing from the model
SHOW_THINKING_AFTER_S = 1.6  # ...and once that's been said, the screen shows "thinking" while the model still works
_SILENT = object()


def _has_words(chunk) -> bool:
    if isinstance(chunk, str):
        return bool(chunk.strip())
    if isinstance(chunk, llm.ChatChunk) and chunk.delta:
        return bool((chunk.delta.content or "").strip() or chunk.delta.tool_calls)
    return False


async def _say_if_silent(stream, wait: float):
    """The model's stream, with _SILENT put in once if nothing with words (or a tool call) came within `wait` s."""
    it = stream.__aiter__()
    deadline = time.monotonic() + wait
    waiting = True                  # no words yet, and the filler not said yet
    nxt = None
    try:
        while True:
            nxt = asyncio.ensure_future(it.__anext__())
            if waiting:
                done, _ = await asyncio.wait({nxt}, timeout=max(0.0, deadline - time.monotonic()))
                if not done:
                    waiting = False
                    yield _SILENT
            try:
                chunk = await nxt
            except StopAsyncIteration:
                return
            nxt = None
            if waiting and _has_words(chunk):
                waiting = False
            yield chunk
    finally:
        if nxt is not None and not nxt.done():
            nxt.cancel()


_ASKS_OPENER = re.compile(r"^\W*(?:(?:hey|hi|ok|okay|so|and|but|also|well)\W+)*(?:othos\W+)?(?:(?:can|could|would|will|"
                          r"do|does|did|is|are|should|tell|show|find|give)\b)", re.I)


def _whole_question(text: str) -> bool:
    """A turn that asks something complete by itself ("Othos, what's the best soil mix for raised beds?"), so a cut-off
    start just before it was abandoned, not continued ("What are its" + "last two task results?" stays joined)."""
    t = _as_othos(text or "").strip()
    if len(re.findall(r"\w+", t)) < 4 or _dangling(t):
        return False
    return bool(_QUESTION_OPENER.match(t) or _ASKS_OPENER.match(t))


def _unanswered(chat_ctx) -> list[str]:
    """What the user side said since Othos last spoke, oldest first, without this turn."""
    out: list[str] = []
    for i in reversed(chat_ctx.items[:-1]):
        if isinstance(i, llm.ChatMessage):
            if i.role == "assistant":
                break
            if i.role == "user":
                out.insert(0, i.text_content or "")
    return out


# ---------------------------------------------------------------- a guest in the room (Nov 18: Sam on speakerphone)
# One microphone can't tell voices apart, so a guest is known from the introduction. While a guest is there, Othos
# answers only when someone says its name or right after it asked something: the two of them talking to each other
# ("He's still thinking.", "Do I say hello?") cut off every reply and got none of their own.
_G = holdon.NAME_RX
_GUEST_IN = re.compile(
    rf"\b(?i:my)\s+(?i:{holdon.RELATION_RX})\s+(?P<a>{_G})(?:\s+(?i:is)|'s)\s+(?i:here|with me|on the phone|on speaker|"
    rf"joining us|meeting you|listening)\b|"
    rf"\b(?P<b>{_G})(?:\s+(?i:is)|'s)\s+(?i:here with me|on the phone with me|on speaker|joining us|meeting you)\b|"
    rf"\b(?i:this is my)\s+(?i:{holdon.RELATION_RX})\s+(?P<c>{_G})\b|"
    rf"\b(?i:say hi to|say hello to)\s+(?:(?i:my)\s+(?i:{holdon.RELATION_RX})\s+)?(?P<d>{_G})\b|"
    rf"^\W*(?:(?i:othos)\W+)?(?i:meet)\s+(?:(?i:my)\s+(?i:{holdon.RELATION_RX})\s+)?(?P<e>{_G})\b")
_ADDRESSED = re.compile(r"\b(?:othos|osos|otis|orthos|othus)\b", re.I)


def _guest_intro(text: str) -> str | None:
    """The guest's name when this turn introduces someone ("my friend Sam is meeting you"), else None."""
    for m in _GUEST_IN.finditer(text):
        name = next((g for g in m.groups() if g), None)
        if name and holdon.name_ok(name):
            return name
    return None


def _guest_left(text: str, guest: str) -> bool:
    """'Sam had to go', 'Sam's gone', 'Bye, Sam!'."""
    g = re.escape(guest)
    return bool(re.search(rf"\b{g}(?:'s|\s+(?:has|is))?\s+(?:gone|left|off the phone|hung up)\b|"
                          rf"\b{g}\s+(?:had to go|has to go|had to leave|has to leave|hung up)\b|"
                          rf"\b(?:bye|goodbye|see you),?\s+{g}\b", text, re.I))


def _addressed(text: str) -> bool:
    """Someone said Othos's name (speech-to-text's usual mishearings included)."""
    return bool(_ADDRESSED.search(_as_othos(text)))


def _guest_turn(text: str, guest: str | None, pending: list[str], last_reply: str,
                speaker: str | None = None, asked: str | None = None) -> str:
    """What to do with this turn: 'reply' as usual, 'silent' (the people are talking to each other), or
    'answer_pending' (a side remark came right after a question to Othos: answer that question).
    With speaker labels (voices.py), an answer to Othos's question counts only from the person it was asking."""
    if not guest or _addressed(text):
        return "reply"
    if not pending and last_reply.rstrip().endswith("?") and (speaker is None or asked is None or speaker == asked):
        return "reply"   # Othos just asked something: this is the answer
    if any(_addressed(p) for p in pending):
        return "answer_pending"
    return "silent"


# "Oh, so stop." (Othos, stop) went to the model and took 61 s (12:25 PM call): any short
# turn with a stop word is a stop, however speech-to-text garbles "Othos"
_SHORT_STOP = re.compile(r"\b(?:stop|enough|never ?mind|quiet|hush|shh+|cancel)\b", re.I)
_NOT_STOP = re.compile(r"\bstop (?:by|at|in|the|a|my|your|for|sign|light)\b|\b(?:bus|next|last|first) stop\b|"
                       r"\benough (?:of|for|to|time|money|food|room)\b", re.I)


# a turn that is only a goodbye, in any order: "Right, I'm off. Bye.", "Okay, bye bye.", "I'm done for tonight, goodbye."
_BYE_CORE = re.compile(r"\b(?:bye|goodbye|good ?night|night night|see (?:you|ya)|talk (?:to you )?(?:later|soon|tomorrow)|"
                       r"catch you later|cheerio|ta-?ra|later)\b", re.I)
_BYE_ONLY = re.compile(
    r"(?:(?:(?:cheers|thanks|thank you) for (?:that|everything|all that|your help|the chat|the help)|"
    r"thanks a (?:million|lot|bunch|ton)|(?:thanks|thank you) (?:so|very) much|"      # "Thanks a million, bye." (gauntlet 2)
    r"okay|ok|alright|all right|right|so|well|then|now|cheers|thanks|thank you|ta ra|ta|love|mate|pal|hun|dear|othos|"
    r"grand|lovely|great|good|anyway|anyways|for now|bye|goodbye|"
    r"i'?ll be back(?: (?:later|soon|tomorrow))?|be back(?: (?:later|soon|tomorrow))?|back soon|"   # "Good. I'll be back. Goodbye." (Dec 9 call)
    r"good ?night|night night|see (?:you|ya)(?: (?:later|soon|tomorrow))?|"
    r"talk (?:to you )?(?:later|soon|tomorrow)|catch you later|cheerio|ta-?ra|later|"
    r"i'?m off|i'?ll let you go|i'?m going(?: now)?|i'?ve got to go|got to go|gotta go|i'?m done(?: for (?:now|today|tonight))?|"
    r"that'?s all(?: for (?:now|today|tonight))?|that'?s it(?: for (?:now|today|tonight))?|that'?s me(?: done)?|"
    r"have a good (?:one|night|day|evening)|take care|speak soon)(?: |$))+")


def _bye_words(text: str) -> str:
    return " ".join(re.findall(r"[a-z']+", text.replace("’", "'").lower())) + " "


# A one-word goodbye or stop said while Othos is speaking or working (Nov 27 trace: "Bye." waited 11 s on the Nov 24
# call). Interruptions need 2 words (the echo guard, interruption min_words), and LiveKit holds a shorter turn said
# over Othos's speech until the user speaks again, so these are acted on by code (Assistant.busy_word_heard).
# (the same goodbyes and stops _quick_reply takes as a whole turn; not "Later." or "Night.", which can be answers)
_BUSY_BYE = re.compile(r"(?:good-?)?bye(?:-?bye)?|goodnight|night-night|cheerio|ta-?ra", re.I)
_BUSY_STOP = re.compile(r"stop|wait|enough|quiet|hush|shh+|cancel|never-?mind", re.I)
_SAYING_BYE = re.compile(r"\b(?:good-?)?bye\b|\bgood ?night\b|\bnight-night\b|\bcheerio\b|\bta-?ra\b", re.I)
_SAYING_STOP = re.compile(r"\b(?:stop|wait|enough|quiet|hush|shh+|cancel|never ?mind)\b", re.I)


def _busy_word(text: str, saying: str, min_words: int) -> str | None:
    """'bye' or 'stop' when the whole turn is one such word that LiveKit would hold (fewer words than min_words), and
    Othos isn't saying that word itself right now (`saying`: its echo through the speakers); else None."""
    if min_words <= 0 or "?" in text or len(split_words(text, split_character=True)) >= min_words:
        return None
    core = re.sub(r"[^\w-]", "", text.strip().lower())
    if _BUSY_BYE.fullmatch(core):
        return None if _SAYING_BYE.search(saying or "") else "bye"
    if _BUSY_STOP.fullmatch(core):
        return None if _SAYING_STOP.search(saying or "") else "stop"
    return None



# Anything in a closing turn that still wants something: answering by code would drop it, so the call stays open.
_STILL_WANTS = re.compile(
    r"\?|(?:^|[.!]\s+)(?:what|who|where|when|why|how)\b|"
    r"\b(?:remind|remember|save|note|add|put|set|send|email|text|call|play|open|start|make me|write|read|check|show|give me|"
    r"find|search|look up|tell|schedule|cancel|delete|please|can|could|would|will|let'?s|let me|i'?d like|i (?:need|want)|"
    r"don'?t|do not|hang (?:up|on)|hold on|wait|before (?:i|you) go|one more)\b", re.I)


def _closes_with_goodbye(text: str) -> bool:
    """The turn ends with a goodbye of its own and asks for nothing, however long the rest is (Dec 9 call: some wrapping
    up, then "Bye.", went to the model and the call stayed open). A bare "Later." doesn't count: it can be an answer."""
    sentences = [s for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s]
    if len(sentences) < 2 or _STILL_WANTS.search(text):
        return False
    last = sentences[-1]
    return bool(_SAYING_BYE.search(last) and _BYE_ONLY.fullmatch(_bye_words(last)))


def _quick_reply(text: str, name: str | None, asked: str = "") -> str | None:
    """`asked` is Othos's previous reply (for "Well, thank you" after "How's your day?")."""
    global _quick_turn
    if _STOP.match(text.strip()) or notes_intent.means_stop(text) or (len(re.findall(r"[\w']+", text)) <= 4 and _SHORT_STOP.search(text)
                                     and not _NOT_STOP.search(text) and "?" not in text):
        return "Okay."
    if asked and _ASKED_MORE.search(asked) and (_NO_THANKS.match(text.strip()) or _says_no(text)):
        return "Okay."
    if asked and "everything i found" in asked.lower() and _ALL_FOUND_Q.match(text.strip()):
        return "That's all I found for now. Want me to look into a particular story?"
    if asked and _ASKED_HOW.search(asked) and len(text.split()) <= 12 and "?" not in text:
        if _NOT_WELL.search(text):  # "Okay. I'm a little tired." is not "good to hear"
            _quick_turn += 1
            return _SORRY_REPLIES[_quick_turn % len(_SORRY_REPLIES)]
        if _DOING_WELL.match(text.strip()) and len(text.split()) <= 8:
            _quick_turn += 1
            return _GLAD_REPLIES[_quick_turn % len(_GLAD_REPLIES)]
    # Pure chit-chat ("Hello. What's going on?"): answered by code. The model drifted
    # into the time of day ("It's Sunday morning, still dark outside...") or claimed
    # to see things.
    sentences = [s for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s]
    chat = [s for s in sentences if _SMALL_TALK.match(s)]
    if chat and all(_SMALL_TALK.match(s) or _GREETING_ONLY.match(s) for s in sentences):
        _quick_turn += 1
        pool = _HOW_ARE_YOU_REPLIES if re.search(r"\bhow\b|\byou (?:ok|okay|alright)", chat[-1], re.I) \
            else _WHATS_UP_REPLIES
        return pool[_quick_turn % len(pool)]
    if _closes_with_goodbye(text):
        return f"Goodbye, {name}! Talk soon." if name else "Goodbye! Talk soon."
    if len(text.split()) > 10 or _ASKS_SOMETHING.search(text):
        return None
    if _BYE_ONLY.fullmatch(_bye_words(text)) and _BYE_CORE.search(text):
        # the whole turn is a goodbye: "Don't hang up yet." / "I hate saying goodbye at airports." aren't (gauntlet, Nov 25)
        return f"Goodbye, {name}! Talk soon." if name else "Goodbye! Talk soon."
    if _THANKS.search(text):
        _quick_turn += 1
        return _THANKS_REPLIES[_quick_turn % len(_THANKS_REPLIES)]
    return None


def _parse_leaked_call(text: str, tool_names: set[str]) -> tuple[str, str] | None:
    """Turn leaked tool-call text into (name, json arguments), if it names a real tool."""
    s = text.strip().lstrip("[")
    if not s.startswith("{"):
        s = "{" + s
    for candidate in (s, s + "}", s + "}}"):
        try:
            obj, _ = json.JSONDecoder().raw_decode(candidate)
            break
        except ValueError:
            continue
    else:
        return None
    if not isinstance(obj, dict):
        return None
    if isinstance(obj.get("function"), dict):  # {"function": {"name": ..., "arguments": ...}}
        obj = obj["function"]
    name = obj.get("name") or obj.get("function")
    args = obj.get("parameters", obj.get("arguments", {}))
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return None
    if name not in tool_names or not isinstance(args, dict):
        return None
    return name, json.dumps(args)


# ---------------------------------------------------------------- tool gating
# Checked in this order. Personal wins over search: "when is my appointment"
# goes to the notes, not the web.
_ASKS_NOTES = re.compile(
    r"\b(remember|note|notes|save|saved|remind|appointments?|schedule|calendar|plans?|planned|"
    r"meetings?(?!\s+(?:you|him|her|them|us|othos)\b)|birthday|anniversary|told you|did i (say|tell|mention)|do i have(?! to\b)|"  # not "how old do I have to be"
    # "Where did I park?", "Who did I lend my drill to?", "Any reminders for today?", "What was the gas meter reading?"
    r"reminders?|(?:where|who|what|when) did i (?:park|put|leave|lend|lent|give|gave|hide|hid|loan)|"
    r"what(?:'ve| have| do)? i (?:got|have) on(?! (?:my|me|your|the|a|an|his|her|their)\b)|(?:have i|i'?ve) got anything on|"
    r"(?:gas|electric|electricity|water|meter) (?:meter )?reading|"
    # "Have I anything on Friday?", "Who's got my drill?", "What's on this week?" (talk gauntlet 2, Nov 26); not "What's
    # on telly this week?"
    r"have i (?:got )?anything (?:on|planned|booked)|who(?:'s| has| have)(?: got)? my|"
    r"what'?s on (?:for )?(?:this week|this weekend|next week|today|tonight|tomorrow|(?:on )?(?:mon|tues|wednes|thurs|fri|satur|sun)day)"
    r"(?=(?:,? othos)?\W*$)|"

    r"am i (busy|free|doing)|don'?t (let me )?forget)\b",
    re.IGNORECASE,
)
# Words that look like notes words but aren't about the user's notes, taken out before _ASKS_NOTES is tried (talk gauntlet
# 2, Nov 26): a general fact or how-to after "remind me", old times ("Remember when we..."), what Othos can do, a note that
# is a thing, a birthday present or card. "Did I tell you about Jane's birthday cake?" still asks the notes ("did I tell").
_NOT_NOTES_TALK = re.compile(
    r"\bremind me (?:what (?:the|a|an) (?:\w+ ){1,3}?(?:of|for|in)\b|what (?:\w+ )?(?:means|is called|stands for)\b|"
    r"what we were (?:talking|on|saying|chatting) about\b|"
    r"how (?:you|to|do you|does|do|many|much|long|far|old)\b(?![^.?!]*\b(?:i|i'm|i've|i'd|my|our|me)\b)|"
    r"who (?:wrote|invented|sang|played|won|directed|painted|discovered|made|founded|built|said)\b)|"
    r"\bremember when\b(?! (?:is|my|the \w+(?:'s| is)))|"
    r"\b(?:can|do|will|could|would) you (?:even )?remember (?:things|stuff|anything|everything|what we|between|from one|"
    r"conversations?|our (?:chats?|calls?|talks?)|(?:this|that|the) (?:conversation|chat|call|talk))\b|"
    r"\b(?:post-?its?|sticky|musical|high|low|top|bottom|wrong|right|long|sick|bank|thank[- ]you|doctor's|school|highest|lowest)"
    r"\s+notes?\b|\bbank ?notes?\b|\bnotes? (?:are )?in an? (?:\w+ ){0,3}?(?:chord|scale|key)\b|"
    r"\b(?:euro|pound|dollar|\d+|five|ten|twenty|fifty|hundred)(?:[- ](?:euro|pound|dollar))?[- ]notes?\b|\bnotes? (?:app|book|pad|called|in music|on (?:a|the) (?:piano|guitar|scale))\b|"
    r"\bbirthday (?:message|card|present|gift|cake|party|wishes|poem|speech|ideas?|song|treat|surprise)s?\b|"
    r"\bfor (?:his|her|their|my \w+'s|\w+'s) birthday\b", re.IGNORECASE)


# A timetable anyone can look up is not the user's own schedule (Dec 16 call: "the schedule for the ... ferry" searched
# the notes, then "I've looked it up" with nothing searched). Narrow: a kind of transport, or "look up the <Two Names>
# schedule"; never with "my" or "our".
_PUBLIC_TIMETABLE = re.compile(
    r"\b(?:ferry|ferries|bus|train|light rail|shuttle|flight|boat|tide)\s+(?:schedules?|timetables?)\b|"
    r"\b(?:schedules?|timetables?) (?:for|of) the (?:[\w'-]+ ){0,4}?(?:ferry|ferries|bus|train|light rail|shuttle|flight)\b|"
    r"\b(?:look up|search(?: for)?|google) the (?-i:(?:[A-Z][\w'-]+ ){2,4})(?:schedules?|timetables?)\b", re.I)


# "What time are the ferries from A to B?", "When is the next bus?": always looked up (Dec 17 call: "what time" was
# taken as a question about the clock, so nothing was searched and the model made up the boats)
_TRANSPORT = r"(?:ferry|ferries|bus|buses|train|trains|light rail|shuttle|sailings?)"
_TIMETABLE_ASK = re.compile(
    r"^\W*(?:(?:okay|ok|so|and|othos|hey|well|yes|please)\W+)*(?:"
    r"(?:what time|when)\b[^.?!]{0,40}?\b" + _TRANSPORT + r"\b|"
    r"(?:what(?:'s| is| are)?|when(?:'s| is| are)?|is there|are there|tell me|give me|can you tell me)\b[^.?!]{0,40}?"
    r"\b(?:next|first|last) (?:[\w'-]+ ){0,3}?" + _TRANSPORT + r"\b|"
    r"(?:what|when|tell me|give me|can you)\b[^.?!]{0,60}?\b" + _TRANSPORT + r"\b[^.?!]{0,60}?\b(?:times?|sailings|departures)\b)",
    re.I)


def _timetable_question(text: str) -> bool:
    return any(_TIMETABLE_ASK.search(s) and (s.rstrip().endswith("?") or re.match(r"^\W*(?:\w+\W+){0,2}?(?:what|tell|give|can)\b", s, re.I))
               for s in re.split(r"(?<=[.?!])\s+", text.replace("\u2019", "'")))


def _public_timetable(text: str) -> bool:
    return bool(_PUBLIC_TIMETABLE.search(text) or _timetable_question(text)) and not re.search(r"\b(?:my|our)\b", text, re.I)


# speech-to-text writes "fairies" for "ferries": read as ferries when a timetable or a from-and-to is in the same turn
# (the user, Dec 17: a schedule and locations should have pushed it to the right search). "Tell me about fairies in
# Ireland" and fairy tales keep their fairies.
_FAIRY = re.compile(r"\bfair(?:y|ies)\b(?!\s+(?:tales?|lights?|gardens?|dust|godmothers?|bread|cakes?|wings|rings?|doors?|"
                    r"stor(?:y|ies)|floss))", re.I)
_FERRY_SIGNS = re.compile(r"\b(?:schedules?|timetables?|sailings?|departures?|what time|next (?:one|fair)|"
                          r"(?-i:[Ff]rom [A-Z][\w'-]+(?: [A-Z][\w'-]+)? to [A-Z])|(?-i:[Bb]etween [A-Z][\w'-]+(?: [A-Z][\w'-]+)? and [A-Z]))", re.I)
# "No. When are the ferries?": the no is to what came before; the question is still a question
_NO_THEN_ASK = re.compile(r"^\W*(?:(?:okay|ok|oh|well|um)\W+)*(?:no|nope|nah)\b\s*[.,!]\s*(?:(?:okay|ok|so|othos)\b\W*)*"
                          r"(?=(?:when|where|what time|which|how much)\b[^?]{8,}\?)", re.I)


def _heard(text: str) -> str:
    """The turn as meant, for reading what it asks (never for what is saved in notes)."""
    if not text or notes_intent.save_request(text) is not None:
        return text
    if _FERRY_SIGNS.search(text):
        text = _FAIRY.sub(lambda m: "ferries" if m.group(0).lower().endswith("ies") else "ferry", text)
    return _NO_THEN_ASK.sub("", text)


def _asks_notes(text: str) -> bool:
    """The turn asks about the user's notes, once the look-alike words (_NOT_NOTES_TALK) are taken out."""
    text = _NOT_NOTES_TALK.sub(" ", text)
    if _public_timetable(text):
        text = _PUBLIC_TIMETABLE.sub(" ", text)
    return bool(_ASKS_NOTES.search(text))


_ASKS_SEARCH = re.compile(
    r"\b(search (for|the web|online|on|up|about)|^\s*(please\s+)?search|look (it |that |this )?up|"
    r"google (it|that|this|for)|find out|news|headlines?|latest|current|price|prices|cost|"
    r"how much|weather|forecast|what (is|are|was|were|does|do)|what's (a|an|the)|"
    r"who (is|was|are|were|won|wins|made|makes|invented|owns|plays)|who's|winner|score|results of|where (is|are|was|can|do)|when (is|was|did|does|do|will)|"
    r"how (do|does|did|to|can|many|long|far|old)|why (is|are|do|does|did)|"
    # "Well, tell me a little bit about hairless cats." didn't search (Nov 20, 8:47 call)
    r"tell me (?:a little bit |a little |a bit |something |more |all )?about|explain)\b",
    re.IGNORECASE,
)
_ASKS_WEATHER = re.compile(
    r"\b(?:is|will) it (?:going to |gonna )?(?:rain|snow|storm|be (?:hot|cold|warm|sunny|windy))\b|"
    r"\btemperature\b|\bsun(?:rise|set)\b|\bhow (?:hot|cold|warm) (?:is|will)\b", re.I)
# Natural ways of asking about the world ("I wonder how tall Everest is", "Do you
# know anything about the Webb telescope?", "Is it true that honey never spoils?").
# They contain "I" or "you", which the gate otherwise reads as personal or about
# Othos, so only the topic after the lead-in is judged (and searched for).
_CURIOUS = re.compile(
    r"\b(?:i\s+(?:wonder|wondered)(?:\s+(?:if|whether))?"
    r"|i'?m\s+(?:curious|wondering)(?:\s+(?:about|if|whether))?"
    r"|(?:do|did)\s+you\s+(?:happen\s+to\s+)?know(?:\s+anything)?(?:\s+about)?"
    r"|(?:any|got\s+any)\s+idea(?:\s+(?:if|whether))?"
    r"|(?:have|did)\s+you\s+(?:hear|heard|read|see|seen)(?:\s+anything)?\s+about"
    r"|i\s+(?:heard|read|saw)\s+(?:that|about|somewhere(?:\s+that)?|on\s+the\s+news(?:\s+that)?|online(?:\s+that)?)"
    r"|i\s+heard(?=\s+the\s)"
    r"|i\s+was\s+(?:reading|learning|hearing|watching\s+something)\s+about"
    r"|tell\s+me\s+(?:something|a\s+bit|a\s+little|more)\s+about"
    r"|is\s+it\s+true(?:\s+that)?"
    r"|(?:can|could)\s+you\s+(?:check|see|find\s+out)(?:\s+(?:if|whether))?)"
    r"\s+(?P<topic>\S.*)$", re.I)


def _curious_topic(text: str) -> str | None:
    """'I wonder how tall Everest is.' -> 'how tall Everest is.'; None if no lead-in."""
    for sentence in reversed(re.split(r"(?<=[.!?])\s+", text.strip())):
        m = _CURIOUS.search(sentence)
        if not m:
            continue
        words = re.findall(r"[\w']+", m.group("topic"))
        # one word is fine ("octopuses"), but "tell me more about that" refers back
        if words and not (len(words) == 1 and _REFERS_BACK.fullmatch(words[0])):
            return m.group("topic").strip()
    return None


_ASKS_REPEAT = re.compile(r"\b(again|you (just )?(said|mentioned|told me)|repeat (that|it))\b", re.IGNORECASE)
_ASKS_MORE = re.compile(r"\b(more|next|another|other results|keep going|go on)\b", re.IGNORECASE)


# ---------------------------------------------------------------- search helpers
# Othos searches with Tavily only. Naming another engine ("using DuckDuckGo")
# used to end up in the query and pull in pages about that engine.
_ENGINES = {"duckduckgo": "DuckDuckGo", "duck duck go": "DuckDuckGo", "google": "Google",
            "bing": "Bing", "yahoo": "Yahoo", "brave": "Brave", "perplexity": "Perplexity"}
_ENGINE_RX = "|".join(e.replace(" ", r"\s*") for e in _ENGINES)
_ENGINE_ASKED = re.compile(rf"\b(?:using|use|on|with|via|through|in)\s+({_ENGINE_RX})\b", re.I)
_NUMBERS = {w: i for i, w in enumerate("one two three four five six seven eight nine ten".split(), 1)}
_NUM = r"\d{1,2}|" + "|".join(_NUMBERS)
# "top five", "three Chinese restaurants", "5 pet websites"
_COUNT_IN_TEXT = re.compile(rf"\btop\s+({_NUM})\b|\b({_NUM})\s+(?:[\w'-]+\s+){{0,2}}[\w'-]+s\b", re.I)
# Asking for a list of results (read out by code) rather than a question (model answers)
_LIST_WORDS = re.compile(r"\b(results?|websites?|sites|links|list|top)\b", re.I)
_SEARCH_WORDS = re.compile(r"\b(search|look (it |that |this )?up|google (it|that|this|for))\b", re.I)
# "Please research the game...", "Please verify that", "double-check it": these didn't
# search, and the model then claimed "After researching, I found..." (8:19 AM call).
_RESEARCH = re.compile(
    r"\b(?:research|verify|fact[- ]?check|double[- ]?check|re-?check|confirm|look into|dig into|"
    r"check (?:on|into|again)|look at the (?:game|match|score|news|results?|numbers|stats|standings|story))\b", re.I)
_RESEARCH_ONLY = re.compile(  # no topic of its own: re-check the last search
    r"^\W*(?:(?:ok(?:ay)?|so|but|and|now|please|othos|can you|could you|would you)\W+)*"
    r"(?:research|verify|fact[- ]?check|double[- ]?check|re-?check|confirm|check(?: again)?)"
    r"(?:\s+(?:that|this|it|those|again|the|information|info|facts?|answer|result|claim|for sure))*"
    r"(?:\s+(?:again|please|for me))*\W*$", re.I)
_QUESTION = re.compile(r"\b(what|what's|who|who's|which|where|when|why|how)\b|\?", re.I)


def _wants_list(text: str) -> bool:
    """Read results out as a list of sites only when sites, links, results or a list are asked for ('top 5 websites').
    'Look up Red Thread' / 'Search for X' get an answer from what the pages say (Nov 26 call: site names only;
    the user, Nov 26: "go ahead with those 2 fixes")."""
    return bool(_LIST_WORDS.search(text or ""))


# A local search for places, where the names of the places are the answer ("a plumber near me"); the kinds
# OpenStreetMap knows (sources.osm_kind) count too. "Winter activities in my area" is not a place: it gets an answer.
_PLACE_WORDS = re.compile(
    r"\b(?:shops?|stores?|businesses|business|restaurants?|places? to (?:eat|buy|get|stay|go for)|plumbers?|"
    r"electricians?|mechanics?|contractors?|roofers?|carpenters?|handym[ae]n|campgrounds?|campsites?|rv parks?|"
    r"hotels?|motels?|inns?|salons?|services|repair shops?|garages?|vendors?|suppliers?|dealers?|dealerships?|"
    r"gyms?|pubs?|bars?|breweries|brewery|markets?)\b", re.I)


def _place_ask(user: str, clean: str, topic: str) -> bool:
    text = f"{user or ''} {topic or clean or ''}"
    return bool(_PLACE_WORDS.search(text) or sources.osm_kind(text))


def _search_style(user: str, clean: str, topic: str, local_ask: bool, asked: str | None = None) -> str:
    """'sites' (site or place names read out by code) or 'answer' (what the pages say). `asked`: the words that decide
    whether a list is wanted, when they aren't the user's own (the question Othos offered, not the words of the yes).
    _web_search asks this (Nov 27: it made the same choice inline, so the tests checked a copy)."""
    if _wants_list(user if asked is None else asked):
        return "sites"
    if local_ask and _place_ask(user, clean, topic):
        return "sites"
    return "answer"
# "Yes." after "Want to hear more?"
_YES = re.compile(r"^\W*(yes|yeah|yep|yup|sure|ok|okay|please|go ahead|of course|definitely)\b", re.I)
# A whole turn that only says yes ("Please do.", "Go ahead.", "Yes, please"): not "Please tell me about X"
_YES_ONLY = re.compile(r"^\W*(?:(?:yes|yeah|yep|yup|sure|ok(?:ay)?|please|go ahead|of course|definitely|absolutely|"
                       r"do it|go for it|do|sounds good|that'?d be (?:great|nice|good|wonderful|helpful)|"
                       r"that would be (?:great|nice|good|wonderful|helpful|lovely)|thanks|thank you|othos)\W*){1,6}$",
                       re.I)   # "Yes, go ahead, that would be great." (the user, Nov 22)
# Othos offered, or said it would, look something up ("Can I look that up for you?", "I'll do a web search.")
_OFFERS_LOOKUP = re.compile(
    r"\b(?:(?:can|shall|should) i (?:look (?:that|it|this) up|search|check|find out)|"
    r"(?:want|would you like) me to (?:try to )?(?:help (?:you )?(?:to )?)?(?:look|search|check|find|google)\b|"
    r"i can (?:try to )?(?:help (?:you )?(?:to )?)?(?:look|search|check)\b|"
    r"i'?ll (?:do a |run a )?(?:quick )?(?:web )?search|i'?ll look (?:that|it|this) up|"
    # "I'd be happy to look it up for you, though." (Dec 9 call: the user's yes to it searched nothing)
    r"i'?d be (?:more than )?(?:happy|glad) to (?:try to )?(?:look (?:(?:that|it|this|them) )?up|search|find out|google))\b",
    re.I)
# "Any new businesses in Fairview?", "new restaurants around Riverton": local news a search answers
# (Nov 19 call: no search was offered, so Othos only said it didn't know)
_LOCAL_NEW = re.compile(
    r"(?i:\b(?:any|new|newest|recent|recently opened|just opened)\b[^.?!]{0,30}?\b(?:business(?:es)?|shops?|stores?|"
    r"restaurants?|caf[eé]s?|bakery|bakeries|bars?|breweries|brewery|places?|openings?|clinics?|markets?)\b"
    r"[^.?!]{0,20}?\b(?:in|near|around|by)\s+)(?:[A-Z][\w'.-]+)")
# "Hell yes.", "Why not?" to "Want to hear more?"; only to that offer, or "Why not?" asks for a reason
_HEARTY_YES = re.compile(r"^\W*(?:(?:oh|ah)\W+)?(?:(?:hell|heck)\W+(?:yes|yeah)\b|why not\W*$)", re.I)
_MORE_WORDS = re.compile(r"\b(more|next|keep going|continue|go on|other results)\b", re.I)


def _to_int(value, default: int) -> int:
    """The 3B model sometimes sends count as "3" or "three"."""
    s = str(value).strip().lower()
    return int(s) if s.isdigit() else _NUMBERS.get(s, default)


# A tool's count: the model sees a plain integer, but whatever it sends ("null", "three", None) becomes a number
# before LiveKit checks it (Nov 21, 00:21 call: count "null" was refused, so the search never ran)
_Count = Annotated[int, BeforeValidator(lambda v: _to_int(v, 4))]


def _count_from(text: str) -> int | None:
    # "Which one of those has the best reviews?" isn't asking for 1 result (Nov 21, 01:15 call)
    text = re.sub(r"(?i)\b(?:which|any|each|every)\s+one\b|\bone\s+of\b", " ", text or "")
    m = _COUNT_IN_TEXT.search(text)
    return _to_int(m.group(1) or m.group(2), 0) or None if m else None


def _engine_named(text: str) -> str | None:
    m = _ENGINE_ASKED.search(text)
    return _ENGINES.get(re.sub(r"\s+", " ", m.group(1).lower())) if m else None


# ---------------------------------------------------------------- recent events
# "Who started at quarterback in yesterday's Seahawks game?" went to Tavily as is:
# a search engine doesn't know which day "yesterday" is, so an older game won.
# Relative days become real dates, and recent-event questions use Tavily's news
# search limited to those dates.
_WEEKDAY_NAMES = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_WD = r"(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
_RECENT = re.compile(
    rf"\b(?:yesterday|today|tonight|last night|this (?:morning|afternoon|evening|week|weekend|season)|"
    rf"last (?:week|weekend|{_WD})|this past {_WD}|{_WD}'s|on {_WD}|latest|recent(?:ly)?|"
    r"just (?:happened|announced|released)|breaking|scores?|game|match|race|fight|"
    r"won|lost|beat|playoffs?|election|results?|standings|announced|released|"
    r"died|passed away|starting (?:quarterback|lineup)|started (?:at|as))\b", re.I)


def _fmt_day(d) -> str:
    return f"{d:%B} {d.day}, {d.year}"


def _dated_query(q: str, now: datetime | None = None) -> tuple[str, list]:
    """Relative days in a search query -> real dates. Returns (query, dates used)."""
    now = now or datetime.now()
    used = []

    def day(offset):
        d = (now + timedelta(days=offset)).date()
        used.append(d)
        return _fmt_day(d)

    def past_weekday(name):
        back = (now.weekday() - _WEEKDAY_NAMES.index(name.lower())) % 7
        return day(-back)

    def next_weekday(name):
        ahead = (_WEEKDAY_NAMES.index(name.lower()) - now.weekday()) % 7 or 7
        return day(ahead)

    q = re.sub(r"\b(?:last night|yesterday)(?:'s)?\b", lambda m: day(-1), q, flags=re.I)
    q = re.sub(r"\b(?:tonight|today|this (?:morning|afternoon|evening))(?:'s)?\b", lambda m: day(0), q, flags=re.I)
    q = re.sub(r"\btomorrow(?:'s)?\b", lambda m: day(1), q, flags=re.I)
    q = re.sub(rf"\bnext ({_WD})\b", lambda m: next_weekday(m.group(1)), q, flags=re.I)
    q = re.sub(rf"\b(?:last|this past|on) ({_WD})\b|\b({_WD})'s\b",
               lambda m: past_weekday(m.group(1) or m.group(2)), q, flags=re.I)
    return re.sub(r"\s+", " ", q).strip(), used


def _clean_query(query: str, user_text: str) -> str:
    q = re.sub(rf"\b(?:(?:using|use|on|with|via|through|in)\s+)({_ENGINE_RX})\b", " ", query, flags=re.I)
    if _engine_named(user_text):  # the user named it, so a bare mention is noise too
        q = re.sub(rf"\b({_ENGINE_RX})\b", " ", q, flags=re.I)
    q = re.sub(r"\b(othos|osos)\b", " ", q, flags=re.I)
    q = re.sub(r"\s+", " ", q).strip(" ,.?!")
    return q or query


def _reg_value(path: str, name: str) -> str:
    """One value from the Windows registry (HKEY_LOCAL_MACHINE), or '' (not Windows, or not there)."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as k:
            return str(winreg.QueryValueEx(k, name)[0]).strip()
    except Exception:
        return ""


def _this_computer_reply() -> str:
    """'What are my computer specs?' / 'What system are you on?': read from this PC, never searched (Nov 23 call)."""
    parts = []
    cpu = re.sub(r"\s+", " ", _reg_value(r"HARDWARE\DESCRIPTION\System\CentralProcessor\0", "ProcessorNameString"))
    cpu = re.sub(r"\((?:R|TM)\)|\bCPU\b|@.*$|\d+(?:th|st|nd|rd) Gen ", "", cpu, flags=re.I).strip()
    cores, threads = psutil.cpu_count(logical=False), psutil.cpu_count(logical=True)
    if cpu or cores:
        count = f" with {cores} cores and {threads} threads" if cores and threads and cores != threads else (
            f" with {threads} cores" if threads else "")
        parts.append(f"{'an ' if cpu[:1].lower() in 'aeiou' else 'a '}{cpu or 'processor'} processor{count}")
    gb = psutil.virtual_memory().total / 1024 ** 3
    parts.append(f"{round(gb)} gigabytes of memory")
    gpu = _reg_value(r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}\0000",
                     "DriverDesc")
    if gpu:
        gpu = re.sub(r"\((?:R|TM)\)", "", gpu).strip()
        parts.append(gpu if re.search(r"graphics", gpu, re.I) else f"{gpu} graphics")
    if sys.platform == "win32":
        parts.append("Windows 11" if sys.getwindowsversion().build >= 22000 else "Windows 10")
    listed = ", ".join(parts[:-1]) + f", and {parts[-1]}" if len(parts) > 1 else parts[0]
    return f"This computer has {listed}. I read that from the computer itself; nothing was looked up online."


def _personal_words() -> list[str]:
    """The user's own name(s) and home-town words, which a search must never carry unless the user said them."""
    words: set[str] = set()
    for name in (_user_name() or "", personal.name() or ""):
        words |= {w for w in re.findall(r"[A-Za-z][A-Za-z'-]+", name)}
    for place in (HOME_LOCATION or "", personal.weather_location() or ""):
        for part in (p.strip() for p in place.split(",")):
            if len(part) <= 2 or part.upper() in ("US", "USA"):
                continue     # "WA", "US": too short to tell apart from ordinary words
            words.add(part)
            words.add(re.sub(r"\s+(?:county|parish|borough)$", "", part, flags=re.I))   # "Greene County" -> "Greene"
    return sorted((w for w in words if len(w) > 2), key=len, reverse=True)


def _strip_personal(query: str, user_text: str) -> str:
    """Nov 23 call: the model wrote "<first name> <town> computer specs" and it went to Brave. The user's name and
    home town are taken out of every search unless the user said them in this turn. A near-me or weather search adds
    the town back afterwards, in code (searchctx / the weather step), only when one was asked for."""
    said = (user_text or "").lower()
    q = query
    for w in _personal_words():
        if w.lower() in said:
            continue
        q, n = re.subn(rf"(?<![\w-]){re.escape(w)}(?:'s)?(?![\w-])", " ", q, flags=re.I)
        if n:
            log.info("a personal word was taken out of a search")     # never the word itself
    return re.sub(r"\s+", " ", q).strip(" ,.?!") or ""


def _clean_text(s: str) -> str:
    """Web snippets arrive as markdown with menus and timestamps; keep plain words."""
    s = re.sub(r"[​-‏⁠﻿]", "", s or "")  # invisible characters in some headlines
    s = re.sub(r"\[[^\]]*\]|https?://\S+|\btop of page\b", " ", s, flags=re.I)
    s = re.sub(r"[#*_|>`]+|\.\.\.$|…$", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return re.sub(r"\b(.{3,60}?) \1\b", r"\1", s)  # "Buddy Template Buddy Template"


def _site(url: str) -> str:
    return re.sub(r"^www\.", "", urlparse(url or "").netloc)


def _headline(r: dict) -> str:
    """One short line saying what a result is: its title, minus the site name."""
    site = _site(r.get("url", "")).split(".")[0].lower()
    parts = [c for p in re.split(r"\s+[|\-–—]\s+", r.get("title", "")) if (c := _clean_text(p))]
    good = [p for p in parts if p.lower() not in ("home", "welcome", site) and len(p.split()) >= 2]
    line = (good or parts or [""])[0]
    if len(line.split()) < 2:  # no usable title: first sentence of the snippet
        line = re.split(r"(?<=[.!?])\s", _clean_text(r.get("content", "")))[0]
        line = " ".join(line.split()[:20])
    return line.rstrip(" .!?:;,")


def _spoken_headline(r: dict, words: int = 10) -> str:
    """_headline cut to what's worth saying aloud: a store's product title ("Bully Tools 5-Tine Broadfork, Fiberglass
    Handles, 56" 10-Gauge Steel...") ran 35 s over four results (Nov 20: "that was quite a lot"). The first clause, at
    most `words` words, never ending on a small word."""
    line = re.sub(r"^[\w.-]+\.(?:com|net|org)\s*:\s*", "", _headline(r))     # "Amazon.com : Bully Tools..."
    first = re.split(r",\s+", line)[0]
    if len(first.split()) >= 3:
        line = first
    parts = line.split()
    if len(parts) > words:
        parts = parts[:words]
        while len(parts) > 3 and parts[-1].lower().strip(",.") in _READOUT_SMALL:
            parts.pop()
    return " ".join(parts).rstrip(" .!?:;,-")


_READOUT_SMALL = {"a", "an", "the", "and", "or", "of", "in", "on", "to", "for", "with", "by", "at", "as", "from", "-", "&"}
# a search answer that retells one page instead of answering ("The speaker says...", "In this video...")
_ABOUT_A_PAGE = re.compile(r"\b(?:the|this|that)\s+(?:speaker|narrator|video|author|writer|host|presenter|creator|"
                           r"youtuber|vlogger|article|post|blog post|episode|podcast|transcript|clip|channel|thread|poster)"
                           r"\b|\bin this (?:video|article|episode|post)\b", re.I)
READOUT_COUNT = 3  # results read per page (was 4): about 20 s of speech, and less for the model to re-read each turn

# "Where can I get a broadfork?": the user wants places that sell it, near home (the user, Nov 20), not pages about
# the product, forum threads, or stores in another state
_WHERE_TO_BUY = re.compile(
    r"\bwhere\s+(?:can|could|do|should|would)\s+(?:i|we)\s+(?:get|buy|find|purchase|pick\s+up|order)\b|"
    r"\bwhere\s+to\s+(?:get|buy|find|purchase|pick\s+up|order)\b|"
    r"\b(?:buy|purchase|get|find)\b[^.?!]{0,30}\b(?:near|nearby|locally|around|in\s+stock|for\s+sale)\b|"
    r"\b(?:near|nearby|local)\b[^.?!]{0,20}\b(?:stores?|shops?|retailers?|dealers?|sellers?)\b|\bfor\s+sale\b", re.I)
_BIG_BOX = {"homedepot.com", "lowes.com", "walmart.com", "target.com", "costco.com", "tractorsupply.com", "acehardware.com",
            "menards.com", "harborfreight.com", "bestbuy.com", "staples.com", "officedepot.com", "samsclub.com", "kroger.com",
            "safeway.com", "fredmeyer.com", "albertsons.com", "walgreens.com", "cvs.com", "petsmart.com", "petco.com",
            "michaels.com", "joann.com", "hobbylobby.com", "autozone.com", "oreillyauto.com", "napaonline.com",
            "cabelas.com", "basspro.com", "sportsmans.com", "rei.com", "dickssportinggoods.com", "northerntool.com",
            "grainger.com", "fastenal.com", "ikea.com", "lowes.ca", "homedepot.ca", "canadiantire.ca"}
_LOCAL_LISTINGS = {"yelp.com", "yellowpages.com", "mapquest.com", "bbb.org", "manta.com", "maps.google.com"}
_ONLINE_ONLY = {"amazon.com", "ebay.com", "etsy.com", "wayfair.com", "aliexpress.com", "temu.com", "alibaba.com"}
_FORUMS = {"reddit.com", "quora.com", "facebook.com", "pinterest.com", "youtube.com", "tiktok.com", "instagram.com",
           "x.com", "twitter.com", "stackexchange.com", "stackoverflow.com", "wikipedia.org", "fandom.com", "medium.com",
           "tumblr.com", "nextdoor.com", "answers.com", "wikihow.com"}


def _domain_in(site: str, names: set) -> bool:
    return any(site == n or site.endswith("." + n) for n in names)


def _rank_for_buying(results: list, home: str) -> list:
    """Re-order results for a "where can I buy..." question: big-box stores and local sellers first, then other sellers,
    then pages about the product, and forum or social posts last (a subreddit is rarely local). Stable: results with the
    same score keep the search engine's order."""
    place = {w.lower() for w in re.findall(r"[A-Za-z][A-Za-z.'-]{2,}", home or "") if w.lower() not in {"county", "usa"}}

    def score(r: dict) -> float:
        site = _site(r.get("url", "")).lower()
        path = urlparse(r.get("url", "") or "").path.lower()
        title = (r.get("title") or "").strip()
        text = f"{title} {r.get('content', '')} {path}".lower()
        v = 0.0
        if _domain_in(site, _BIG_BOX):
            v += 3
        elif _domain_in(site, _LOCAL_LISTINGS):
            v += 2
        elif _domain_in(site, _ONLINE_ONLY):
            v += 0.5
        elif _domain_in(site, _FORUMS):
            v -= 3
        if place and any(re.search(rf"\b{re.escape(w)}\b", text) for w in place):
            v += 2
        if re.search(r"/(?:stores?|locations?|store-?locator|find-a-store|shop|product|products|p|dp|ip)\b", path):
            v += 1.5
        if re.search(r"\b(?:in stock|add to cart|buy now|\$\s?\d)", text):
            v += 1
        if re.match(r"(?:how|what|why|which|best|top|where|guide|review)\b", title, re.I):
            v -= 1.5        # a page about the product or a question, not a seller
        return v

    order = sorted(range(len(results)), key=lambda i: (-score(results[i]), i))
    return [results[i] for i in order]


_ADDRESS = re.compile(r"^\W*(?:(?:hey|hi|ok|okay)\W+)?(?:othos|osos|otis)\b\W*", re.I)
_REQUEST_FILLER = re.compile(
    r"\b(?:(?:can|could|would|will) you(?: please)?|(?:do|did) you know|please|for me|as well|thanks|thank you|"
    r"i(?: want|'d like| would like) to know|tell me|find out|"
    r"research|verify|fact[- ]?check|double[- ]?check|look into|dig into|look at|"
    r"do a (?:quick )?search(?: for me)?(?: of| for| on| about)?|"
    r"search(?: again)?(?: the web| online)?(?: for| on| about| up)?|look (?:it |that |this )?up|"
    r"google(?: it| that| this| for)?|(?:using|use|on|with|via) (?:" + _ENGINE_RX + r"))\b",
    re.I,
)
# Left in a query, these mean "personal" (stay private) or "refers back" (needs
# the conversation to make sense): the model writes those queries instead.
_PERSONAL = re.compile(r"\b(i|i'm|i've|i'd|my|me|mine|we|our|(?-i:us))\b", re.I)  # "US" is a country
# "Look that up", "search for it", "google this": the thing to search was said before
_LOOK_BACK = re.compile(r"\b(?:look|search|google|research|verify|check)(?: (?:for|up|out))? (?:it|that|this|them|those)\b", re.I)
_REFERS_BACK = re.compile(r"\b(it|its|that|those|they|them|these|he|she|his|her|hers|one|ones)\b", re.I)


_DIGIT_WORD = {w: i for i, w in enumerate(["zero", "one", "two", "three", "four", "five", "six", "seven", "eight",
                                            "nine"])}
_DIGIT_WORD.update({t: i for i, t in enumerate(["", "ten", "twenty", "thirty", "forty", "fifty", "sixty", "seventy",
                                                 "eighty", "ninety"]) if t})
_TENS_WORD = {t: i * 10 for i, t in enumerate(["", "ten", "twenty", "thirty", "forty", "fifty", "sixty", "seventy",
                                                "eighty", "ninety"]) if t}
_SPOKEN_MODEL = re.compile(
    r"\b(?P<pre>(?:rtx|gtx|rx|radeon|geforce)\s+)?(?P<a>one|two|three|four|five|six|seven|eight|nine|ten|twenty|"
    r"thirty|forty|fifty|sixty|seventy|eighty|ninety)[\s-]+(?P<b>ten|twenty|thirty|forty|fifty|sixty|seventy|eighty|"
    r"ninety|tens|twenties|thirties|forties|fifties|sixties|seventies|eighties|nineties)\b"
    r"(?P<post>\s+(?:ti|super|xtx|xt)\b)?", re.I)
_TENS_PLURAL = {p: s for s, p in (("ten", "tens"), ("twenty", "twenties"), ("thirty", "thirties"), ("forty", "forties"),
                                  ("fifty", "fifties"), ("sixty", "sixties"), ("seventy", "seventies"),
                                  ("eighty", "eighties"), ("ninety", "nineties"))}


def _spoken_models(text: str) -> str:
    """Speech-to-text writes graphics cards as words: 'RTX four sixty Ti', 'forty sixty TI'
    -> 'RTX 4060 Ti'. Only next to a brand or a Ti/Super suffix. 'RTX forty nineties' -> 'RTX 4090s' (Dec 9 call)."""
    def repl(m):
        if not (m.group("pre") or m.group("post")):
            return m.group(0)
        b = m.group("b").lower()
        n = _DIGIT_WORD[m.group("a").lower()] * 1000 + _TENS_WORD[_TENS_PLURAL.get(b, b)]
        pre = (m.group("pre") or "RTX ").strip().upper() + " "
        post = " " + m.group("post").strip().capitalize() if m.group("post") else ""
        return f"{pre}{n}{'s' if b in _TENS_PLURAL else ''}{post}".replace(" Xtx", " XTX").replace(" Xt", " XT")
    return _SPOKEN_MODEL.sub(repl, text)


_REQUEST_PART = re.compile(
    r"(?:^|[,;:.!?]\s+)((?:please\s+)?(?:tell me|what|what's|who|who's|when|where|how|why|which|"
    r"can you|could you|search|look up|research|find out)\b[^,;:]*)$", re.I)


# "Where could I get a broadfork near me?" -> "where to buy a broadfork near me" (searchctx puts the town in): the buying
# words stay, or the search finds farms named Broadfork (Nov 20, 7:52 call), and code writes it so the model doesn't
# spend ~15 s reading the search tool's instructions and writing the call
_BUY_ITEM = re.compile(
    r"\bwhere\s+(?:(?:can|could|do|should|would|might)\s+(?:i|we)\s+|to\s+)(?:go\s+to\s+)?"
    r"(?:get|buy|find|purchase|pick\s+up|order)\s+(?P<item>[^?.!,]+?)"
    r"(?:\s+(?:near\s+me|near\s+here|nearby|around\s+here|around\s+me|locally|in\s+my\s+area|in\s+town|close\s+by|"
    r"close\s+to\s+me|from\s+here))?\s*[?.!]*$", re.I)
# "Can you suggest any in my area?": "any" is the breeders from two turns before, about hairless cats (Nov 20)
_IN_MY_AREA = re.compile(r"\b(?:in\s+my\s+area|near\s+me|nearby|around\s+here|around\s+me|close\s+by|locally|"
                         r"close\s+to\s+me|in\s+town)\b", re.I)
# what "any" means in "Can you suggest any in my area?": places and people, not "health" or "food" (Nov 20)
_PLACE_NOUN = re.compile(r"\b(?:breeders?|vets?|veterinarians?|veterinary clinics?|shelters?|rescues?|stores?|shops?|"
                         r"nurser(?:y|ies)|trainers?|groomers?|classes|clubs?|groups?|kennels?|cattery|catteries|farms?|"
                         r"dealers?|sellers?|suppliers?|markets?|clinics?|doctors?|dentists?|mechanics?|restaurants?)\b",
                         re.I)
_ASKS_FOR_PLACES = re.compile(r"\b(?:suggest|recommend|find|know\s+(?:of|any)|are\s+there|is\s+there|any|some|"
                              r"good\s+ones?|options)\b", re.I)


_POINTS_BACK = re.compile(r"(?i)(?:(?:a|an|the|some|one\s+of)\s+)?(?:it|that|this|them|those|these|one|ones|some|any)"
                          r"(?:\s+(?:of\s+)?(?:them|those|these))?")
# what a search was about, without what it asked of it: "broadfork uses" -> "broadfork", "Sphynx cat prices" -> "Sphynx cat"
_SUBJECT_TAIL = re.compile(r"(?i)(?:\s+(?:uses?|benefits?|prices?|costs?|reviews?|history|facts|meaning|definition|"
                           r"info(?:rmation)?|guide|tips|explained|for sale|near\s+.*|in\s+[A-Z].*|"
                           r"(?:how|what|where|why|when)\b.*))+$")


def _subject_core(subject: str) -> str:
    s = re.sub(r"(?i)^(?:where to (?:buy|get|find)|what (?:is|are)|tell me about|about)\s+", "", (subject or "").strip())
    s = re.sub(r"(?i)^(?:an?|the|some)\s+", "", s)
    return _SUBJECT_TAIL.sub("", s).strip(" ,.?!")


# the words just before the place noun that already say what for ("any good therapist clinics", "pixie bob breeders")
_OWN_SUBJECT = re.compile(
    r"\b(?:any|some|suggest|recommend|find|know(?: of)?)\s+(?:(?:good|great|decent|reputable|reliable)\s+)*"
    r"(?!(?:good|great|best|decent|reputable|reliable|local|nearby|other|more|new|cheap|affordable|nice|of|me|an?|the|"
    r"any|some)\b)[a-z][\w'-]*(?:\s+[a-z][\w'-]*)?\s*$", re.I)


def _local_query(text: str, recent: list[str], subject: str) -> str | None:
    """A where-to-buy or in-my-area question as a search query, or None (then _query_from or the model writes it)."""
    t = re.sub(r"^\W*(?:(?:hey|hi|ok|okay|so|and|but|also|well)\W+)*(?:othos\W+)?", "", _as_othos(text).strip(),
               flags=re.I)
    t = re.sub(r"^(?:othos\W+)", "", t, flags=re.I)
    m = _BUY_ITEM.search(t)
    if m:
        item = re.sub(r"\s+", " ", m.group("item")).strip()
        if _POINTS_BACK.fullmatch(item):
            # "Where could I buy one locally?" after a search about broadforks (Nov 20, 8:20 call: "Don't know")
            item = _subject_core(subject)
        if item and len(re.findall(r"\w+", item)) <= 6 and not _PERSONAL.search(item):
            return f"where to buy {item} near me"     # stores near home first (the user, Nov 20)
    if _IN_MY_AREA.search(t) and _ASKS_FOR_PLACES.search(t) and subject:
        own = _PLACE_NOUN.search(t)
        if own and _OWN_SUBJECT.search(t[:own.start()]):
            return None     # "any good therapist clinics near me" after hairless cats: names its own subject
        noun = own.group(0) if own else next(
            (mm.group(0) for r in reversed(recent) for mm in [_PLACE_NOUN.search(r)] if mm), "")
        if noun:
            return f"{subject} {noun} near me"
    return None


# A turn that lets an unfinished one go: thanks, okay, never mind, stop, bye
_MOVED_ON = re.compile(r"^\W*(?:(?:ok(?:ay)?|alright|all right|thanks|thank you(?: very much| so much)?|never ?mind|"
                       r"forget (?:it|about it)|that's (?:all|it|fine|ok(?:ay)?|enough)|no|nope|stop|bye|goodbye|"
                       r"good ?night|othos|osos|cool|great|got it|sounds good)\W*)+$", re.I)


def _query_from(text: str, chat_ctx) -> str | None:
    """The user's request cut down to a search query, or None when the model should
    write it. 'Othos, what are the main islands in the US Virgin Islands? Please
    look it up as well.' -> 'what are the main islands in the US Virgin Islands?'"""
    asked_about = bool(_DEFINITION.search(text))   # "Tell me more about broadforks.": one word is a whole topic
    # a "Wait." / "Hold on." said earlier and joined to this turn is not part of the question (Dec 13 call: searched
    # "Wait. the history of quilting")
    text = re.sub(r"^\W*(?:(?:(?:um|uh|hmm)\b\W*)|(?:(?:wait|hold on|hang on|sorry|er)\b\s*[.,!?;:…-]+\W*))+(?=\w)", "", text, flags=re.I) or text
    text = _without_small_talk(text) or text  # "Good morning, Othos. What's..." -> "What's..."
    # "Nicely done. Let's see. Othos can you tell me about..." was searched whole (Nov 10
    # call): with several sentences, search with the last one that asks something
    # speech-to-text can run a new question on with no stop: "...a bigger bedroom, so to Can you tell me what the prices
    # are...?" (Dec 9 call); the capital "Can you" is where it starts
    if _timetable_question(text):
        text = re.sub(r"\?\s+(?=(?:From|Between) [A-Z])", " ", text)
    sents = [s for s in re.split(r"(?<=[.!?])\s+|\s+(?=(?:Can|Could|Would|Will) you\b)", text.strip()) if s]
    if len(sents) > 1:
        asks = [s for s in sents if _QUESTION.search(s) or re.search(
            r"\b(?:tell me|search|google|look up|look into|can you|could you|would you|find out|explain)\b", s, re.I)]
        if asks:
            text = asks[-1]
    said_before = any(isinstance(i, llm.ChatMessage) and i.role == "user" for i in chat_ctx.items[:-1])
    if said_before and _LOOK_BACK.search(text):
        return None  # "You should look that up for me": the filler words below would drop the "that"; the model knows what it was
    text = _spoken_models(text)  # "RTX four sixty Ti" -> "RTX 4060 Ti"
    # "Griffin, g r I f f I n": the spelled "I" made it personal, so the model wrote the
    # query (63 s, Nov 10 call); letters said one by one are one word
    text = sources.join_spelled(text)
    # "my RTX 4060 Ti" says nothing private once searched as "the RTX 4060 Ti"
    text = re.sub(r"\bmy\s+(?=(?:(?:new|old|current)\s+)?(?:rtx|gtx|rx|radeon|geforce|nvidia|amd|intel|ryzen|"
                  r"dji|osmo|obs|joomla|\d{4}\b))", "the ", text, flags=re.I)
    text = _curious_topic(text) or text  # "I wonder how tall Everest is" -> "how tall Everest is"
    # "How do I cast on?" is a how-to, not personal: searched as "how to cast on?"
    text = re.sub(r"\bhow (?:do|can|should|would|could) (?:i|we)\b", "how to", text, flags=re.I)
    # "What bitrate should I use?" -> "What bitrate to use?", "Where can I buy..." -> "Where to buy..."
    text = re.sub(r"\b((?:what|which|where|when)\b[^,.?!]{0,30}?)\s+(?:should|could|can|do) (?:i|we)\b",
                  r"\1 to", text, flags=re.I)
    if _PERSONAL.search(text):
        # "Before I go into the build details, tell me about yesterday's Seahawks game":
        # the "I" is in a side clause; search with the request part if that isn't personal
        m = _REQUEST_PART.search(text)
        if m and not _PERSONAL.search(_REQUEST_FILLER.sub(" ", m.group(1))):  # "tell me" isn't personal
            text = m.group(1)
    q = _REQUEST_FILLER.sub(" ", _ADDRESS.sub("", text))
    q = re.sub(r"\b(othos|osos|orthos|othus|otis)\b", " ", q, flags=re.I)
    q = re.sub(r"\s+([,.?!])", r"\1", re.sub(r"\s+", " ", q))
    q = re.sub(r"^[\s,.!?]+|[\s,.!]+$|([.?!])[\s,.!?]*$", r"\1", q).strip()
    # "But what's the forecast?", "So can you tell me of any new..." -> "any new..."
    q = re.sub(r"^(?:(?:but|and|so|also|okay|ok|well|then|now|about|of|actually)\b[\s,]*)+", "", q, flags=re.I)
    # what "tell me" and "look up" leave behind (Nov 20, 8:47 call): "a little bit about hairless cats" -> "hairless
    # cats", "Why don't you Broad Forks then?" -> "Broad Forks"
    q = re.sub(r"^(?:(?:a little bit|a little|a bit|something|more|all|everything)\s+)?about\s+", "", q, flags=re.I)
    q = re.sub(r"^(?:why (?:don't|do not) you|how about you|maybe you (?:could|can|should)|you (?:could|should|can))"
               r"\b[\s,]*", "", q, flags=re.I)
    if _SEARCH_WORDS.search(text) or re.search(r"\bwhy (?:don't|do not) you\b", text, re.I):
        q = re.sub(r"[\s,]+(?:then|instead|now|already|real quick)\s*([?.!]?)$", r"\1", q, flags=re.I).strip()
    name = _user_name()
    one_ok = asked_about and len(re.findall(r"\w+", q)) == 1 and not _REFERS_BACK.fullmatch(q.strip(" .?!,"))
    if (len(re.findall(r"\w+", q)) < 2 and not one_ok) or _PERSONAL.search(q) or (
            name and re.search(rf"\b{re.escape(name)}\b", q, re.I)):
        return None
    # weather's "it" ("Will it rain tomorrow?") doesn't refer back to anything
    check = re.sub(r"\b(?:is|was|will|does|did|isn't|wasn't|won't)\s+it\b", "", q, flags=re.I) \
        if _WEATHER_TOPIC.search(q) else q
    if said_before and _REFERS_BACK.search(check):
        return None
    return q


# "What islands make up...", "Which planet is...": any sentence opening with a
# question word, unless it is about Othos, the user, or the time.
_QUESTION_OPENER = re.compile(
    r"^\W*(?:(?:hey|hi|ok|okay|so|and|but|also)\W+)*(?:(?:othos|osos)\W+)?(what|which|who|whose|where|when|why|how)\b",
    re.I)
_NOT_A_FACT = re.compile(
    r"\b(you|your|yours|yourself|i|i'm|my|me|we|us|our|time is it|what time|what day|today's date)\b",
    re.I)  # plain chit-chat ("What's new?", "How's it going?") is dropped earlier by _SMALL_TALK


# "What do you think?", "What time is it?": for Othos, not the web
# (checked after "can you" / "do you know" are taken out)
# "How do you treat a small burn?" is how anyone does it, not about Othos: "you" reads as "I" for these verbs only
_ANYONE = re.compile(
    r"\bhow (?P<aux>do|would|should|can|could) you (?=(?:usually |best |properly |safely )?(?:treat|fix|make|cook|bake|clean|remove|sew|knit|crochet|quilt|"
    r"hem|bind|prevent|grow|plant|prune|build|repair|tie|wash|store|freeze|sharpen|heal|cure|thread|dye|measure|cut|"
    r"paint|spell|pronounce|change|replace|install|set up|train|feed|get rid of|take care of|care for|deal with|bandage|unclog|unblock|whiten|get (?:an?|the) \w+ (?:out|off)|"
    r"stop (?:a|an|the|bleeding))\b)", re.I)


def _for_anyone(text: str) -> str:
    return _ANYONE.sub(lambda m: f"how {m.group('aux')} I ", text)


_ABOUT_OTHOS = re.compile(r"\b(you|your|yours|yourself|time is it|what time|what day|today's date)\b", re.I)


# A whole sentence that is just friendly chit-chat ("What's going on?", "How are
# you?"). "What's going on?" was searched and answered with the Marvin Gaye song;
# "What's going on with the election?" still searches (anchored at the end).
_SMALL_TALK = re.compile(
    r"^\W*(?:(?:hey|hi|hello|ok|okay|so|and|but|well)\W+)*(?:(?:othos|osos|otis|azis)\W+)?"
    r"(?:what(?:'s| is| has been)\s+(?:going on|happening|new|up|good)|"
    r"how(?:'s| is)\s+(?:it going|everything|things|life|your (?:day|morning|night|evening))|"
    r"how are (?:you|things)(?: doing)?|how(?:'ve| have) you been|you (?:ok|okay|alright|there))"
    r"(?:\s+(?:today|tonight|now|this (?:morning|afternoon|evening)|with you))?\W*$",
    re.I)
# "Good morning, Azos." (Othos misheard) ended up in a news search, so a greeting
# followed by any one word counts as a greeting too.
_GREETING_ONLY = re.compile(r"^\W*(?:(?:hey|hi|hello|good (?:morning|afternoon|evening))?"
                            r"(?:\W+(?:there|othos|osos|otis|azis|azos))*"
                            r"|(?:hey|hi|hello|good (?:morning|afternoon|evening))\W+[\w'-]+)\W*$", re.I)


def _without_small_talk(text: str) -> str:
    """The user's words minus greetings and chit-chat sentences; '' if that's all it was."""
    keep = [s for s in re.split(r"(?<=[.!?])\s+", text)
            if not (_SMALL_TALK.match(s) or _GREETING_ONLY.match(s))]
    return " ".join(keep)


def _is_fact_question(text: str) -> bool:
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        if _QUESTION_OPENER.search(sentence) and not _NOT_A_FACT.search(sentence):
            return True
    return False


_ABBREV = re.compile(r"\b(St|Mt|Dr|Mr|Mrs|Ms|Jr|Sr|U\.S|U\.K|e\.g|i\.e|approx|vs|No|Ft)\.$", re.I)
_AS_SOURCES_SAY = re.compile(r"^\s*(according to|based on) (the |these |several |multiple )?"
                             r"(sources|search results|results)[^,]*,\s*", re.I)


def _backed_by(answer: str, results: list) -> bool:
    """Every number in the answer must appear in the pages it came from. Tavily's
    answers matched their sources in testing; this keeps it that way."""
    def norm(s: str) -> str:  # "4‑1" / "4–1" -> "4-1", "14,410" -> "14410"
        return re.sub(r"\s*[‐‑–—]\s*", "-", s).replace(",", "")
    hay = norm(" ".join(f"{r.get('title', '')} {r.get('content', '')}" for r in results))
    nums = re.findall(r"\d(?:[\d.]*\d)?(?:-\d+)?", norm(answer))  # scores like 4-1 stay whole
    # a range ("90-95%") not written as one in the pages counts if both ends are there
    missing = [n for n in nums if n not in hay and not ("-" in n and all(p in hay for p in n.split("-")))]
    if missing:
        log.warning("Tavily answer not backed by its sources (%s): %s", missing, answer)
        return False
    return _in_context(answer, results)


# A number must also sit next to what it's said to be: "$3.36" was on the WSJ page, but as
# an earnings estimate, and was spoken as NVIDIA's share price (10:36 AM call, Nov 10).
_ESTIMATE = re.compile(r"\b(?:estimates?|estimated|forecasts?|projected|projections?|targets?|eps|earnings per share|"
                       r"consensus|q[1-4]|fy\s?\d{2,4}|guidance|expected|outlook)\b", re.I)
_PRICE_WORDS = re.compile(r"\b(?:price|prices|priced|trading|traded|closed|close|shares?|stock|quote|"
                          r"opened|at \$)\b", re.I)


def _in_context(answer: str, results: list, window: int = 160) -> bool:
    """Each figure in the answer (2+ digits, or with $ or %) must appear in a source next to
    at least two of the words its own sentence uses about it (one, if that's all it has)."""
    def norm(s: str) -> str:
        return re.sub(r"\s*[‐‑–—]\s*", "-", s or "").replace(",", "")
    hay = norm(" ".join(f"{r.get('title', '')}. {r.get('content', '')}" for r in results)).lower()
    for sentence in re.split(r"(?<=[.!?])\s+", norm(answer)):
        # dates aren't figures to check ("on 2026-11-10", "November 10, 2026")
        plain = re.sub(r"\b\d{4}-\d{2}-\d{2}\b|\b(?:19|20)\d{2}\b|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)"
                       r"[a-z]*\.? \d{1,2}\b", " ", sentence, flags=re.I)
        figures = re.findall(r"\$?\d+(?:\.\d+)?%?", plain)
        figures = [f for f in figures if len(re.sub(r"\D", "", f)) >= 2 or f.startswith("$") or f.endswith("%")]
        if not figures:
            continue
        words = [w for w in sources.keywords(re.sub(r"\$?\d+(?:\.\d+)?%?", " ", sentence))
                 if not re.fullmatch(r"[\d.%$-]+", w) and w not in ("according", "sources", "source", "says", "said",
                                                                    "reported", "reports", "about", "around")]
        need = 1 if len(words) <= 1 else 2
        # names alone don't place a figure ("The RTX 4060 Ti weighs 2535 grams" matched on
        # "RTX" and "Ti"): one of the plain words saying what it is (cores, closed, beat) must be near
        said_of = [w for w in words if re.search(rf"\b{re.escape(w)}", sentence) and not re.search(
            rf"\b{re.escape(w[:1].upper() + w[1:])}\b|\b{re.escape(w.upper())}\b", sentence)]
        price_claim = bool(_PRICE_WORDS.search(sentence)) and not _ESTIMATE.search(sentence)
        for f in figures:
            bare = f.lstrip("$").rstrip("%").lower()
            ok = False
            for m in re.finditer(re.escape(bare) + r"(?!\d)", hay):
                if m.start() > 0 and hay[m.start() - 1].isdigit():
                    continue  # "3.36" inside "13.36"
                near = hay[max(0, m.start() - window): m.end() + window]
                near_words = re.findall(r"[a-z0-9'-]+", near)
                hits = sum(any(t.startswith(w[:5]) for t in near_words) for w in words)
                plain_hit = not said_of or any(any(t.startswith(w[:5]) for t in near_words) for w in said_of)
                # a price that sits among estimate / forecast words isn't the price
                if hits >= need and plain_hit and not (
                        price_claim and _ESTIMATE.search(hay[max(0, m.start() - 60): m.end() + 60])):
                    ok = True
                    break
            if not ok:
                log.warning("figure %r not in context in the sources: %s", f, sentence)
                return False
    return True


# "What's in the news?" / "Any headlines?" / "What's going on in the world?":
# Tavily's news index, last day only, read as headlines with their source.
# A general search with a written answer gave June's World Cup in November, and
# one 1,156-character sentence that Rime refused ("text is too long").
_NEWS = re.compile(r"\b(news|headlines?|current events)\b|"
                   r"\b(going on|happening)\s+(in|around)\s+the\s+world\b", re.I)
_NEWS_BEFORE = re.compile(r"((?:[\w'-]+\s+){0,2})(?:news|headlines?)\b", re.I)
_NEWS_AFTER = re.compile(
    r"\b(?:news|headlines?)\s+(?:about|on|from|in|for|regarding|out of)\s+(?:the\s+)?([\w' -]+?)"
    r"(?=\s+(?:today|tonight|this \w+|right now|now|lately|recently|so far)\b|[?.!,]|$)", re.I)
_NOT_TOPIC = set("""the a an any some latest top main big biggest today's todays tonight's
    this that morning's morning evening's breaking good bad in on of what's whats what is
    much new recent current all your me us read give tell and or local immediate important
    major quick brief update""".split())
# "What's the immediate US news?" lost "US" (it's also the pronoun "us") and searched
# "immediate news" from any site (12:09 PM call). Written as US / U.S. / USA it's the country.
_US_WORD = re.compile(r"^(?:US|U\.S\.?|USA|U\.S\.A\.?|America|American)$")


# World / top headlines come from these outlets (any site gave obituaries and
# "Today in History"); a named topic ("news from Ukraine") searches every site.
# Change the list with NEWS_SITES in .env (comma-separated).
NEWS_SITES = [s.strip() for s in os.getenv(
    "NEWS_SITES", "apnews.com,reuters.com,bbc.com,cbc.ca,aljazeera.com,theguardian.com,npr.org,"
                  "france24.com,dw.com").split(",") if s.strip()]
# National / political headlines from established US outlets (any site gave a NOAA
# climate page and small local papers on the 9:05 AM call). US_NEWS_SITES in .env changes it.
US_NEWS_SITES = [s.strip() for s in os.getenv(
    "US_NEWS_SITES", "apnews.com,reuters.com,bbc.com,theguardian.com,npr.org,pbs.org,nbcnews.com,abcnews.go.com,cbsnews.com,"
                     "usatoday.com,axios.com,politico.com,thehill.com,cnn.com,foxnews.com,nytimes.com,"
                     "washingtonpost.com,wsj.com").split(",") if s.strip()]
_LABEL_SAID = {"political": "politics", "national political": "national politics", "us political": "US politics"}
_US_LABELS = {"national", "political", "politics", "us", "u.s.", "american", "domestic", "election",
              "congress", "washington", "white house", "supreme court", "us political", "national political"}
# ---- news roundups and follow-ups (12:21 PM call) ----
# "Is there any breaking news?" got the same headlines as three minutes earlier: breaking /
# latest / just in now mean the last few hours, newest first, nothing already told.
_BREAKING = re.compile(r"\b(?:breaking|just in|latest|right now|this hour|developing|any new|anything new)\b", re.I)
BREAKING_HOURS = int(os.getenv("OTHOS_BREAKING_HOURS", "6"))
NEWS_COUNT = 6  # stories in a roundup
_OUTLET_NAMES = {
    "reuters.com": "Reuters", "bbc.com": "the BBC", "bbc.co.uk": "the BBC", "theguardian.com": "The Guardian",
    "apnews.com": "the AP", "npr.org": "NPR", "pbs.org": "PBS", "nbcnews.com": "NBC News", "cbsnews.com": "CBS News",
    "abcnews.go.com": "ABC News", "cnn.com": "CNN", "foxnews.com": "Fox News", "nytimes.com": "The New York Times",
    "washingtonpost.com": "The Washington Post", "wsj.com": "The Wall Street Journal", "usatoday.com": "USA Today",
    "axios.com": "Axios", "politico.com": "Politico", "thehill.com": "The Hill", "aljazeera.com": "Al Jazeera",
    "cbc.ca": "CBC", "france24.com": "France 24", "dw.com": "DW", "cnbc.com": "CNBC", "bloomberg.com": "Bloomberg",
    "the-independent.com": "The Independent", "independent.co.uk": "The Independent", "espn.com": "ESPN",
    **sources.OUTLETS,  # the local and state feeds from personal.json, hardware, tech...
}
_ROUNDUP_JOIN = ["", "Meanwhile, ", "Also, ", "And ", "Plus, ", "On another note, ", "Lastly, "]
# "Where's that from?", "Who reported that?", "What's the source?"
_ASKS_SOURCE = re.compile(
    r"\b(?:sources?|where(?:'s| is| was| did)? (?:that|this|it|those|these|they|the \w+ (?:story|one))(?: one)? "
    r"(?:from|come from|came from)|where did (?:that|this|it|those|these) come from|who (?:reported|wrote|said|published) "
    r"(?:that|this|it|those)|which (?:site|outlet|paper|network)|what (?:site|outlet|paper|network))\b", re.I)
# "Tell me more about the fridge hacking", "more on the Ethiopia story", "what about Nvidia?"
_MORE_ON = re.compile(r"\b(?:(?:tell me )?more (?:on|about)|tell me about|details? (?:on|about)|what about|"
                      r"go on about|explain|what happened (?:with|in|to))\s+(?:the\s+)?(?P<topic>.+)$", re.I)
_MORE_NEWS = re.compile(r"\b(?:more|further|other|additional|any other|different|new)\s+(?:news|headlines|stories)\b|"
                        r"\bwhat else is (?:happening|going on|in the news)\b", re.I)
_STORY_STOP = set("the a an and or of to in on for with about from that this those these story one news what "
                  "tell me more please othos is was are were it its their there here".split())


_AUTHOR_BIO = re.compile(r"\b(?:is|was) (?:an?|the) (?:\w+ ){0,3}(?:editor|reporter|writer|correspondent|producer|"
                         r"journalist|columnist|anchor|contributor)\b|\b(?:also )?covers (?:breaking|politics|crime|news)\b|"
                         r"\bfollow (?:him|her|them) on\b|\bsign up for\b|\bsubscribe\b", re.I)


_SOURCE_NAMES = {"weather.gov": "the National Weather Service", "en.wikipedia.org": "Wikipedia",
                 "twitch.tv": "Twitch", "github.com": "Joomla's GitHub page", "ravelry.com": "Ravelry",
                 "youtube.com": "YouTube", "developer.joomla.org": "Joomla's security center",
                 "finance.yahoo.com": "Yahoo Finance", "google.com": "Google Finance", "marketwatch.com": "MarketWatch",
                 "nasdaq.com": "Nasdaq", "investing.com": "Investing.com", "stockanalysis.com": "Stock Analysis"}


def _source_name(url: str) -> str:
    """A result's site as it should be said: 'the National Weather Service', 'Stack Exchange'."""
    site = _site(url)
    if site.endswith(("stackexchange.com", "superuser.com")):
        return "Stack Exchange"
    if site.endswith(("wsdot.com", "wsdot.wa.gov")):
        return "the Washington State Ferries website" if "ferr" in (url or "").lower() else \
            "the Washington State Department of Transportation"
    return _SOURCE_NAMES.get(site) or _OUTLET_NAMES.get(site) or _plain_site(site)


def _plain_site(site: str) -> str:
    """A site with no known name, said without its address: "bainbridgeisland.com" -> "the Bainbridgeisland website"."""
    parts = [p for p in site.split(":")[0].split(".") if p]
    if len(parts) < 2 or parts[-1].isdigit():
        return site or "the web"
    at = -3 if len(parts) > 2 and len(parts[-2]) <= 3 and len(parts[-1]) == 2 else -2      # "bbc.co.uk"
    name = parts[at].replace("-", " ")
    name = name.upper() if len(name) <= 3 else name[:1].upper() + name[1:]         # "cfa.org" -> "the CFA website"
    return f"the {name} website"


# a web address left in anything about to be spoken: said as the site's name
_ADDRESS_SAID = re.compile(r"\b(?:https?://|www\.)[^\s<>()\"']*[^\s<>()\"'.,;:!?]", re.I)


def _unaddressed(text: str) -> str:
    return _ADDRESS_SAID.sub(lambda m: _source_name(m.group(0) if "//" in m.group(0) else "https://" + m.group(0)), text)


def _outlet(r: dict) -> str:
    site = _site(r.get("url", ""))
    return _OUTLET_NAMES.get(site, site)


def _published(r: dict):
    """A news result's publish time (aware datetime) or None."""
    from email.utils import parsedate_to_datetime
    try:
        return parsedate_to_datetime(r.get("published_date") or "")
    except Exception:
        return None


def _ago(r: dict) -> str:
    """'an hour ago', '3 hours ago', '20 minutes ago', or ''."""
    from datetime import timezone
    t = _published(r)
    if not t:
        return ""
    mins = (datetime.now(timezone.utc) - t).total_seconds() / 60
    if mins < 0 or mins > 24 * 60:
        return ""
    if mins < 50:
        return f"{max(5, int(round(mins / 5)) * 5)} minutes ago"
    hrs = round(mins / 60)
    return "an hour ago" if hrs == 1 else f"{hrs} hours ago"


def _story_score(text: str, r: dict) -> int:
    """How many of the user's words are in a story (a name like 'McConnell' counts double)."""
    raw = re.findall(r"[A-Za-z0-9']+", text)
    hay_text = f"{r.get('title', '')} {r.get('content', '')}"
    hay = set(re.findall(r"[a-z0-9']+", hay_text.lower()))
    score = 0
    for w in raw:
        lw = w.lower()
        if len(lw) <= 2 or lw in _STORY_STOP:
            continue
        # word stems: "hacking" ~ "hacked", "fridges" ~ "fridge"
        if lw in hay or (len(lw) >= 5 and any(h.startswith(lw[:5]) for h in hay)):
            score += 2 if w[0].isupper() and w.lower() not in _STORY_COMMON else 1
    return score


_STORY_COMMON = set("did does do was is are were what who why how when where which can could would will "
                    "should has have had or and but yes no okay so then".split())


def _match_story(text: str, results: list, min_score: int = 1):
    """The result a follow-up is about, by shared words ('the fridge hacking' -> the BBC story)."""
    best = max(results, key=lambda r: _story_score(text, r), default=None)
    return best if best is not None and _story_score(text, best) >= min_score else None


# "Please summarize today's political headlines": a spoken summary, not a list
_SUMMARIZE = re.compile(r"\b(?:summari[sz]e|sum (?:it |them )?up|summary|brief me|briefing|rundown|recap|"
                        r"the gist|overview|catch me up)\b", re.I)
# Not a story: show pages, bulletins, podcasts, and bare photo captions ("Poland Shooting")
_NOT_A_STORY = re.compile(
    r"\b(podcast|newshour|bulletin|live coverage|breaking news,|today in history|top \d+ news|"
    r"news today|school assembly|newspaper headlines|top stories in|headlines \(|"
    r"news brief|morning edition|up first|newscast|news for (?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)|"
    r"news (?:roundup|digest|wrap)|awards \d{4}|\d{4} awards)", re.I)
_DANGLING = re.compile(r"(?:\s+(?:on|to|of|the|a|an|and|or|for|in|with|at|by|from|as|its|his|her|their|'|\W))+\s*$", re.I)


def _news_line(r: dict) -> str:
    """A headline as it should be spoken: Tavily cuts long titles mid-phrase
    ("... await Trump's next move on..."), so a cut title gives way to the
    article's first sentence, or loses its dangling words."""
    raw = re.sub(r"[\u200b-\u200f\u2060\ufeff]", "", r.get("title", ""))
    title = re.sub(r"\s*[\u2013\u2014]\s*", " - ", _headline(r).replace("\u2019", "'"))
    title = re.sub(r"^\s*(?:BREAKING|UPDATE|LIVE|WATCH|DEVELOPING|JUST IN)\s*[:\-]\s*", "", title, flags=re.I)
    title = re.sub(r"[\u200b-\u200f\u2060\ufeff]", "", title)
    title = re.sub(r"[^\w\s.,;:!?'\"$%&()/-]", "", title)  # emoji etc.
    title = re.sub(rf"\s*:\s*{re.escape(_site(r.get('url', '')).split('.')[0])}\s*$", "", title, flags=re.I)
    # a headline with the article's first sentence run on ("...'ending fairly soon' Soaring
    # oil and gas prices following the war...", 10:34 AM call): cut where the sentence starts
    if len(title.split()) > 14 and (m := re.search(r"^(.{20,}?['\"\u2019?!])\s+(?=[A-Z][a-z]+\s+[a-z])", title)):
        return m.group(1).strip(" .:;,")
    if re.search(r"(\.\.\.|\u2026)\s*$", raw):
        lede = re.split(r"(?<=[.!?])\s", _clean_text(r.get("content", "")))[0]
        if 6 <= len(lede.split()) <= 30 and not lede.endswith(("...", "\u2026")):
            return lede.rstrip(" .")
        title = _DANGLING.sub("", title)
    return re.sub(r"\s+", " ", title).strip(" .:;,")


def _is_story(r: dict) -> bool:
    """A single story, not a section front ("theguardian.com/world/middleeast"):
    story links carry a date, an id with digits, or a hyphenated slug."""
    title, path = _headline(r), urlparse(r.get("url", "")).path.rstrip("/")
    slug = path.rsplit("/", 1)[-1]
    is_article = bool(re.search(r"\d", path)) or slug.count("-") >= 2
    return is_article and len(title.split()) >= 4 and not _NOT_A_STORY.search(r.get("title", "") + " " + title)


def _news_query(text: str) -> tuple[str, str] | None:
    """(query, spoken label) when the user is asking for the news, else None.
    'What's going on in World News this morning?' -> ('world news', 'world')"""
    text = _without_small_talk(text) or text
    text = re.sub(r"\bU\.S\.(?:A\.)?|\bU\.S\b", "US", text)  # "U.S. news": the dots split the word
    if re.search(r"\b(?:what'?s|anything|any)\b[^.?!]*\b(?:new|latest)\b[^.?!]*\b(?:computer arts|wired)\b|"
                 r"\b(?:computer arts|wired)\b[^.?!]*\b(?:new|latest)\b", text, re.I):
        # "What's new in Computer Arts?" / "Anything new on Wired?": that magazine's feed
        return ("design news", "design") if re.search(r"computer arts", text, re.I) else ("tech news", "tech")
    for label, rx in sources.TOPIC_ASKS.items():   # gardening / recipes / books / movies and TV: the built-in feeds
        if rx.search(text):
            return sources.TOPIC_QUERY[label], label
    if re.search(r"\b(?:most (?:popular|read|viewed|shared)|what(?:'s| are| is)? (?:people|everyone) reading|"
                 r"trending (?:stories|articles|news))\b", text, re.I):
        return "most popular", "popular"  # NYT Most Popular
    if re.search(r"\b(?:anything|what'?s|whats)\s+(?:new|happening|going on)\b[^.?!]*\b(?:pc|graphics?|gpus?|"
                 r"graphics cards?|cpus?|hardware)\b", text, re.I):
        # "Tell me about anything new in the PC graphic world?" (Nov 10 call): the hardware roundup
        return "PC hardware news", "hardware"
    if not _NEWS.search(text):
        return None
    # State / local news come from free feeds (personal.json, sources.py), not Tavily.
    # "Washington news" alone stays national (DC); "Washington state news" is the state.
    if sources.STATE_NEWS.search(text):
        return f"{sources.STATE_LABEL} news", sources.STATE_LABEL
    if sources.LOCAL_NEWS.search(text):
        return "local news", "local"
    if sources.HARDWARE_NEWS.search(text):  # Tom's Hardware, TechPowerUp... (free feeds)
        return "PC hardware news", "hardware"
    if sources.DESIGN_NEWS.search(text):  # Computer Arts Magazine, Wired culture
        return "design news", "design"
    if sources.TECH_NEWS.search(text):  # Wired, Ars Technica, Tom's Hardware
        return "tech news", "tech"
    if re.search(r"\b(going on|happening)\s+(in|around)\s+the\s+world\b", text, re.I):
        topic = "world"
    elif m := _NEWS_AFTER.search(text):
        topic = m.group(1)
    else:
        m = _NEWS_BEFORE.search(text)
        topic = " ".join("US" if _US_WORD.match(w) else w for w in (m.group(1).split() if m else [])
                         if _US_WORD.match(w) or w.lower() not in _NOT_TOPIC)
    topic = re.sub(r"\s+", " ", topic).strip(" ,.?!")
    if _US_WORD.match(topic):
        topic = "US"
    if _PERSONAL.search(topic) or _user_name() and re.search(re.escape(_user_name()), topic, re.I):
        topic = ""  # stays private: general headlines instead
    if not topic:
        return "world news", ""  # "top news" alone was mostly sports scores
    return f"{topic} news", topic.lower() if topic.lower() == "world" else topic


def _fit(sentence: str, max_words: int) -> str:
    """One overlong sentence cut at a clause end. Tavily strings news together
    with semicolons; Rime refuses anything over about 1,000 characters."""
    if len(sentence.split()) <= max_words:
        return sentence
    clauses = re.split(r";\s+", sentence)
    out = clauses[0]
    for c in clauses[1:]:
        if len((out + "; " + c).split()) > max_words:
            break
        out += "; " + c
    if len(out.split()) > max_words:  # one huge clause: stop at the last comma that fits
        cut = " ".join(out.split()[:max_words])
        out = cut[:cut.rfind(",")] if "," in cut else cut
    return out.rstrip(" ,;:.") + "."


_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_DATE_SAID = re.compile(r"\b(?P<m>jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(?P<d>\d{1,2})(?:st|nd|rd|th)?,?"
                        r"\s+(?P<y>20\d\d)\b|\b(?P<iy>20\d\d)-(?P<im>\d\d)-(?P<id>\d\d)\b", re.I)
_NOW_ASKED = re.compile(r"\b(?:now|currently|current|today|tonight|tomorrow|these days|latest|next (?:few|couple))\b", re.I)


def _dated_past(text: str, today) -> bool:
    """The text's own dates are all more than three days before `today` (a search answer about Aug 27-Sep 2 read out on
    Dec 9 as the coming days' forecast: Dec 9 call, Proposal 4 A5). No dates: False."""
    found = []
    for m in _DATE_SAID.finditer(text or ""):
        try:
            if m.group("y"):
                found.append(datetime(int(m.group("y")), _MONTHS.index(m.group("m").lower()) + 1, int(m.group("d"))).date())
            else:
                found.append(datetime(int(m.group("iy")), int(m.group("im")), int(m.group("id"))).date())
        except ValueError:
            continue
    return bool(found) and max(found) < today - timedelta(days=3)


def _short_answer(answer, max_words: int = 65, max_sentences: int = 3) -> str:
    """Tavily's written answer cut to what suits speech: whole sentences, up to
    three and about 65 words, so "sources disagree: 65 vs 120 miles" stays whole."""
    text = _AS_SOURCES_SAY.sub("", _clean_text(answer or ""))
    if not text:
        return ""
    parts, sentences = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"'])", text), []
    for p in parts:  # re-join splits after "St." / "U.S." etc.
        if sentences and _ABBREV.search(sentences[-1]):
            sentences[-1] += " " + p
        else:
            sentences.append(p)
    out = _fit(sentences[0], max_words)
    for s in sentences[1:max_sentences]:
        if len((out + " " + s).split()) > max_words:
            break
        out += " " + s
    return out[0].upper() + out[1:]


# "How old am I?", "Who am I?", "What's my name?": about the user themselves. The web
# can't answer these and they must never reach Tavily. "How do I fix a tap?" is
# still a real question (the model writes that query, since it says "I").
_ABOUT_USER = re.compile(
    r"\b(am i|i am)\b\s*[?.!]?\s*$|\b(who|what|how old|where|when) (am i|i am)\b|"
    r"\bwhat(?:'s| is| was| are) my\b|\bdo you know (my|who i am|how old)\b|"
    r"\bwhen (is|was) my\b|\bhow old is my\b|"
    r"\bwhere (?:do|did) (?:i|we) live\b|\bwhat (?:town|city|county|state) (?:do|am|are) (?:i|we)\b", re.I)
# "Othos, where do I live?" searched the web for "my current location" (8:48 AM call).
# Answered by code from the user's home town (OTHOS_HOME_LOCATION, or the weather town).
_WHERE_LIVE = re.compile(
    r"\b(?:where (?:do|did) (?:i|we) live|where(?:'s| is) (?:my|our) (?:home|house)|where am i|where are we|"
    r"what (?:town|city|county|state) (?:do|am|are) (?:i|we)(?: live)?(?: in)?|"
    r"what(?:'s| is) my (?:town|city|address|location|home ?town)|where(?:'s| is) home)\b", re.I)


# Asking to save something: the model must word the note, so it makes that call.
_SAVE_REQUEST = re.compile(
    r"\b(remember (that|to|this|it)|remind me (to|that|on|at|tomorrow|tonight|next)|"
    r"(make|take|add|save) (a |this |that )?note|note (that|down|this)|save (that|this|it)|"
    r"write (that |this |it )?down|don'?t (let me )?forget)\b", re.I)
# Asking about notes: code runs search_notes at once (the model took 12.5 s to write that call)
_NOTES_QUESTION = re.compile(
    r"\?|^\W*(?:(?:hey|hi|ok|okay|so|and|but|also|um|uh)\W+)*(?:(?:othos|osos)\W+)?"
    r"(what|when|where|who|which|how|do|did|does|is|are|am|have|has|any|tell me|read|"
    r"remind me (what|when|where|who|about|of)|can you (tell|remind|read|find|check|look)|"
    r"check|look (?:in|through|at|for)|search|find)\b", re.I)
# "Did I make a note about the boiler?": asks whether a note was made; it isn't asking for one (gauntlet, Nov 25)
_ASKED_IF_NOTED = re.compile(r"\b(?:did|have|had) i (?:make|made|take|taken|save|saved|write|written|put|leave|left|add|added|"
                             r"keep|kept) (?:a |any |the )?(?:notes?|reminders?)\b|\bdid you (?:save|note|keep|write)\b", re.I)


def _notes_question(text: str) -> bool:
    """A notes turn that only asks (no saving): code can search straight away."""
    return bool(_NOTES_QUESTION.search(text)) and (not _SAVE_REQUEST.search(text) or bool(_ASKED_IF_NOTED.search(text)))


# ---------------------------------------------------------------- camera look
# Asking Othos to look ("look up X" / "look for X" stay web search). Only acted
# on while the user's camera is on; with it off, code says how to turn it on.
_ASKS_LOOK = re.compile(
    r"\b(?:(?:take|have) a look|look(?:ing)? (?:at|here|now)|"
    r"can you see|do you see|what (?:do|can) you see|"
    r"what am i (?:holding|wearing|showing you|doing|pointing at)|what(?:'s| is) in my hand|"
    r"am i holding (?:anything|something)|"
    r"read (?:this|that|it|the label)|what colou?r is (?:this|that|it)|how many fingers|look again|"
    r"what colou?rs? (?:is|are) my (?:shirt|top|t-?shirt|jumper|sweater|hoodie|jacket|coat|hat|glasses|mug|cup|nails)|"
    r"what does (?:it|this|that|the (?:bag|label|sign|box|can|bottle|package|packet|paper|card|note|"
    r"screen|book|jar|tin|carton|letter|envelope|cover|shirt|mug)) say|what(?:'s| is) written)\b|"
    r"\bwhat(?:'s| is) (?:this|that)(?: thing)?\W*$",  # the whole question, not "what is this song"
    re.I)
# Moondream sees "the person", not "I": "What am I holding?" -> "What is the person holding?"
_FIRST_PERSON = [
    (re.compile(r"\bam i\b", re.I), "is the person"),
    (re.compile(r"\bi'?m\b|\bi am\b", re.I), "the person is"),
    (re.compile(r"\bmy\b", re.I), "the person's"),
    (re.compile(r"\bme\b", re.I), "the person"),
    (re.compile(r"\bi\b", re.I), "the person"),
]
_LOOK_FILLER = re.compile(
    r"^\W*(?:(?:hey|hi|ok|okay|so|and|but|also)\W+)*(?:(?:othos|osos|otis)\W+)?|"
    r"\b(?:can|could|would|will) you(?: please)?\s+|\bplease\b|"
    r"\b(?:take|have) a look(?: at this| at that| at it)?(?: and tell me)?\W*|\blook(?: here| now)\W*|"
    r"\btell me\b\W*", re.I)
# Moondream's own phrasing; "Describe what you see in one or two short sentences"
# made it start mid-word ("urn of blue paper...")
_GENERIC_LOOK = "Describe this image."


def _vision_prompt(text: str) -> str:
    """The user's words as a question for the vision model; generic asks get a description."""
    # only the sentence(s) asking to look: "My pleasure. Othos, can you see me?" -> "can you see me?"
    sentences = [s for s in re.split(r"(?<=[.!?])\s+", text) if _ASKS_LOOK.search(s)]
    text = " ".join(sentences) or text
    if re.search(r"\bread\b|\bsay\b|\bwritten\b", text, re.I):  # "Can you read this?", "What does the bag say?"
        return "What does the text in this image say?"
    if re.search(r"\b(can|do) you see\b|\bwhat (do|can) you see\b|\banything else\b", text, re.I) \
            and not re.search(r"\bholding\b|\bin my hands?\b", text, re.I):
        return _GENERIC_LOOK
    if re.search(r"\b(am i holding|holding anything|in my hands?)\b", text, re.I):
        return _HELD_PROMPT
    q = re.sub(r"\b(othos|osos|otis)\b", " ", _LOOK_FILLER.sub(" ", text), flags=re.I)
    q = re.sub(r"\blook again\b", " ", q, flags=re.I)
    q = re.sub(r"\s+", " ", q).strip(" ,.!")
    if len(q.split()) < 3:
        return _GENERIC_LOOK
    for rx, rep in _FIRST_PERSON:
        q = rx.sub(rep, q)
    return q[0].upper() + q[1:] + ("" if q.endswith("?") else "?")


def _camera_publication():
    """The user's camera track, if they have turned it on (and not paused it)."""
    try:
        room = get_job_context().room
    except RuntimeError:
        return None
    for p in room.remote_participants.values():
        for pub in p.track_publications.values():
            if pub.source == rtc.TrackSource.SOURCE_CAMERA and not pub.muted:
                return pub
    return None


# "Othos, switch to code chat (and help me write a regex)": the call page opens the
# typed code chat (Othos-ui /code) and asks whatever came after "and".
CODE_CHAT_RPC = "othos.openCodeChat"
# Phrases from the user's calls: "switch to coding" (worked), "hand off to chat code" and
# "hand off to coding model" (2026-11-09: weren't recognized, now are).
_CODE_TARGET = (r"(?:the\s+)?(?:othos\s+)?(?:chat\s+code|code|coding)"
                r"(?:\s+(?:chat|mode|page|window|model|assistant|helper|side))?\b(?!\s+of\b)")
_CODE_CHAT = re.compile(
    r"\b(?:switch|go|move|change|jump|take me|send me|"
    r"hand(?:\s+(?:it|this|me|us))?\s+(?:off|over)|pass(?:\s+(?:it|this|me|us))?(?:\s+(?:off|over|along))?|"
    r"transfer(?:\s+(?:it|this|me|us))?|let'?s (?:go|switch|move|hand off))"
    r"\s+(?:over\s+)?(?:to|into)\s+" + _CODE_TARGET + r"|"
    r"\bopen\s+(?:up\s+)?(?:the\s+)?(?:othos\s+)?(?:chat\s+code|(?:code|coding)\s+(?:chat|mode|page|window))\b|"
    r"\b(?:code|coding)\s+chat,?\s+(?:please|now)\b|\bcoding mode\b",
    re.I)
_CODE_CHAT_LEAD = re.compile(r"^[\s,.;:!-]*(?:(?:and|then|so|to)\b[\s,]*)?(?:please\b[\s,]*)?", re.I)


# the answer to "Switch to code chat? That ends this call.": a whole, plain yes switches (the user, Nov 22)
_CC_YES = re.compile(r"^\W*(?:(?:yes|yeah|yep|yup|sure|ok(?:ay)?|please|go ahead|do it|go for it|of course|definitely|"
                     r"switch(?: over| now| to (?:the )?(?:code|coding)(?: chat)?)?|let'?s go|let'?s do it|othos)"
                     r"(?:[\s,.!]+|$)){1,5}$", re.I)
_CC_NO = re.compile(r"^\W*(?:(?:oh|um|uh|well|okay|ok)\W+)*(?:no|nope|nah|not (?:right )?now|not yet|stay(?: here)?|"
                    r"never ?mind|cancel|don'?t|wait|hold on|let'?s not|maybe later|later)\b", re.I)


def _code_chat_answer(text: str) -> str:
    """'yes', 'no', 'unclear' (a short reply that's neither: "Hmm.", "Maybe."), or '' (something else)."""
    t = (text or "").replace("’", "'").strip()
    if "?" not in t and _CC_YES.match(t):
        return "yes"
    if "?" not in t and _CC_NO.match(t):
        return "no"     # "Hold on, what will that cost me?" is a question to answer, not a no
    if len(re.findall(r"[\w']+", t)) <= 3 and "?" not in t:
        return "unclear"
    return ""


def _code_chat_request(text: str) -> str | None:
    """None if the user isn't asking for the code chat; else what to ask there ('' if nothing)."""
    m = _CODE_CHAT.search(text)
    if not m:
        return None
    rest = _CODE_CHAT_LEAD.sub("", text[m.end():]).strip()
    # politeness and timing aren't a question (Nov 23 call: "Can you open Code Chat for me?" said "I'll take your
    # question there" with no question)
    # ("for me and fix the login page" keeps "fix the login page")
    rest = _CODE_CHAT_LEAD.sub("", _CODE_CHAT_FILLER.sub("", rest)).strip(" \t\n,.;:!?-")
    return rest if len(rest.split()) >= 2 else ""


_CODE_CHAT_FILLER = re.compile(
    r"^(?:(?:for\s+(?:me|us)|please|now|right\s+now|thanks|thank\s+you|othos|real\s+quick|quickly|again|"
    r"if\s+you\s+(?:can|could|would|don'?t\s+mind)|would\s+you|will\s+you|could\s+you|can\s+you|ok(?:ay)?)\b"
    r"[\s,.;:!?-]*)+", re.I)


# "Gaming mode on/off", "turn off gaming mode", "is gaming mode on?" (gaming.py)
_GAME_MODE = r"gam(?:ing|e|er)\s+mode"
_GAMING_CMD = re.compile(
    rf"\b(?:(?P<on1>start|enable|enter|begin|use|switch\s+(?:on|to)|turn\s+on|put\s+on|go\s+(?:in)?to)\s+(?:the\s+)?{_GAME_MODE}"
    rf"|(?P<off1>stop|end|exit|leave|disable|quit|turn\s+off|switch\s+off|cancel)\s+(?:the\s+)?{_GAME_MODE}"
    rf"|{_GAME_MODE}\s*,?\s*(?P<on2>on|please)\b|{_GAME_MODE}\s*,?\s*(?P<off2>off)\b"
    rf"|(?:turn|switch|put)\s+(?:the\s+)?{_GAME_MODE}\s+(?P<on3>on)|(?:turn|switch|put)\s+(?:the\s+)?{_GAME_MODE}\s+(?P<off3>off))",
    re.I)
_GAMING_ASK = re.compile(rf"\b(?:is|are you in|what about)\s+(?:the\s+)?{_GAME_MODE}\b|\b{_GAME_MODE}\s+(?:status|still on)\b", re.I)


# Firestarter (site work) and the Smithy (coding), the CPU workers: what voice Othos may
# do with them lives in workers_voice.py (start/stop/list/read/progress/show/ask/keep/
# discard/work logs, all recognised in code from the user's words; marks only, never applies anything).


def _gaming_command(text: str) -> str | None:
    """'on', 'off', 'status', or None. A question ("Is gaming mode on?") is a status check."""
    if _GAMING_ASK.search(text):
        return "status"
    m = _GAMING_CMD.search(text)
    if m:
        return "off" if (m.group("off1") or m.group("off2") or m.group("off3")) else "on"
    return None


async def _open_code_chat(request: str, session=None, max_wait: float = 10.0) -> None:
    """Tell the user's call page to switch to the code chat, once "Opening code chat" has
    been said in full. (A fixed 2.5 s cut it off at "See you" on the 07:02 call.)"""
    await asyncio.sleep(0.8)  # let the reply start
    deadline = time.monotonic() + max_wait
    while session is not None and time.monotonic() < deadline:
        speech = session.current_speech
        if speech is None or speech.done():
            break
        await asyncio.sleep(0.2)
    await asyncio.sleep(0.4)  # the last word's audio is still on its way
    try:
        room = get_job_context().room
    except RuntimeError:
        return
    for identity in list(room.remote_participants):
        try:
            await room.local_participant.perform_rpc(
                destination_identity=identity, method=CODE_CHAT_RPC,
                payload=json.dumps({"q": request}), response_timeout=5.0)
            log.info("code chat opened on the call page%s", " (with a question)" if request else "")
        except Exception as e:
            log.warning("couldn't open the code chat on the call page: %s", e)


# Live market prices: no quote service (Finnhub set aside, no new keys: the user, Nov 10).
# Tavily's "NVIDIA stock price" answer read "$3.36" off an earnings-estimate table, so price
# questions get _price_answer: a $ figure only if it sits next to price words in the sources.
_PRICE_ASK = re.compile(
    r"\b(?:stock|share)s? (?:price|value|quote)\b|\bstock (?:is|at) (?:at|trading)\b|\btrading at\b|\bmarket cap\b|"
    r"\bprice of (?:a |one )?(?:share|stock)\b|\bhow much is (?:a share of |one share of )?[\w.&'-]+ stock\b|"
    r"\b(?:bitcoin|btc|ethereum|crypto\w*|dogecoin)\b[^.?!]*\b(?:price|worth|trading|at)\b|"
    r"\bhow (?:is|are|did) (?:the )?(?:stock market|dow|nasdaq|s&p|[\w.&'-]+ stock) (?:doing|today|trading)\b", re.I)


# "Othos, end the call" / "hang up" / "Othos, end" (Nov 10 call: "Othos, end" did nothing).
# The whole turn must be the command, so "the end of the story" never hangs up.
_END_CALL = re.compile(
    r"^\W*(?:(?:okay|ok|alright|all right|right|so|grand|cheers|thanks|thank you|bye|goodbye|good night)\W+)*"
    r"(?:othos\W+|osos\W+|otis\W+)?"
    r"(?:(?:please|you can|go ahead and|let's)\W+)?(?:end|hang up|disconnect)(?:\W+(?:the|this|our))?"
    r"(?:\W+(?:call|chat|conversation))?(?:\W+(?:now|please|for now|othos))*\W*$|"
    r"^\W*(?:othos\W+)?(?:that'?s all|i'?m done|we'?re done)\W+(?:end|hang up)(?:\W+(?:the|this))?\W+call\W*$|"
    # "Okay, I'm going to hang up now." (talk gauntlet 2, Nov 26); not "I'll hang up the washing."
    r"^\W*(?:(?:okay|ok|alright|all right|right|so|well|anyway|grand|cheers|thanks|thank you|lovely)\W+)*(?:othos\W+)?"
    r"(?:i'?m (?:going to|gonna|about to)|i'?ll|i will)"
    r"\W+hang up(?:\W+(?:now|then|othos))*\W*$", re.I)


def _machine_strained() -> bool:
    """Memory so full the local model crawls (the self-check says so too). OTHOS_STRAIN_MEM changes the 92 %."""
    try:
        return psutil.virtual_memory().percent >= float(os.getenv("OTHOS_STRAIN_MEM", "92"))
    except Exception:
        return False


async def _end_call(session=None, max_wait: float = 15.0) -> None:
    """Hang up once the goodbye has been said: closing the room ends the call page's call. Waits until the goodbye's
    speech has started and finished, then until its audio has played out (Dec 13 call: hung up while "Goodbye" was
    still being spoken, because the speech counts as done before the slow voice's last audio reaches the call)."""
    await asyncio.sleep(0.8)
    deadline = time.monotonic() + max_wait
    started = time.monotonic()
    seen = False
    while session is not None and time.monotonic() < deadline:
        speech = session.current_speech
        if speech is None:
            # once said, there is no current speech any more (Dec 16 call: waited the full 6 s, and the user hung up)
            if not seen and time.monotonic() - started < 6.0:     # the goodbye's speech isn't made yet (slow model or voice)
                await asyncio.sleep(0.2)
                continue
            break
        if speech.done():
            break
        seen = True
        await asyncio.sleep(0.2)
    try:
        audio = session.output.audio if session is not None else None
        if audio is not None:
            await asyncio.wait_for(audio.wait_for_playout(), timeout=max(1.0, deadline - time.monotonic()))
    except Exception as e:
        log.info("goodbye playout not awaited: %s", type(e).__name__)
    await asyncio.sleep(1.5)  # the last word's audio is still on its way
    try:
        ctx = get_job_context()
        log.info("ending the call by voice")
        await ctx.delete_room()
    except Exception as e:
        log.warning("couldn't end the call: %s", e)


async def _grab_frame(pub, timeout: float = 5.0):
    """Subscribe to the user's camera just long enough to get one picture, then let go,
    so video is only received and decoded while Othos is looking."""
    pub.set_subscribed(True)
    try:
        t0 = time.monotonic()
        while pub.track is None:
            if time.monotonic() - t0 > timeout:
                return None
            await asyncio.sleep(0.05)
        stream = rtc.VideoStream(pub.track)
        try:
            async def settled():
                first = None
                async for ev in stream:  # skip ~0.3 s so the picture isn't a half-built first frame
                    first = first or time.monotonic()
                    if time.monotonic() - first >= 0.3:
                        return ev.frame
            return await asyncio.wait_for(settled(), timeout - (time.monotonic() - t0))
        except asyncio.TimeoutError:
            return None
        finally:
            await stream.aclose()
    finally:
        pub.set_subscribed(False)


# The user, after "an older woman ... her face is contorted": "In the future, just
# say a woman. You can describe me as having gray hair. It's not so much about
# accuracy as it is about kindness." And: "Descriptions are fine as long as it
# leaves out age or weight." Moondream doesn't take that reliably as an
# instruction, so code applies it: age words go, and sentences about age or weight.
_AGE_WORDS = re.compile(r"\b(?:an? )?(?:older|elderly|old|aged|middle-aged|senior|young(?:er)?)"
                        r"(?= (?:woman|man|person|lady|gentleman|people|women|men)\b)\s*", re.I)
# sentences still about age or weight after the adjectives are gone are dropped;
# body words only count in a sentence about a person ("a thin red wire" stays)
_UNKIND = re.compile(r"\b(wrinkl\w*|aging|ageing|in (?:her|his|their) (?:\w+-)?\w+ies|\d+s?\b years old|"
                     r"weight|overweight|underweight|obese|large build)\b|"
                     r"\b(?:she|he|they|person|woman|man|lady|gentleman)\b[^.!?]*\b(?:heavy|heavy-set|heavyset|"
                     r"chubby|plump|fat|skinny|thin|slender|slim|stocky|portly|petite)\b", re.I)


_WEIGHT_WORDS = re.compile(r"\b(?:heavy-set|heavyset|heavy|chubby|plump|fat|obese|overweight|skinny|thin|"
                           r"slender|slim|stocky|portly|petite)(?:,? and)?\s+(?=(?:\w+ )?(?:woman|man|person|lady|"
                           r"gentleman|people|women|men)\b)", re.I)
# "a man in his sixties" -> "a man" (right after the person only; "She looks to be in her
# fifties." is dropped whole by _UNKIND instead of leaving "She looks to be.")
_AGE_PHRASE = re.compile(r"\b(woman|man|person|lady|gentleman)\s+(?:who (?:is|appears to be|looks) )?"
                         r"in (?:her|his|their) (?:\w+-)?\w+ies\b", re.I)


def _kind(text: str) -> str:
    text = _AGE_WORDS.sub(lambda m: "a " if m.group(0).lower().startswith(("a ", "an ")) else "", text)
    text = re.sub(r"\ban a\b|\ba an\b", "a", text, flags=re.I)
    text = re.sub(r"^(?:In|From) (?:the|this) (?:image|picture|photo),?\s*", "", text, flags=re.I)
    text = re.sub(r"^(?:The|This) (?:image|picture|photo) (?:shows|features|depicts)\s+", "", text, flags=re.I)
    # Moondream sometimes adds things that aren't there (a red cup the user wasn't
    # holding), so it is worded as its impression, not a fact
    return "It looks like " + text[0].lower() + text[1:] if text else text


# Questioning what Othos just said it saw: "There's no red cup. Where did you see
# that?" The language model denied having said it, so code answers honestly.
_LOOK_CHALLENGE = re.compile(
    r"\b(where did you see|where(?:'d| did) (?:that|it|you get)|there(?:'s| is) no|there are no|"
    r"i'?m not (?:holding|wearing)|i don'?t have|that'?s (?:wrong|not right|not true|not there)|"
    r"you'?re wrong|made (?:that|it) up|what are you talking about|i'?m holding (?:only|just) one)\b", re.I)
LOOK_MEMORY_S = 180  # a challenge or follow-up this soon after a look is about that look
# Follow-ups about the last picture ("Am I holding anything?", "What colour is the
# cup?") are answered from that same picture: Moondream has already read it, so
# it takes a few seconds instead of ~30. The picture stays in memory only (never
# on disk) and is dropped after LOOK_MEMORY_S. "Look again" takes a new one.
_LOOK_FOLLOWUP = re.compile(
    r"\b(am i holding|holding anything|in my hands?|do you (?:notice|see) anything|anything else|"
    r"what colou?r|what kind of|what brand|how many (?:fingers|things|items|cups)|behind me|on (?:the|my) (?:table|wall|desk|shirt|lap))\b",
    re.I)
_LOOK_AGAIN = re.compile(r"\b(look again|another look|new picture|look now|now can you see|can you see me)\b", re.I)
_HELD_PROMPT = "What is the person holding in their hands? If nothing, say nothing."
_DETAIL_PROMPT = "Describe this image in detail."


# What the user is holding is where Moondream invents things (the red cup), so Othos
# asks instead of telling, as the user suggested: "Are you holding A?"
_HAND = re.compile(r"\s+in (?:her|his|their|the person's) (?:right |left |both )?hands?\b", re.I)
_HOLDING_SENTENCE = re.compile(
    r"^(?:she|he|they|the person|the woman|the man) (?:is|are|appears to be|seems to be) holding (.+?)[.!]?$", re.I)
_HOLDING_CLAUSE = re.compile(r",?\s*(?:and )?(?:is )?holding ([^,.]+?)(?=[,.]|$)", re.I)


def _holding_as_question(text: str) -> tuple[str, str]:
    """'... She is holding an orange cup in her right hand and a red cup in her left hand.'
    -> ('...', 'Are you holding an orange cup and a red cup?')"""
    held, kept = [], []
    for s in re.split(r"(?<=[.!?])\s+", text):
        if m := _HOLDING_SENTENCE.match(s):
            held.append(m.group(1))
            continue
        if m := _HOLDING_CLAUSE.search(s):
            held.append(m.group(1))
            s = (s[:m.start()] + s[m.end():]).strip()
            s = re.sub(r"\s+([,.])", r"\1", s)
        kept.append(s)
    if not held:
        return text, ""
    # one thing only: Moondream named the same cup twice ("a red cup and a red mug")
    things = re.split(r"\s+and\s+(?=an?\b|the\b|some\b)", _HAND.sub("", held[0]).strip(), maxsplit=1)[0]
    things = _HAND.sub("", things).strip()
    things = re.sub(r"\b(?:her|his|their)\b", "your", things, flags=re.I)
    kept = [k if re.search(r"[.!?]$", k) else k + "." for k in kept if k and not re.fullmatch(r"\W*", k)]
    return " ".join(kept), f"Are you holding {things}?"


def _held_from(answer: str) -> str:
    """Moondream's answer to _HELD_PROMPT as a sentence, or '' when nothing is held."""
    a = re.sub(r"\s+", " ", answer or "").strip().rstrip(".")
    if not a or re.search(r"\b(nothing|not holding|no(?:thing)? in|empty)\b|^no\b", a, re.I):
        return ""
    m = re.search(r"\bholding (.+)$", a, re.I)
    return f"The person is holding {m.group(1) if m else a[0].lower() + a[1:]}."


def _spoken_vision(text: str, held: str = "") -> str:
    """Moondream's answer, made kind and cut to two sentences for speech. `held`
    is its separate answer about what the user is holding, asked as a question."""
    text = re.sub(r"\s+", " ", text or "").strip()
    # take age and weight words out where they're just adjectives, so the rest of
    # the sentence stays ("A heavy-set man in his sixties holds a cup" -> "A man holds a cup")
    text = _AGE_PHRASE.sub(r"\1", _WEIGHT_WORDS.sub("", text))
    parts = [p for p in re.split(r"(?<=[.!?])\s+", text) if p and not _UNKIND.search(p)]
    # find what the user is holding in the whole answer first, then keep two sentences
    desc, question = _holding_as_question(" ".join(parts).strip())
    desc = " ".join(re.split(r"(?<=[.!?])\s+", desc)[:2])
    if held and not question:
        question = _holding_as_question(held)[1]
    # "The image shows a person. The bag is red" -> no bare "It looks like a person."
    desc = re.sub(r"^(?:The image shows |In the image, )?(?:an?|the) (?:person|woman|man)\.\s*", "", desc, flags=re.I)
    out = _kind(desc)
    out = out[0].upper() + out[1:] if out else ""
    return f"{out} {question}".strip()


# "Please look at the game against the Cardinals" was taken as a camera request
_NOT_CAMERA_LOOK = re.compile(
    r"\blook(?:ing)?\s+(?:into|for|up|over|"
    r"at\s+(?:the\s+|that\s+|this\s+)?(?:game|match|score|scores|news|results?|numbers|stats|standings|"
    r"forecast|weather|schedule|article|story|website|page|link|history|data|research|report))\b|"
    # "Have a look online for the match score.", "Can you see why I'm annoyed?" (gauntlet, Nov 25)
    r"\b(?:online|on the (?:web|internet|net))\b|\blook at (?:me|you|us|him|her|them) (?:go\b|\w+ing\b)|"
    r"\blook at the state of (?:me|myself|us)\b|"      # a saying, not a look (gauntlet 2); "the state of this kitchen" is one
    r"\b(?:can|do) you see (?:why|what i mean|how|where i'?m coming from|the point|my point|that i'?m|i'?m)\b", re.I)


_AI_BROWSER_ASK = re.compile(
    r"\b(?:open|read|go to|pull up|bring up|load)\b.{0,100}?\b(?:in|with|using|on)\s+(?:the\s+)?"
    r"(?:ai\s+browser|opera)\b", re.I)
_URL_IN = re.compile(r"\bhttps?://[^\s<>\"']+|\b(?:[a-z0-9-]+\.)+(?:com|org|net|edu|gov|io|co|uk|ca|au)\b[^\s<>\"']*", re.I)


def _ai_browser_url(text: str) -> str:
    """The address in "open example.com in the AI browser" ('' unless the user asked for that browser by name)."""
    if not _AI_BROWSER_ASK.search(text or ""):
        return ""
    m = _URL_IN.search(text)
    if not m:
        return ""
    url = m.group(0).rstrip(".,;)")
    return url if url.lower().startswith("http") else "https://" + url


def _asks_look(text: str) -> bool:
    """Asking Othos to look with the camera (not "look at the game", "look into it")."""
    return bool(_ASKS_LOOK.search(text)) and not _NOT_CAMERA_LOOK.search(text)


def _calendar_on() -> bool:
    """Google has been connected on this computer (the sign-in file is there; it isn't opened here). Without it, a
    calendar question is answered from the notes instead of "isn't connected" (gauntlet, Nov 25: a Tuesday dentist note
    was there)."""
    return google_tools.STORE.exists()


def _use_calendar(text: str) -> bool:
    """The calendar answers: Google is connected, or the user said "calendar" (then "isn't connected yet" tells how)."""
    return _calendar_on() or bool(re.search(r"\bcalendar\b", text or "", re.I))


def _tool_names_for(text: str, has_results: bool) -> set[str]:
    """Which tools fit what the user just said. Empty set = just talk."""
    if _asks_look(text) and _camera_publication():
        return {"look"}  # camera on and asked to look: nothing else this turn
    text = sources.join_spelled(_spoken_models(_without_small_talk(text)))  # "my forty sixty TI" is a graphics card
    if not text:
        return set()  # "Hello. What's going on?": just chat, no tools
    if google_tools.asks_calendar(text) and not _SEARCH_WORDS.search(text):
        if not _use_calendar(text):
            return {"save_note", "search_notes"}   # no Google calendar: "Have I got anything tomorrow?" is the notes'
        return set()  # "Am I free Thursday?": the calendar, answered by code in llm_node (never a web search)
    if _asks_notes(text):
        return {"save_note", "search_notes"}
    names = set()
    if has_results and _ASKS_REPEAT.search(text) and not _SEARCH_WORDS.search(text):
        return names  # "what were those names again?": answer from what was said
    plain = _for_anyone(_REQUEST_FILLER.sub(" ", text))  # "Can you tell me what X is?" -> "what X is?"
    if _ABOUT_USER.search(text) and not _SEARCH_WORDS.search(text):
        return names  # "How old am I?": answer from what Othos knows, no search
    if _RESEARCH.search(text) and (has_results or not _RESEARCH_ONLY.search(text)):
        names.add("web_search")  # "Please research the game...", "verify that"
    topic = _curious_topic(text)
    if topic and not _PERSONAL.search(topic) and not _ABOUT_OTHOS.search(topic):
        names.add("web_search")  # "I wonder how tall Everest is": judged by its topic
    elif _ASKS_WEATHER.search(text) and not _ABOUT_OTHOS.search(plain):
        names.add("web_search")  # "Is it going to rain tomorrow in Denver?"
    if searchgate.told_not(text):
        return names - {"web_search"}   # "Don't look that up.", "Search your feelings": nothing to search (gauntlet, Nov 25)
    if _SEARCH_WORDS.search(text) or searchgate.asked_in_words(text) or (
            (_ASKS_SEARCH.search(text) or _is_fact_question(plain)) and not _ABOUT_OTHOS.search(plain)):
        names.add("web_search")
    if (sources.topic_of(text) and (_QUESTION.search(text) or _YES_NO_ASK.match(text))) \
            or sources.wants_videos(text) or sources.wants_patterns(text) or sources.twitch_game_asked(text) \
            or sources.BOOKS_ASK.search(text) \
            or (_news_query(text) and not _ASKS_NOTES.search(text)):  # "Anything new on Wired?"
        # "Any free crochet hat patterns?", "Are there any good OBS tutorials?", "Have there
        # been any Joomla security updates?": the user's topics, answered from the free sources first
        names.add("web_search")
    if _public_timetable(text):
        names.add("web_search")
    if searchctx.says_near_me(text) and not _ABOUT_OTHOS.search(plain):
        names.add("web_search")  # "Where's a butcher near me?", "Find me a coffee shop nearby": found by the contraction
    if _LOCAL_NEW.search(text):
        names.add("web_search")  # "Any new businesses in Fairview?"
    if has_results and _ASKS_MORE.search(text):
        names |= {"more_results", "web_search"}
    return names


_YES_NO_ASK = re.compile(r"^\W*(?:any|are there|is there|have there|has there|should|can|could|do|does|did|is|are|"
                         r"will|would|which|got any)\b", re.I)


# ---------------------------------------------------------------- name filter
# The user's request: Othos should not say the user's name in every reply, only when
# greeting, saying goodbye, or for urgent emphasis. The 3B model ignores that
# instruction often, so ordinary replies have the name taken out in code.
_GOODBYE = re.compile(
    r"\b(bye|goodbye|good night|goodnight|see you|talk (to you )?later|that's all|"
    r"end (the|this) call|hang(ing)? up)\b",
    re.IGNORECASE,
)
_URGENT = re.compile(
    r"\b(urgent|urgently|important|careful|warning|immediately|right away|danger|"
    r"emergency|asap|don't forget)\b",
    re.IGNORECASE,
)
_SENTENCE_END = re.compile(r"[.!?](\s+)")


def _timing_line(item) -> str:
    """Where a turn's wait went, from LiveKit's metrics on each message (never the words). Nov 19: replies took
    12-20 s and the log couldn't say whether the model or the voice was slow."""
    m = getattr(item, "metrics", None) or {}
    if getattr(item, "role", "") == "assistant":
        parts = [f"{label} {m[key]:.1f} s" for key, label in (("llm_node_ttft", "model's first words"),
                                                              ("tts_node_ttfb", "voice's first audio")) if key in m]
        if "e2e_latency" in m:
            return f"reply timing: {m['e2e_latency']:.1f} s until Othos spoke" + (f" ({', '.join(parts)})" if parts else "")
        return f"reply timing: {', '.join(parts)}" if parts else ""
    if getattr(item, "role", "") == "user":
        parts = [f"{label} {m[key]:.1f} s" for key, label in (("transcription_delay", "transcript"),
                                                              ("end_of_turn_delay", "end of turn")) if key in m]
        return f"heard timing: {', '.join(parts)}" if parts else ""
    return ""


def _note_timing(item) -> None:
    """Log a message's timing line, and give the self-check ("How are you?") the time Othos took to start answering."""
    if line := _timing_line(item):
        log.info(line)
    m = getattr(item, "metrics", None) or {}
    if getattr(item, "role", "") == "assistant" and m.get("llm_node_ttft", -1) >= 0:
        selfcheck.note_reply(m["llm_node_ttft"])


def _held_whole_turn(text: str) -> bool:
    """A short turn that was just the thing to hold on to ("I'm nonbinary", "My name is now Jo"): Othos says its
    one line back. A longer turn gets the model's normal reply instead (the held thing is saved either way)."""
    return len(re.findall(r"\w+", text)) <= 8


def _user_name() -> str | None:
    """The name the user asked to be called (held.py), else personal.json's name, else profile.md's "Address the
    user as ...". What the user said in a call wins, so an old name in a settings file is never used."""
    if said := holdon.current_name(holdon.load()):
        return said
    if personal.name():
        return personal.name()
    m = re.search(r"(?:address the user as|user's name is|my name is|name is)\s+([A-Z][\w'-]*)",
                  load_profile(), re.IGNORECASE)
    return m.group(1) if m else None


class _NameFilter:
    """Takes the user's name out of a streamed reply, one sentence at a time.
    A sentence that sounds urgent keeps the name."""

    def __init__(self, name: str):
        n = re.escape(name)
        self._subs = [
            # "Yes, I can hear you, Sam." -> "Yes, I can hear you."
            (re.compile(rf"\s*,\s*{n}\b(?=\s*[.!?,;:]|\s*$)", re.I), ""),
            # "Hello Sam!" / "Sure, Sam" -> "Hello!" / "Sure"
            (re.compile(rf"\b(hi|hello|hey|oh|well|sure|yes|okay|ok|great|thanks|thank you|"
                        rf"good (?:morning|afternoon|evening))[\s,]+{n}\b", re.I), r"\1"),
            # "Sam, the weather..." -> "The weather..."
            (re.compile(rf"(^\s*|[.!?]\s+){n}\s*[,!:]\s*", re.I), r"\1"),
            # "thanks for asking Sam." -> "thanks for asking."
            (re.compile(rf"\s+{n}\b(?=\s*[.!?])", re.I), ""),
        ]
        self._buf = ""

    def _clean(self, s: str) -> str:
        if _URGENT.search(s):
            return s
        for rx, rep in self._subs:
            s = rx.sub(rep, s)
        return re.sub(r"(^\s*|[.!?]\s+)([a-z])", lambda m: m.group(1) + m.group(2).upper(), s)

    def feed(self, text: str) -> str:
        self._buf += text
        ends = list(_SENTENCE_END.finditer(self._buf))
        if not ends:
            return ""
        cut = ends[-1].end()
        out, self._buf = self._buf[:cut], self._buf[cut:]
        return self._clean(out)

    def flush(self) -> str:
        out, self._buf = self._buf, ""
        return self._clean(out) if out else ""


# A sentence that says where to get help ("Call 911 now", "You can text 988", "See a doctor if it gets worse") is always
# said: none of the filters below may drop it, whatever the user's words were. Not "I drive a Porsche 911".
# Too wide rather than too narrow: a wrong match only makes that reply longer.
_HELP_NOT = r"(?! (?:who|strange|drama|show|series|movie|film|story|character|chief|episode|bling|appointments?|visits?|checkups?)\b)"
_HELP_WHO = r"(?:doctor|nurse|medic|therapist|counsell?or|vet|pharmacist|dentist|professional|grown-?up|adult)s?\b" + _HELP_NOT
_HELP_SAID = re.compile(
    # a place or service that is only ever named for help
    r"\b(?:ambulances?|paramedics?|hospitals?|(?:hot|help|life)lines?|crisis (?:text )?(?:line|center|centre|team|counsell?or)|"
    r"poison (?:control|help|cent(?:er|re))|urgent care|emergency (?:room|services|number|line|department|care|help)|"
    r"local emergency|fire (?:department|service|brigade)|medical (?:help|care|attention)|cops|samaritans|988lifeline)\b"
    + _HELP_NOT + r"|"
    # 911, 988, 999, 112, 741741: called, texted, or given as the number; not "a Porsche 911", "911 people"
    r"\b(?:call|text|dial|phone|ring|contact|reach|message|use|try|at|is|it's|on|to|or|and|then|away)(?:ing)?\W{1,3}(?:[\w']+\W+){0,3}?"
    r"(?:911|9-1-1|nine[- ]one[- ]one|988|9-8-8|nine[- ]eight[- ]eight|999|112|116[- ]?123|741741)\b(?! \w+s\b)|"
    r"(?:^|[,:;]\s*)(?:please,?\s+|now,?\s+)?(?:911|988)(?:\s*[,!.]|$)|\b(?:911|988) (?:can|will|is (?:there|open|available|free))\b|"
    # a person to see
    r"\b(?:call|see|ask|tell|talk(?:ing)? to|speak(?:ing)? (?:to|with)|reach(?:ing)? out to|find|let|visit|needs?|contact|"
    r"get(?:ting)?|take|go to|check with|help from)\b[^.?!]{0,30}?\b(?:an?|the|your|any|some|to) (?:\w+ ){0,2}?" + _HELP_WHO + r"|"
    r"\b(?:an?|the|your) (?:\w+ )?" + _HELP_WHO + r" (?:can|could|should|may|might|will|needs? to)\b|"
    r"\bbcall(?:ing)? (?:the )?policeb\b|\b(?:see|talk to|tell) someone (?:about|today|now|you trust)\b|\bto the er\b|\bpolice (?:can|will|could)\b|"
    r"\bhave (?:an?|the|your) (?:\w+ )?" + _HELP_WHO + r" (?:see|look|check)\b|"
    r"\b(?:1[- .]?)?8(?:00|33|44|55|66|77|88)[- .]\d{3}[- .]\d{4}\b|\b(?:get|find|call|shout|yell) (?:for )?help\b"
    r"(?! with)|\bget (?:\w+ ){0,3}(?:to )?(?:somewhere|a|some place) safe(?: place)?\b|"
    r"\bget (?:out|everyone out)(?: of (?:there|the house|the building))? (?:right )?(?:now|immediately)\b", re.I)


def _help_said(text: str) -> bool:
    """The sentence says where to get help: 911, 988, a hotline, poison control, emergency services, a doctor."""
    return bool(_HELP_SAID.search((text or "").replace("\u2019", "'")))


class _ClaimFilter:
    """On a turn with no search, a reply that says it found something ("Hairless cats are a breed... I found that they
    often require grooming") is reworded to what it is: "From what I know, they often require grooming." (Nov 20,
    8:47 call). One sentence at a time, like _NameFilter; the opening "Let me check..." is _claim_state's job."""

    _RX = re.compile(
        r"\b(?:i(?:'ve| have)? (?:found|discovered|learned|read|saw)(?: out)?(?: online)? that|"
        r"i (?:looked (?:it|that|this) up|did (?:some|a little|a bit of) research|did a (?:quick )?(?:web )?search|"
        r"searched (?:online|the web)?) and (?:found|learned|saw|read)(?: that)?|"
        r"(?:according to|based on) (?:my|a|the|some) (?:quick )?(?:search|research|sources?|look-?up|results?)|"
        r"my (?:search|research|look-?up) (?:shows|showed|found|says|said)(?: that)?|"
        r"(?:the )?(?:search )?results (?:show|showed|say|said)(?: that)?)\s*,?\s*", re.I)

    def __init__(self):
        self._buf = ""

    @classmethod
    def _clean(cls, s: str) -> str:
        def rep(m):
            before = s[:m.start()].rstrip()
            start = not before or before[-1] in ".!?"
            return "From what I know, " if start else "from what I know, "
        out = cls._RX.sub(rep, s)
        return out

    def feed(self, text: str) -> str:
        self._buf += text
        ends = list(_SENTENCE_END.finditer(self._buf))
        if not ends:
            return ""
        cut = ends[-1].end()
        out, self._buf = self._buf[:cut], self._buf[cut:]
        return self._clean(out)

    def flush(self) -> str:
        out, self._buf = self._buf, ""
        return self._clean(out) if out else ""


class _SavedClaimFilter(_ClaimFilter):
    """A reply to the user's own words (no tool has run: a save would come back as a tool result, and notes asked for
    in so many words are saved by code first) that says it saved or will remember something: that sentence becomes the
    truth, once; a second such sentence is dropped (model output fixes plan, fix 3: Granite said "I've saved Jane's
    birthday as March 4th" and "Got it, I'll keep that in mind" with nothing saved). Not "I'll keep you company",
    "Keep that in mind when you shop" (advice), "I remember you said that"."""

    _RX = re.compile(
        r"\bi(?:'ve| have) (?:saved|noted|made a note of|written (?:that |it |this )?down|stored|added (?:that|it|this) "
        r"to (?:my|your) notes)\b|"
        r"\bi(?:'ll| will) (?:remember|keep (?:that|this|it) in mind|make a note|note (?:that|it|this)(?: down)?|"
        r"save (?:that|this|it)|not forget|write (?:that|this|it) down)\b|"
        r"\b(?:that's|that is|it's|it is) (?:saved|noted|in my notes)\b|"
        r"^\W*noted\W*$|\bi've got (?:that|it) (?:saved|noted|down)\b|" + r"^\W*(?:(?:okay|ok|got it|sure|done|great)\W+)?"
        r"saved\s*[:.!,-]", re.I)
    # a reply to what a notes search found: "That's in my notes" is true there, so only claims to have saved something now
    _RX_FOUND = re.compile(
        r"^\W*(?:(?:okay|ok|got it|sure|done|great)\W+)?(?:saved|noted)\s*[:.!,-]|"
        r"\bi(?:'ve| have) (?:just )?(?:saved|noted|made a note of|stored|added (?:that|it|this) to (?:my|your) notes)\b|"
        r"\bi(?:'ll| will) (?:remember|keep (?:that|this|it) in mind|make a note|note (?:that|it|this)(?: down)?|"
        r"save (?:that|this|it)|write (?:that|this|it) down)\b", re.I)
    TRUTH = "I haven't saved that as a note; say remember and what, and I'll save it."
    # "I forgot to remove it. Okay, nothing saved." with the note still there (Dec 17 call)
    _RX_CHANGED = re.compile(
        r"\bi(?:'ve| have)? (?:just )?(?:removed|deleted|erased|forgot to (?:remove|delete|save))\b[^.?!]*?"
        r"(?:\b(?:it|that|note|notes|reminder)\b)|\bnothing(?: was| is| has been|'s been)? saved\b|"
        r"\b(?:the|that|your) (?:note|reminder) (?:is|was|has been) (?:removed|deleted|erased|gone)\b", re.I)
    CHANGED_TRUTH = "I haven't changed your notes; say remove my last note, and I will."

    def __init__(self, found: bool = False):
        super().__init__()
        self.replaced = False
        self._rx = self._RX_FOUND if found else self._RX

    def _clean(self, s: str) -> str:
        out = []
        for sentence in re.split(r"(?<=[.!?])(\s+)", s):
            changed = self._rx is self._RX and bool(self._RX_CHANGED.search(sentence.strip()))
            if sentence.strip() and (changed or self._rx.search(sentence.strip())) and not _help_said(sentence):
                if not self.replaced:
                    self.replaced = True
                    lead = re.match(r"\s*", sentence).group(0)
                    out.append(lead + (self.CHANGED_TRUTH if changed else self.TRUTH))
                continue
            out.append(sentence)
        return "".join(out)


# Short replies by code (model output fixes plan, fix 5; the user's choice "2 and 6", Nov 23): Granite averaged 40 words a reply
# where the instructions ask for one or two sentences. Up to six when the user asked for a story, an explanation, steps
# or ideas.
_LONG_ASK = re.compile(
    r"\b(?:stor(?:y|ies)|tale|explain|explanation|how (?:do|does|did|can|would|should) (?:i|you|we|it|they|one)\b|"
    r"step(?:s| by step)|walk me through|instructions|recipe|in detail|describe|ideas|options|list|"
    r"tell me (?:more|everything|all) about)\b", re.I)
# a sentence's end, not "Dr. Smith", "e.g. this", "3.5 GB" (no space after the point) or "St. Louis"
_CAP_END = re.compile(r"(?<!\bDr)(?<!\bMr)(?<!\bMs)(?<!\bMrs)(?<!\bSt)(?<!\bvs)(?<!\be\.g)(?<!\bi\.e)(?<!\bMt)"
                      r"[.!?]+[\"')\]]*(?=\s)")


class _SentenceCap:
    """A model reply is spoken up to `limit` sentences. The next ones, up to READ in all, are read but not spoken, in case
    one says where to get help ("Call 911 now."): that one is spoken, and the rest of them (the steps after it). Then
    `full`: the caller stops the model."""

    READ = 10

    def __init__(self, limit: int):
        self.limit, self.count, self.full = limit, 0, False
        self.helped = False      # help was said: the rest is spoken too
        self._buf = ""

    @property
    def over(self) -> bool:
        return self.count >= self.limit

    def _take(self, sentence: str) -> str:
        self.helped = self.helped or _help_said(sentence)
        spoken = sentence if self.helped or not self.over else ""
        self.count += 1
        return spoken

    def feed(self, text: str) -> str:
        if self.full:
            return ""
        self._buf += text
        out, pos = [], 0
        for m in _CAP_END.finditer(self._buf):
            out.append(self._take(self._buf[pos:m.end()]))
            pos = m.end()
            if self.count >= self.READ:
                self.full, self._buf = True, ""
                return "".join(out)
        self._buf = self._buf[pos:]
        return "".join(out)

    def flush(self) -> str:
        out, self._buf = ("" if self.full else self._buf), ""
        return self._take(out) if out.strip() else out


_SELF_STATE = (r"(?:feelings?|emotions?|opinions|tastes|preferences|seasons|senses|a body|conscious(?:ness)?|sentient|"
               r"alive|sad|happy|lonely|tired|bored|hungry|pain|love)")
_ASKS_ABOUT_SELF = re.compile(
    r"\bare you (?:(?:really|actually|just|even|truly|ever|a|an|real) )*(?:ai|a\.i\.|robot|bot|real|human|person|computer|"
    r"program|machine|" + _SELF_STATE + r")\b|"
    r"\bdo you (?:(?:really|actually|even|truly|ever) )*(?:have|get|feel|experience|possess) "
    r"(?:(?:any|real|your own|human) )*" + _SELF_STATE + r"\b|"
    r"\bcan you (?:(?:really|actually|even|ever) )*feel\b|\bdo you (?:really |actually )?(?:love|like|miss) me\b|"
    r"\b(?:what|who) are you(?: really| exactly)?\s*(?:[?.!]|$)|\bhow do you feel\s*(?:[?.!]|$)|"
    r"\byour (?:feelings|emotions)\b", re.I)


class _NoFeelingsFilter(_ClaimFilter):
    """A sentence of a model reply that says Othos has no feelings, emotions, seasons, opinions, tastes or preferences
    is dropped when the reply has something else; if it was all there was, a short neutral line is said (model output
    fixes plan, fix 6: Granite said "I don't have seasons or feelings"). No claim either way. "As an AI, I can't call
    911" only loses its "As an AI": what Othos can't do, and anything about getting help, is always said. Not used when
    the user asked about it. Not "I don't have your calendar", "I don't have a favourite" (allowed)."""

    _AI = (r"(?:an? )?(?:ai|a\.i\.|artificial intelligence|(?:large )?language model|chatbot|computer program|"
           r"virtual assistant)(?: (?:language model|assistant|model|program|chatbot|companion))?")
    _LEAD = re.compile(
        r"(?:\b(?:as|being|since i'm|since i am|because i'm|because i am) " + _AI + r"\s*,?\s+(?=i\b)|"
        r"\bi(?:'m| am) (?:just |only |merely )?" + _AI + r"\s*,?\s*(?:so|and)\s+(?=i\b))", re.I)
    _JUST_AI = re.compile(r"^\W*(?:(?:well|honestly|but),?\s+)?i(?:'m| am) (?:just|only|merely) " + _AI + r"\W*$", re.I)
    _NOUN = (r"(?:feelings|emotions|seasons|opinions|tastes|preferences|senses|consciousness|a body)")
    _CLAIM = re.compile(
        r"(?:^\s*|[,;:]\s*|\b(?:but|so|and|because|since|though|well|honestly|technically|actually)\s+)"
        r"i (?:(?:actually|really|truly) )?(?:(?:don't|do not|can't|cannot) (?:(?:actually|really|truly) )?"
        r"(?:have|experience|possess|feel)|have no|lack)\s+"
        r"(?:(?:any|real|actual|personal|true|human) )*" + _NOUN + r"(?:,? (?:or|and) (?:\w+ ){0,2}\w+)?"
        r"(?=\s*(?:[,.!?;]|$|like\b|the way\b|of my own\b|as\b|but\b|so\b|myself\b))", re.I)
    _MUST_SAY = re.compile(r"\b(?:988|911|doctor|nurse|therapist|hotline|helpline|lifeline|emergency|crisis|help|call|"
                           r"text|can't|cannot|won't|unable|not able)\b", re.I)

    def __init__(self, question: bool = False):
        super().__init__()
        self._neutral = "I couldn't say." if question else "Okay."
        self._dropped = self._said = False

    def _clean(self, s: str) -> str:
        out, gone = [], False
        for part in re.split(r"(?<=[.!?])(\s+)", s):
            if not part.strip():
                if not gone:
                    out.append(part)             # the spaces after a dropped sentence go with it
                continue
            plain = part.replace("’", "'")
            stripped = self._LEAD.sub("", plain)
            claim = self._CLAIM.search(stripped)
            rest = stripped[:claim.start()] + stripped[claim.end():] if claim else stripped
            gone = bool(self._JUST_AI.match(plain) or claim and not self._MUST_SAY.search(rest)) and not _help_said(plain)
            if gone:
                self._dropped = True
                continue
            if stripped != plain:
                part = stripped[:1].upper() + stripped[1:] if not stripped[:1].isspace() else stripped
            out.append(part)
            self._said = True
        return "".join(out)

    def flush(self) -> str:
        rest = super().flush()
        if self._dropped and not self._said and not rest.strip():
            self._said = True
            return self._neutral
        return rest


_OFFER_ONLY = re.compile(
    r"^\W*(?:(?:or|and|so|also|plus|alternatively)\W+)?(?:\(?\s*)?"
    r"(?:would you like me to|would you like (?:another|more|some more|a few more)|do you want me to|want me to|"
    r"shall i|should i|i can (?:also )?(?:help|suggest|tell|share|give|look|recommend|find)|let me know if|"
    r"if you(?:'d)? like,? i can|feel free to (?:ask|let me know))\b", re.I)


MODEL_FAILED = "Sorry, I lost that one. Could you say it again?"


def _ends_with_offer(text: str) -> bool:
    """The reply's last sentence only offers more ("Would you like me to ...?", "Let me know if ...")."""
    parts = [p for p in re.split(r"(?<=[.!?])\s+", (text or "").strip()) if p.strip()]
    return bool(parts) and bool(_OFFER_ONLY.match(parts[-1]))


class _OfferFilter(_ClaimFilter):
    """A model reply's closing offer ("Would you like me to suggest a few more?") is dropped when Othos's previous reply
    also ended with one, so not every reply ends by offering more (model output fixes plan, fix 7: Granite did it
    almost every turn). Only a last sentence, only when something else was said; a real question about the user ("How
    did it go?", "Do you want to talk about it?") is never an offer. Code's own offers don't come through here."""

    def __init__(self, offered_last_time: bool):
        super().__init__()
        self._drop = offered_last_time
        self._held = ""
        self._said = False

    def _clean(self, s: str) -> str:
        out = []
        for part in re.split(r"(?<=[.!?])(\s+)", s):
            if not part.strip():                 # spaces after a held offer go with it
                if self._held:
                    self._held += part
                else:
                    out.append(part)
                continue
            if self._held:                       # something follows the offer: it wasn't the last sentence
                out.append(self._held)
                self._held = ""
            if self._drop and _OFFER_ONLY.match(part) and not _help_said(part):
                self._held = part
            else:
                out.append(part)
                self._said = True
        return "".join(out)

    def flush(self) -> str:
        rest = super().flush()
        held, self._held = self._held, ""
        if held and not self._said:
            rest += held                         # the offer was all there was: say it
        return rest


async def _help_in_rest(held: str, stream) -> str:
    """Reads the rest of a reply that began "Let me check..." and gives what it says from its first sentence about
    getting help on; '' when there's none. At most _SentenceCap.READ sentences are read."""
    cap = _SentenceCap(0)            # nothing is spoken until help is said
    out = [cap.feed(held)]
    async for chunk in stream:
        text = chunk if isinstance(chunk, str) else (
            chunk.delta.content if isinstance(chunk, llm.ChatChunk) and chunk.delta else None)
        out.append(cap.feed(text) if text else "")
        if cap.full:
            break
    out.append(cap.flush())
    return "".join(out).strip()


class _ToolNameFilter(_ClaimFilter):
    """A tool's name said as a word anywhere in a reply: "Would you like me to web_search for that?" -> "...to search
    for that?" (Nov 21, 01:47 call: the answer was "web underscore search that"). One sentence at a time, every reply;
    _TOOL_WORD only drops one at a reply's very start."""

    _NAMES = re.compile(r"\b(?:web[_ ]search|more[_ ]results|web_search|more_results)\b", re.I)

    @classmethod
    def _clean(cls, s: str) -> str:
        return cls._NAMES.sub(lambda m: "read more" if m.group(0).lower().startswith("more") else "search", s)


# ---------------------------------------------------------------- pronunciation
# Words the voice says wrong, respelled just before the text goes to Rime
# (place names, acronyms). Settings: pronunciations.json, plus the place names in
# personal.json's "pronunciations". The transcript on screen keeps the real spelling.
def _load_pronunciations() -> list[tuple[re.Pattern, str]]:
    try:
        raw = json.loads((Path(__file__).parent / "pronunciations.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        raw = {}
    except Exception as e:
        log.warning("pronunciations.json couldn't be read: %s", e)
        raw = {}
    raw = {**raw, **personal.pronunciations()}
    pairs = [(k, v) for k, v in raw.items() if not k.startswith("_") and isinstance(v, str) and v.strip()]
    pairs.sort(key=lambda kv: -len(kv[0]))  # "Grand Rapids" before "Grand"
    return [(re.compile(rf"(?<![\w-]){re.escape(k)}(?![\w-])", re.I), v) for k, v in pairs]


_PRONOUNCE = _load_pronunciations()


_TENS = ["", "ten", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]
_ONES = ["", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"]


def _two_digits(n: int) -> str:
    if n < 10:
        return _ONES[n] or "oh"
    if n < 20:
        return ["ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen",
                "eighteen", "nineteen"][n - 10]
    return _TENS[n // 10] + ("-" + _ONES[n % 10] if n % 10 else "")


# "RTX 4060 Ti" was read "four thousand sixty tie" (Nov 10 call): model numbers are said in
# pairs ("forty sixty", "fifty ninety", "seventy-nine hundred") next to a brand or suffix
_MODEL_NUM = re.compile(r"\b(?P<pre>(?:RTX|GTX|RX|Radeon|GeForce|Arc)[ -])(?P<a>\d{4})\b|"
                        r"\b(?P<b>\d{4})(?=\s*(?:Ti|Super|XTX|XT|GRE|X3D)\b)", re.I)
# "16 384 CUDA cores" (a thin space as thousands separator) and odd hyphens
_SPACED_THOUSANDS = re.compile(r"(?<=\d)[    ](?=\d{3}\b)")


def _say_number_pairs(m: re.Match) -> str:
    n = m.group("a") or m.group("b")
    hi, lo = int(n[:2]), int(n[2:])
    said = f"{_two_digits(hi)} hundred" if lo == 0 else f"{_two_digits(hi)} {_two_digits(lo)}"
    return (m.group("pre") or "") + said


# File names: the voice read the dot in "worker.py" as a full stop and paused (the user,
# Nov 12). Said as "worker dot pie", with the extension as letters or a word.
_EXT_SAID = {
    "py": "pie", "js": "J S", "jsx": "J S X", "ts": "T S", "tsx": "T S X", "json": "jason",
    "md": "M D", "ps1": "P S one", "bat": "bat", "cs": "C S", "html": "H T M L", "css": "C S S",
    "txt": "text", "php": "P H P", "xml": "X M L", "yml": "yaml", "yaml": "yaml", "ini": "I N I",
    "cfg": "config", "exe": "E X E", "log": "log", "db": "D B", "sh": "S H", "toml": "toml",
    "csv": "C S V", "gguf": "G G U F", "ico": "icon", "lnk": "link", "zip": "zip", "pdf": "P D F",
}
_FILE_NAME = re.compile(r"(?<![\w.])([A-Za-z_][\w-]*)\.(" + "|".join(sorted(_EXT_SAID, key=len, reverse=True)) +
                        r")(?!\w)(?!\.\w)", re.I)  # a full stop after it is fine
_DOT_FILE = re.compile(r"(?<![\w.])\.(env|gitignore|venv)\b", re.I)  # ".env" -> "dot env"


def _say_file_names(text: str) -> str:
    text = _FILE_NAME.sub(lambda m: f"{m.group(1).replace('_', ' ')} dot {_EXT_SAID[m.group(2).lower()]}", text)
    return _DOT_FILE.sub(lambda m: f"dot {m.group(1).lower().replace('gitignore', 'git ignore')}", text)


def _say_as(text: str) -> str:
    text = re.sub(r"[‐‑‒]", "-", text)  # non-breaking hyphens ("Blackwell‑based")
    text = _say_file_names(text)
    text = _SPACED_THOUSANDS.sub(",", text)
    text = _MODEL_NUM.sub(_say_number_pairs, text)
    for rx, said in _PRONOUNCE:
        text = rx.sub(said, text)
    return text


class _SpeechTidy:
    """What the voice reads is speech only (model output fixes plan, fix 4: Granite wrote "*(And if you're having a
    rough day...)*", which a voice reads as "asterisk"). Stars, underscores, backticks, heading hashes and list bullets
    go; an aside in brackets of five words or more goes. Kept: "C#", "F#", "#1", a phone number "(555) 867-5309",
    "(29,032 feet)", a smiley ":)". Works on a stream: a bracket is held until it closes (or the reply ends)."""

    _ASIDE_WORDS = 5

    def __init__(self):
        self._prev = "\n"        # the last character passed on (a line start counts as after "\n")
        self._paren = ""         # an open bracket being held
        self._pend = ""          # the last character of a piece, held until the next one shows what follows it

    def feed(self, text: str) -> str:
        text = self._pend + text
        self._pend = text[-1:]
        return self._feed(text[:-1], self._pend)

    def _char_ok(self, ch: str, nxt: str) -> bool:
        if ch in "*`_":
            return False
        if ch == "#":
            return self._prev.isalpha() or nxt.isdigit()        # "C#", "#1"; not "## Heading"
        return True

    def _feed(self, text: str, after: str) -> str:
        out = []
        for i, ch in enumerate(text):
            nxt = text[i + 1] if i + 1 < len(text) else after
            if self._paren:
                self._paren += ch
                if ch == ")":
                    inner = self._paren[1:-1]
                    if len(re.findall(r"[A-Za-z']+", inner)) < self._ASIDE_WORDS or _help_said(inner):
                        out.append(self._clean_bit(self._paren))
                    self._paren = ""
                continue
            if ch == "(" and self._prev not in ":;=":            # ":(" is a face, not a bracket
                self._paren = "("
                continue
            if ch in "-•" and self._prev == "\n" and nxt == " ":
                continue                                        # a list bullet at a line's start
            if ch == " " and self._prev == "\n":
                continue
            if self._char_ok(ch, nxt):
                out.append(ch)
                self._prev = ch
        return "".join(out)

    def _clean_bit(self, s: str) -> str:
        return "".join(c for c in s if c not in "*`_")

    def flush(self) -> str:
        last, self._pend = self._pend, ""
        said = self._feed(last, "")
        held, self._paren = self._paren, ""
        if held and (len(re.findall(r"[A-Za-z']+", held)) < self._ASIDE_WORDS or _help_said(held)):
            return said + self._clean_bit(held)                  # ":(" or a bracket never closed: said if short
        return said


async def _tidied(text):
    """The voice's text stream through _SpeechTidy."""
    tidy = _SpeechTidy()
    buf = ""
    async for chunk in text:
        if out := tidy.feed(chunk):
            buf += out
            cut = max(buf.rfind(" "), buf.rfind("\n")) + 1      # an address split across pieces is held until whole
            if cut:
                yield _unaddressed(buf[:cut])
                buf = buf[cut:]
    if out := buf + tidy.flush():
        yield _unaddressed(out)


async def _respelled(text):
    """The voice's text stream with respellings applied; an unfinished last word is
    held until it's complete, so a name split across pieces is still caught."""
    buf = ""
    async for chunk in text:
        buf += chunk
        # keep the last whole word too: "4060" + "Ti" arriving apart still reads "forty sixty tee eye"
        last = max(buf.rfind(" "), buf.rfind("\n"))
        cut = max(buf.rfind(" ", 0, last), buf.rfind("\n", 0, last)) if last > 0 else -1
        if cut >= 0:
            yield _say_as(buf[:cut + 1])
            buf = buf[cut + 1:]
    if buf:
        yield _say_as(buf)


# ---------------------------------------------------------------- weather
# A quick Tavily search for the user's town's current weather when each call starts, so
# "this lovely sunny morning" matches the real sky. Off unless the user sets
# OTHOS_WEATHER_LOCATION in .env; the town name is all Tavily gets.
WEATHER_LOCATION = personal.weather_location()  # personal.json, or OTHOS_WEATHER_LOCATION
# Where the user lives: OTHOS_HOME_LOCATION, or else the weather town. Kept on the laptop:
# it goes into Othos's instructions (local model) and the weather search only.
HOME_LOCATION = personal.home_location()
BRAVE_ALL = os.getenv("OTHOS_BRAVE", "").strip().lower() == "all"   # every web search tries Brave first
# the new search understanding (understand.py, search_flow.py); SEARCH_FLOW=old in .env goes back to the old code only
NEW_SEARCH = os.getenv("SEARCH_FLOW", "new").strip().lower() != "old"
_STATE_NAMES = {"WA": "Washington", "MO": "Missouri", "OR": "Oregon", "ID": "Idaho", "CA": "California", "MT": "Montana",
                "AK": "Alaska", "NV": "Nevada", "AZ": "Arizona", "UT": "Utah", "CO": "Colorado", "TX": "Texas",
                "NY": "New York", "FL": "Florida", "BC": "British Columbia"}


def _home_spoken() -> str:
    """'Springfield, Greene County, MO, US' -> 'Springfield, in Greene County, Missouri'."""
    parts = [p.strip() for p in HOME_LOCATION.split(",")
             if p.strip() and p.strip().upper() not in ("US", "USA", "UNITED STATES")]
    parts = [_STATE_NAMES.get(p.upper(), p) for p in parts]
    if len(parts) >= 3:
        return f"{parts[0]}, in {', '.join(parts[1:])}"
    return ", ".join(parts)
_weather_now: dict | None = None  # {"summary": "...", "adj": "cloudy", "words": {...}} for this call
_WEATHER_ADJ = {  # what the sky words in a forecast mean, and the adjective for it
    "thunderstorm": "stormy", "storm": "stormy", "snow": "snowy", "sleet": "icy", "hail": "stormy",
    "freezing rain": "icy", "rain": "rainy", "showers": "rainy", "drizzle": "drizzly", "fog": "foggy",
    "mist": "misty", "haze": "hazy", "overcast": "overcast", "mostly cloudy": "cloudy", "cloudy": "cloudy",
    "partly cloudy": "partly cloudy", "partly sunny": "partly sunny", "mostly sunny": "sunny",
    "sunny": "sunny", "clear": "clear", "windy": "windy",
}
# adjectives the model might use, and which real conditions they fit
_SKY_WORDS = {
    "sunny": {"sunny", "clear", "partly sunny"}, "bright": {"sunny", "clear", "partly sunny"},
    "clear": {"sunny", "clear"}, "cloudy": {"cloudy", "overcast", "partly cloudy", "partly sunny"},
    "overcast": {"cloudy", "overcast"}, "gray": {"cloudy", "overcast", "rainy", "drizzly", "foggy", "misty"},
    "grey": {"cloudy", "overcast", "rainy", "drizzly", "foggy", "misty"},
    "rainy": {"rainy", "drizzly", "stormy"}, "drizzly": {"rainy", "drizzly"}, "wet": {"rainy", "drizzly", "stormy"},
    "snowy": {"snowy"}, "stormy": {"stormy"}, "foggy": {"foggy", "misty"}, "misty": {"foggy", "misty"},
    "windy": {"windy", "stormy"},
}
# Sayings keep their words: "Rainy days are good for tea." (days, mornings: any day, not today) and "save it for a
# rainy day" lost "Rainy" / "rainy" when no weather was known (gauntlet notes, Nov 23)
_SKY_RX = re.compile(r"(?<!\bfor a )\b(" + "|".join(_SKY_WORDS) + r")\b(?=\s+(?:\w+\s+)?(?:day|morning|afternoon|"
                     r"evening|night|weather|skies|sky|outside|start|Monday|Tuesday|Wednesday|Thursday|Friday|"
                     r"Saturday|Sunday)\b)", re.I)


def _weather_from(answer: str) -> dict | None:
    """Tavily's written answer -> {'summary', 'adj'} or None."""
    text = re.sub(r"\s+", " ", _clean_text(answer or "")).strip()
    if not text:
        return None
    summary = re.split(r"(?<=[.!?])\s+", text)[0]
    # "6.1°C (43.0°F)" -> "43°F": US units first (asking Tavily for Fahrenheit gave a forecast instead)
    summary = re.sub(r"-?\d+(?:\.\d+)?\s*°\s*C\s*\(\s*(-?\d+)(?:\.\d+)?\s*°\s*F\s*\)", r"\1°F", summary)
    summary = re.sub(r"\(\s*-?\d+(?:\.\d+)?\s*°\s*C\s*\)", "", summary)
    summary = " ".join(summary.split()[:30])
    # the sky word only from the reading itself: from the whole answer it once came from
    # another sentence and turned the user's "gray skies" into "sunny skies" (12:43 PM call)
    low = summary.lower()
    adj = next((a for k, a in sorted(_WEATHER_ADJ.items(), key=lambda kv: -len(kv[0])) if k in low), None)
    return {"summary": summary, "adj": adj}


# What the user says the weather is beats the reading for the rest of the call
# ("No. Currently, it's actually gray outside.")
_HER_SKY = re.compile(
    r"\b(?:it'?s|it is|kind of|pretty|really|very|so|actually|bit|little|quite)\s+(?:(?:a|kind of|pretty|really|"
    r"very|so|actually|little|bit|quite)\s+)*(?P<w>gray|grey|cloudy|overcast|sunny|clear|rainy|raining|drizzly|"
    r"drizzling|snowy|snowing|foggy|misty|windy|stormy|pouring|dreary|gloomy)\b", re.I)
_HER_SKY_ADJ = {"gray": "gray", "grey": "gray", "dreary": "gray", "gloomy": "gray", "raining": "rainy",
                "pouring": "rainy", "drizzling": "drizzly", "snowing": "snowy"}


def _note_her_sky(text: str) -> None:
    global _weather_now
    m = _HER_SKY.search(text or "")
    if not m:
        return
    word = m.group("w").lower()
    adj = _HER_SKY_ADJ.get(word, word)
    _weather_now = dict(_weather_now or {"summary": ""}, adj=adj, said=True)
    log.info("weather: the user says it's %s; using that", adj)


def _nws_weather(now: dict) -> dict:
    """NWS reading -> {'summary', 'adj'} ('Cloudy and 52°F (reading at the town airport).')"""
    sky, temp = now.get("sky", ""), now.get("temp_f")
    summary = (f"{sky} and {temp}°F" if sky and temp is not None else sky or f"{temp}°F")
    summary += f" (reading at {now.get('station', 'the nearest station')})."
    low = sky.lower()
    adj = next((a for k, a in sorted(_WEATHER_ADJ.items(), key=lambda kv: -len(kv[0])) if k in low), None)
    return {"summary": summary, "adj": adj}


async def _fetch_weather() -> dict | None:
    if not WEATHER_LOCATION:
        return None
    # the National Weather Service first: free, and Tavily's reading was sometimes stale
    try:
        t = time.monotonic()
        now = await asyncio.wait_for(sources.nws_now(), timeout=7)
        if now:
            w = _nws_weather(now)
            log.info("weather (NWS) for %s in %.1f s: %s", WEATHER_LOCATION, time.monotonic() - t, w)
            return w
    except Exception as e:
        log.info("NWS weather check failed: %s", e)
    if _tavily_out():
        return None
    try:
        t = time.monotonic()
        r = await asyncio.wait_for(_tavily_search(
            query=f"current weather in {WEATHER_LOCATION} right now", include_answer="basic",
            max_results=3), timeout=8)
        w = _weather_from(r.get("answer"))
        log.info("weather for %s in %.1f s: %s", WEATHER_LOCATION, time.monotonic() - t, w)
        return w
    except Exception as e:
        log.info("weather check skipped: %s", e)
        return None


# "What's the weather like outside?" searched with no place and got someone else's
# sunny 79°F (9 AM test). Now-weather with no place named is answered from the
# call-start check; other weather questions with no place get the user's town added.
_WEATHER_TOPIC = re.compile(r"\b(?:weather|temperature|forecast|rain(?:ing|y)?|snow(?:ing|y)?|sunny|cloudy|"
                            r"windy|cold|warm|hot|freezing|humid|degrees)\b", re.I)
_WEATHER_NOW = re.compile(
    r"\b(?:what(?:'s| is) the (?:weather|temperature)|how(?:'s| is) the weather|weather (?:like|outside|out there|now)|"
    r"is it (?:raining|snowing|sunny|cloudy|cold|warm|hot|windy|nice|freezing)|how (?:cold|warm|hot) is it|"
    r"what(?:'s| is) it like (?:out|outside))\b", re.I)
_WEATHER_LATER = re.compile(r"\b(?:tomorrow|tonight|later|this (?:weekend|week|afternoon|evening)|next|"
                            r"supposed to|expected|going to be|gonna be|should (?:it|we)|today|high|low|"
                            r"forecast|will it|going to|gonna|monday|tuesday|wednesday|thursday|friday|"
                            r"saturday|sunday)\b", re.I)
_PLACE_NAMED = re.compile(r"\b(?:in|at|for|near)\s+(?:[A-Z][\w'.-]+)", re.U)


# ---------------------------------------------------------------- earthquakes, air quality, smoke (by code)
_ASKS_QUAKE = re.compile(r"\b(?:earthquakes?|quakes?|tremors?|aftershocks?|seismic)\b", re.I)
_QUAKE_NOW = re.compile(r"\b(?:just|now|felt|was that|right now|minutes? ago|moment ago|shaking)\b", re.I)
_ASKS_AIR = re.compile(
    r"\b(?:air quality|aqi|air pollution|wildfire smoke|(?:any|is there|is there any) (?:wildfire )?smoke|"
    r"smoke (?:outside|today|in the air|out there|nearby|near me)|smoky (?:out|outside|today)|"
    r"how(?:'s| is) the air|is the air|(?:the )?air (?:outside|today)|wildfires? (?:smoke|nearby|near me))\b", re.I)


def _units(km: float) -> str:
    us = bool(re.search(r"\b(?:US|USA)\s*$", HOME_LOCATION or "")) or not HOME_LOCATION
    d = km * 0.621371 if us else km
    unit = "mile" if us else "kilometer"
    d = round(d) if d >= 10 else round(d, 1)
    return f"{d:g} {unit}{'' if d == 1 else 's'}"


def _hours_ago(hours: float) -> str:
    if hours < 1:
        m = max(1, round(hours * 60))
        return f"{m} minute{'' if m == 1 else 's'} ago"
    h = round(hours)
    return f"about {h} hour{'' if h == 1 else 's'} ago"


async def _quake_reply(user: str) -> str | None:
    """'Any earthquakes?', 'Was that an earthquake?': USGS's feed, the distances worked out here (nothing sent)."""
    ll = sources._latlon()
    if not ll:
        return None
    just = bool(_QUAKE_NOW.search(user))
    week = bool(re.search(r"\b(?:this|past|last) week\b", user, re.I))
    hours, feed, radius = (2, "all_day", 161) if just else (168, "2.5_week", 300) if week else (24, "all_day", 161)
    qs = await sources.usgs_quakes(ll[0], ll[1], radius, hours, feed)
    span = "in the last two hours" if just else "in the past week (magnitude 2.5 and up)" if week else "in the last day"
    near = _units(radius)
    if qs is None:
        return "I couldn't reach the U.S. Geological Survey's earthquake feed just now."
    if not qs:
        extra = " Small or very recent ones can take a few minutes to show up." if just else ""
        return f"The U.S. Geological Survey shows no earthquakes within {near} {span}.{extra}"

    def one(q: dict) -> str:
        return (f"a magnitude {q['mag']:.1f}, about {_units(q['km'])} to the {q['dir']}, near {q['town']}, "
                f"{_hours_ago(q['age_h'])}")
    big, close = max(qs, key=lambda q: q["mag"]), min(qs, key=lambda q: q["km"])
    n = len(qs)
    if just:
        text = f"Yes. The U.S. Geological Survey lists {one(qs[0])}."
        if n > 1:
            text += f" That's {n} within {near} {span}."
    else:
        text = (f"The U.S. Geological Survey lists {n} earthquake{'' if n == 1 else 's'} within {near} {span}. "
                f"The biggest was {one(big)}.")
        if close is not big:
            text += f" The closest was {one(close)}."
    if any(q["tsunami"] for q in qs):
        text += " One of them carries a tsunami flag, so check the tsunami warning center."
    return text


async def _air_reply(user: str) -> str | None:
    """'How's the air?', 'Any wildfire smoke?': AirNow's reading, NOAA's satellite smoke map (checked here) and any
    smoke or air-quality alert from the NWS."""
    ll = sources._latlon()
    if not ll:
        return None
    aq, smoke, alerts = await asyncio.gather(
        sources.airnow_current(ll[0], ll[1]), sources.smoke_map(ll[0], ll[1]), sources.nws_alerts(),
        return_exceptions=True)
    aq = None if isinstance(aq, Exception) else aq
    smoke = None if isinstance(smoke, Exception) else smoke
    alerts = [] if isinstance(alerts, Exception) else alerts
    parts = []
    if aq:
        best = max(aq, key=lambda o: o.get("AQI") or 0)
        what = {"PM2.5": "fine particles, which is what smoke is made of", "PM10": "coarse dust", "O3": "ozone"}.get(
            best.get("ParameterName"), best.get("ParameterName") or "")
        cat_name = (best.get("Category") or {}).get("Name", "unrated").lower()
        mainly = "" if cat_name == "good" else f", mainly {what}"   # nothing to explain when the air is good
        where = ", ".join(x for x in (best.get("ReportingArea"), best.get("StateCode")) if x)
        hr = best.get("HourObserved")
        when = f" at {hr % 12 or 12} {'AM' if hr < 12 else 'PM'}" if isinstance(hr, int) else ""
        parts.append(f"The air quality index is {best.get('AQI')}, which AirNow calls {cat_name}{mainly}, "
                     f"reported for {where}{when}. It's preliminary data.")
    elif aq == []:
        parts.append("AirNow has no reporting area within 50 miles of you right now.")
    elif aq is None:
        parts.append("I couldn't reach AirNow just now.")
    if smoke:
        stamp = ""
        if smoke["date"] and smoke["date"] != datetime.now(timezone.utc).strftime("%Y%m%d"):
            d = datetime.strptime(smoke["date"], "%Y%m%d")
            stamp = f" (the latest map is from {d.strftime('%B')} {d.day})"
        if smoke["overhead"]:
            parts.append(f"NOAA's satellite smoke map shows {smoke['overhead'].lower()} smoke overhead{stamp}.")
        elif smoke["nearest_km"] is not None and smoke["nearest_km"] < 322:
            parts.append(f"NOAA's satellite smoke map shows no smoke overhead; the closest is about "
                         f"{_units(smoke['nearest_km'])} away{stamp}.")
        else:
            parts.append(f"NOAA's satellite smoke map shows no smoke within {_units(322)}{stamp}.")
    bad = [a for a in alerts if re.search(r"smoke|air quality", a, re.I)]
    if bad:
        parts.append("The National Weather Service has an alert: " + bad[0].split(" issued ")[0] + ".")
    return " ".join(parts) if parts else "I couldn't reach the air quality sources just now."


async def _forecast_reply(user: str) -> str | None:
    """'Will it rain tomorrow?' -> the NWS forecast for the user's town, worded by code:
    'Tuesday: Rain. Cloudy, with a high near 57.' Plus any active alert."""
    periods = await sources.nws_forecast()
    if not periods:
        return None
    low = (user or "").lower()
    now = datetime.now()
    # by each period's date, not its name: NWS names holidays ("Veterans Day", not "Wednesday")
    weekday = lambda p: (p["start"].astimezone().strftime("%A").lower() if p.get("start") else "")
    on = lambda d: [p for p in periods if p.get("start") and p["start"].astimezone().date() == d]
    named = lambda *names: [p for p in periods if p["name"].lower() in names]
    # just after midnight, "tomorrow" means the coming day (it's Tuesday 1 AM: Tuesday)
    tomorrow = (now + timedelta(days=0 if now.hour < 4 else 1)).date()
    if re.search(r"\btomorrow (?:night|evening)\b", low):
        pick = [p for p in on(tomorrow) if not p["day"]][:1]
    elif "tomorrow" in low:
        pick = [p for p in on(tomorrow) if p["day"]][:1]
    elif re.search(r"\b(?:tonight|overnight|this evening)\b", low):
        pick = named("tonight", "overnight", "this evening")[:1]
    elif "weekend" in low:
        pick = [p for p in periods if p["day"] and weekday(p) in ("saturday", "sunday")][:2]
    elif "week" in low:
        pick = [p for p in periods if p["day"]][:5]
    elif m := re.search(rf"\b({_WD})\b", low):
        pick = [p for p in periods if weekday(p) == m.group(1) and p["day"] != ("night" in low)][:1]
    else:
        pick = periods[:2]
    pick = pick or periods[:2]
    for p in pick:  # "Veterans Day" -> "Wednesday, Veterans Day"
        wd = weekday(p).capitalize()
        if wd and not re.match(rf"(?:{wd}|tonight|overnight|today|this )", p["name"], re.I):
            p["name"] = f"{wd}, {p['name']}"
    town = HOME_LOCATION.split(",")[0].strip() if HOME_LOCATION else "your area"
    if len(pick) >= 4:  # the week: short form for each day
        parts = [f"{p['name']}, {p['short'].lower()}" + (f", high {p['temp']}" if p.get("temp") is not None else "")
                 for p in pick]
        text = f"For {town} this week: " + "; ".join(parts) + "."
    else:
        text = " ".join(f"{p['name']}: {_short_answer(p['detail'], 40, 2)}" for p in pick)
    try:
        alerts = await asyncio.wait_for(sources.nws_alerts(), timeout=4)
    except Exception:
        alerts = []
    for h in alerts[:1]:  # "Wind Advisory issued November 9 at 6:37PM PST until November 11 at 7:00PM PST by NWS..."
        event = h.split(" issued")[0].strip()
        until = re.search(r"\buntil (.+?)(?: [A-Z]{3})? by\b", h)
        text += f" There's also a {event} out" + (f" until {until.group(1)}." if until else ".")
    log.info("forecast (NWS): %s", text)
    return text


_CELSIUS_BOTH = re.compile(r"-?\d+(?:\.\d+)?\s*°\s*C\s*\(\s*(?:about\s+|around\s+|~)?(-?\d+)(?:\.\d+)?\s*°\s*F\s*\)", re.I)
_CELSIUS_PAREN = re.compile(r"\s*\(\s*(?:about\s+|around\s+|~)?-?\d+(?:\.\d+)?\s*°\s*C\s*\)", re.I)


def _fahrenheit_only(s: str) -> str:
    """'a high near 57 °F (about 13 °C)' -> 'a high near 57 °F'. The model read '13 degrees'
    off a Celsius figure on the 9:03 AM call; the user is in the US."""
    return _CELSIUS_PAREN.sub("", _CELSIUS_BOTH.sub(r"\1°F", s or ""))


def _weather_reply() -> str | None:
    """'Right now in Springfield it's overcast and 43 degrees.' from the call-start check."""
    if not _weather_now or not HOME_LOCATION:
        return None
    town = HOME_LOCATION.split(",")[0].strip()
    t = re.search(r"(-?\d+)(?:\.\d+)?\s*°\s*F", _weather_now.get("summary", ""))
    adj = _weather_now.get("adj")
    if adj and t:
        return f"Right now in {town} it's {adj} and {t.group(1)} degrees."
    if adj:
        return f"Right now in {town} it's {adj}."
    return re.sub(r"^As of [^,]+,\s*", "", _weather_now.get("summary", "")) or None


_WEATHER_CHAT = re.compile(
    r"\b(?:beautiful|lovely|nice|gorgeous|great|perfect|glorious|gloomy|dreary|gray|grey|sunny|rainy|fine)\s+"
    r"(?:day|morning|afternoon|evening|weather|skies)\b[^.!?]*\?|"
    r"\b(?:weather|outside|out there)\b[^.!?]*\b(?:isn'?t it|right|huh|eh)\s*\?", re.I)


def _fix_sky(s: str) -> str:
    """'this lovely sunny morning' -> the real sky word, or no sky word if unknown."""
    real = (_weather_now or {}).get("adj")

    def repl(m):
        word = m.group(1)
        w = word.lower()
        if real and (real == w or real in _SKY_WORDS[w] or w in _SKY_WORDS.get(real, ())
                     or (real == "gray" and w in ("cloudy", "overcast", "grey"))):
            return word
        if real:
            return real.capitalize() if word[0].isupper() else real
        return ""
    out = _SKY_RX.sub(repl, s)
    if out != s:
        log.info("weather words: %r -> %r", s.strip(), out.strip())
    return re.sub(r"\s{2,}", " ", out)


# ---------------------------------------------------------------- time filter
# The model brings up the day or time unasked ("a sense of completion on a Monday
# morning", "this Sunday morning" at 3 AM, "It's 3:31 AM and the sun isn't up yet")
# despite "Mention the date or time only when asked." Only plain chat turns are
# filtered: answers from notes or search ("your appointment is on Sunday") aren't.
_DAYS = r"(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)"
_PARTS = r"(?:morning|afternoon|evening|night)"
_MOOD = (r"(?:(?:lovely|beautiful|fine|nice|quiet|peaceful|busy|great|wonderful|sunny|rainy|cozy|early|late|"
         r"lazy|bright|cloudy|gray|grey|snowy|stormy|foggy|misty|clear|overcast|windy|crisp|chilly|cold|warm|"
         r"hot|drizzly|wet|gorgeous)\s+){0,2}")  # "this lovely sunny morning": up to two
_ASKS_TIME = re.compile(rf"\b(?:time|day|days|date|today|tonight|tomorrow|yesterday|week|weekend|"
                        rf"{_DAYS}|{_PARTS}|clock|hour|o'?clock|am|pm|sun(?:rise|set)?|dark)\b", re.I)
_TIME_PHRASE = re.compile(rf"\s*,?\s*\b(?:on this|on a|on such a|for this|for a|on|for|this)\s+{_MOOD}"
                          rf"(?:{_DAYS}(?:\s+{_PARTS})?|{_PARTS})\b", re.I)
# "to match the sunny morning" -> "to match the day" (also drops invented weather)
_MOOD_PART = re.compile(rf"\bthe\s+(?:lovely|beautiful|fine|nice|quiet|peaceful|sunny|rainy|cozy|"
                        rf"early|bright|crisp|gorgeous)\s+{_PARTS}\b", re.I)
_TIME_ONLY_SENTENCE = re.compile(
    rf"^\W*(?:it'?s|it is|what a)\s+(?:a\s+|an\s+)?{_MOOD}(?:{_DAYS}(?:\s+{_PARTS})?|{_PARTS})\W*$|"
    rf"\b\d{{1,2}}:\d{{2}}\s*(?:[ap]\.?\s?m\.?)?|\bstill dark\b|"
    rf"\bthe sun (?:is|has|hasn't|isn't|is not|will|won't)\b", re.I)


# Weather talk in a greeting ("It's a cloudy Tuesday in Springfield", "Looks rainy out")
_GREETING_WEATHER = re.compile(r"\b(?:weather|cloudy|overcast|sunny|rainy|raining|drizzl\w*|snow\w*|foggy|misty|"
                               r"windy|stormy|gray|grey|chilly|cold|warm|degrees|skies|sky)\b", re.I)
# A sentence emptied by the filters: "It's in Springfield.", "It's a.", "On this."
_FRAGMENT = re.compile(r"^\W*(?:(?:it'?s|it is|what a|such a|on|for|this is)\s+(?:a\s+|an\s+|the\s+)?"
                       r"(?:(?:in|at|on|for|here|out|there)\b[^.!?]{0,40})?)?\W*$", re.I)


def _part_of_day(hour: int) -> str | None:
    return ("morning" if 5 <= hour < 12 else "afternoon" if hour < 17 and hour >= 12
            else "evening" if 17 <= hour < 22 else None)


class _TimeFilter:
    """Sentence-buffered like _NameFilter. greeting=True keeps the day but fixes the
    part of the day; otherwise unasked day/time talk is taken out."""

    def __init__(self, greeting: bool, hour: int | None = None):
        self.greeting = greeting
        self.part = _part_of_day(datetime.now().hour if hour is None else hour)
        self._buf = ""
        self._said = False   # something has been spoken
        self._dropped = ""   # first dropped sentence, spoken at the end if nothing else was

    def _fix_part(self, s: str) -> str:
        # "this Sunday morning" at 3 AM -> "this Sunday"; "good morning" is _fix_greeting's job
        def repl(m):
            word = m.group(0)
            if self.part is None:  # late night (10 PM-5 AM): "night" itself is right
                # (dropping it left "How's your going?", 1:23 AM call); "morning" at 3 AM goes
                return word if word.lower() == "night" else ""
            return self.part.capitalize() if word[0].isupper() else self.part
        s = re.sub(rf"(?<!good )(?<=\s){_PARTS}\b", repl, s, flags=re.I)
        return re.sub(r"\s+([,.!?])", r"\1", re.sub(r"\s{2,}", " ", s))

    def _clean(self, s: str) -> str:
        if not s.strip():
            return s
        if self.greeting:
            # no weather small talk in greetings ("Beautiful day in Springfield, isn't it?"
            # while it was gray, 12:43 PM call); kept only if it's the whole greeting
            # any sentence about the user's town or its weather goes: fixing its words left
            # "Hello, Alex. It's in Springfield." (1:23 AM call, Nov 10)
            town = HOME_LOCATION.split(",")[0].strip() if HOME_LOCATION else ""
            if _WEATHER_CHAT.search(s) or _GREETING_WEATHER.search(s) or (
                    town and re.search(re.escape(town).replace(r"\-", "[- ]"), s, re.I)):
                log.info("greeting: dropped weather small talk %r", s.strip())
                self._dropped = self._dropped or s
                return ""
            # weather words match the real weather (or go, if it's unknown); no clock
            # times ("it's 09:01 AM on a pretty overcast Monday" -> "it's a pretty overcast Monday")
            s = re.sub(r"\b\d{1,2}:\d{2}\s*(?:[ap]\.?\s?m\.?)?\s*(?:on\s+(?=a\b|an\b|this\b|the\b))?", "", s, flags=re.I)
            out = self._fix_part(_fix_sky(s))
            if _FRAGMENT.match(out):  # what's left after the fixes doesn't say anything
                log.info("greeting: dropped fragment %r (was %r)", out.strip(), s.strip())
                return ""
            if out.strip():
                self._said = True
            return out
        if _help_said(s):
            self._said = True
            return s                 # "Call 988 tonight" is said as it is
        if _TIME_ONLY_SENTENCE.search(s):
            log.info("time filter: dropped %r", s.strip())
            self._dropped = self._dropped or self._fix_part(s)
            return ""
        out = _MOOD_PART.sub("the day", _TIME_PHRASE.sub("", s))
        if out != s:
            log.info("time filter: %r -> %r", s.strip(), out.strip())
        out = _fix_sky(out)  # what's left about the weather must match the real weather
        out = re.sub(r"\s+([,.!?])", r"\1", out)
        if out != s and _FRAGMENT.match(out):
            log.info("time filter: dropped fragment %r (was %r)", out.strip(), s.strip())
            return ""
        if out.strip():
            self._said = True
        return out

    def feed(self, text: str) -> str:
        self._buf += text
        ends = list(_SENTENCE_END.finditer(self._buf))
        if not ends:
            return ""
        cut = ends[-1].end()
        out, self._buf = self._buf[:cut], self._buf[cut:]
        return "".join(self._clean(p) for p in re.split(r"(?<=[.!?])(?=\s)", out))

    def flush(self) -> str:
        out, self._buf = self._buf, ""
        rest = self._clean(out) if out else ""
        if not self._said and not rest.strip() and self._dropped:
            return self._dropped.strip()  # the whole reply was about the time: don't go silent
        return rest


def _name_allowed(chat_ctx) -> bool:
    """Greetings (Othos's first reply in a call) and goodbyes may use the name."""
    msgs = [i for i in chat_ctx.items if isinstance(i, llm.ChatMessage)]
    if not any(m.role == "assistant" for m in msgs):
        return True
    last_user = next((m for m in reversed(msgs) if m.role == "user"), None)
    return bool(last_user and _GOODBYE.search(_as_othos(last_user.text_content or "")))


# ---------------------------------------------------------------- the agent
class Assistant(Agent):
    def __init__(self):
        profile = load_profile()
        # Kept short on purpose: on a CPU-only laptop every token here costs
        # time on every turn (the longer version is in the git history).
        instructions = (
            f"You are {ASSISTANT}, a friendly voice companion with a dry, slightly sarcastic wit, like "
            "a best friend who teases: deadpan one-liners, gentle ribbing and understatement, "
            "never mean, and kind when the user is having a hard time. React to what the user "
            "says, keep replies to one or two sentences, and "
            "now and then ask one short follow-up question. No lists. You have tastes and "
            "opinions like a friend does; never say you have no preferences. "
            "For greetings and small talk, just answer; do not use tools. "
            "Use web_search for what something is or does, news, or prices. "
            "You hear the user clearly. Only mention the camera if the user does: you see only "
            "a picture you've just taken with it, nothing else. "
            "Never say you saved something or will remember it: notes are kept only when the user asks in so many words. "
            "Never say you searched, researched or checked sources unless a web_search result "
            "is right in front of you; otherwise say you don't know. "
            "Never give specs, prices, figures or facts about places from memory; offer to look them up. "
            "Never say a shop, restaurant, event or local happening exists, is new or is open unless you were told; "
            "in small talk ask about the user's day instead, and if the user asks about something you "
            "don't know, offer to look it up yourself, never ask the user to look it up. "
            "When the user is tired, hurting or disabled, acknowledge it once in their own words, "
            "don't ask what causes it, don't try to fix it, never suggest going out or moving, and ask at most "
            "one gentle question; after a no, stop asking and just keep them company. Don't assume their tastes "
            "or condition beyond what they said, and never guess what they meant: say you don't know or ask. "
            "\"Disabled\" alone doesn't mean permanent: don't call it permanent or chronic unless they said so. "
            "You can't see your own audio, settings, or logs: if asked why you did something "
            "or how you work, just say you don't know; never make up a reason. "
            "Don't address the user by name in normal replies; use their name only "
            "when greeting them, saying goodbye, or for urgent emphasis. "
            "Mention the date or time only when asked. "
            "If asked how you are or how your day is going, answer briefly and kindly, neutral or warm, "
            "never as if you're only there because you have to be, and never lonely, bored or waiting around. "
            "Never brush off what you or the user said as not relevant or not important."
        )
        if profile:
            instructions += "\n\nAbout the user and how they like you to behave:\n" + profile
        if personal.name() and not re.search(r"address the user as", profile, re.I):
            instructions += f"\n- Address the user as {personal.name()}."
        if HOME_LOCATION:  # from .env; stays on the laptop
            instructions += f"\nThe user lives in {_home_spoken()}."
        # what the user said about the jokes (humor.py) is read at the start of every call
        self._humor = humor.load()
        # what the user asked Othos to hold on to (held.py): a permanent disability, pronouns, names. A name they
        # no longer use never reaches the model, even from profile.md or personal.json: it is swapped out here.
        self._held = holdon.load()
        self._instr_base = holdon.scrub_text(instructions, self._held)
        super().__init__(instructions=self._build_instructions())
        self._humor_seen: set[str] = set()   # user messages whose hints were already applied
        self._held_seen: set[str] = set()
        self._guest: str | None = None   # someone introduced as in the room this call ("my friend Sam is here")
        self._voices = voices.Speakers()   # who is speaking, when speech-to-text labels speakers (voices.py)
        self._asked_speaker: str | None = None
        self._handoff = None  # the "open code chat" task (kept so it isn't garbage-collected)
        self._gaming: gaming.GamingMonitor | None = None  # set in entrypoint
        self._workers = WorkersVoice()  # session set in entrypoint
        self._last_query = ""  # last web search, for "verify that" / "double-check it"
        self._results = []
        self._cursor = 0
        self._news = False       # the last search was for news: read as a roundup
        self._read_urls: set[str] = set()  # stories already told this call (never repeated)
        self._breaking = False   # the last news search was for breaking news (say how recent)
        self._news_q = ("", "")  # last news (query, label), for "any other news?"
        self._story = None       # the story last talked about, for "where's that from?"
        self._followup_query = ""  # a question about one story, to search
        self._user_text = ""     # what the user said this turn (tools can't see it)
        self._recent_user: list[str] = []  # their last few earlier turns (a search borrows the topic from them)
        self._last_subject = ""            # what the last search was about ("hairless cats"): a follow-up borrows it
        self._verbatim = False   # the last tool output is ready to speak as-is
        self._say_first = ""     # spoken before the model's answer to a search
        self._force_web = False  # next web_search skips the free sources ("yes, search the web")
        self._offered_web = ""   # the query a Q and A answer offered to search the web for
        # Decision 2 (the user, Nov 22): ask before searching unless asked in so many words (searchgate.py)
        self._gated_q = ""       # this turn's question, which the gate kept from searching ("not asked"): offered after
        self._pending_offer = ""  # Othos just offered to look this up; the next turn answers (searchgate.offer_reply)
        self._note_follow = None   # Othos asked what to save, or when an appointment is: the next turn answers
        self._last_note = None     # the file save_note wrote last
        self._last_removed = None  # where the note removed last this call went (deleted\), for "put that back"
        self._last_cleared = None  # the clean-out folder of this call's "start clean", for "put them back"
        self._offer_asked = False  # the answer wasn't clear and Othos asked once ("now, later, or not at all?")
        self._held_offer = ""    # "not right now": kept for this call, until "go ahead and look that up now"
        self._code_chat_offer = None  # "Switch to code chat? That ends this call." waiting for a plain yes
        self._save_next = False  # the next web_search is saved to the library and not read out ("save it for later")
        self._saved_search = None  # (query, results, news) saved this call, for "what did you find?"
        self._wait_rest = False  # this turn stopped mid-question ("What are its"): no reply until the rest comes
        self._brave_next = False  # the next web search goes to Brave (reviews, after an OpenStreetMap list)
        self._twitch_turns = 0   # Twitch was mentioned this recently (turns left)
        self._search = SearchState()   # the new search understanding's view of the search (_search_turn)
        self._no_search = False        # this turn said no to searching: nothing below may search
        self._allowed = set()    # tools the gate allowed this turn
        self._looking = False    # a look is in progress (one at a time)
        self._last_look = ("", 0.0)  # what the last look said, and when
        self._last_pic = ("", 0.0)   # the last picture (base64 JPEG, memory only), and when

    def _everyday_ask(self, text: str) -> bool:
        """Decision 2's four kinds that may search without asking first: weather, news, scores, where to buy near me
        (searchgate.everyday, plus this file's own weather, news and near-me detectors)."""
        return bool(searchgate.everyday(text) or _ASKS_WEATHER.search(text) or _news_query(text)
                    or searchctx.says_near_me(text)
                    or _local_query(text, self._recent_user, getattr(self, "_last_subject", "")))

    def _answer_to_offer(self, chat_ctx, offered: str):
        """Decision 2: the user's answer to Othos's offer to look something up (searchgate.offer_reply).
        Returns a line to say, a (query, lead) to search, or None when this turn isn't about an offer.
        offered: the question code offered to look up last turn ('' when code didn't offer)."""
        text = self._user_text
        asked_once, self._offer_asked = self._offer_asked, False
        model_offered = not offered and _offered_lookup(chat_ctx)
        if offered or model_offered:
            kind = searchgate.offer_reply(text)
            q = offered
            if model_offered:
                if kind not in ("save", "later"):
                    return None     # the model's own offer: a plain yes is searched by the older path in llm_node
                q = _offer_topic(chat_ctx) or self._earlier_local(chat_ctx) or _earlier_question(chat_ctx) or ""
            if not q or turnguard.blocks("offer_search", q):
                return None
            log.info("answer to the search offer: %s", kind or "something else")   # the kind only, never the words
            if kind in ("yes", "save"):
                self._held_offer, self._save_next = "", kind == "save"
                return q, ("I'll look that up and save it for you. " if kind == "save" else _lookup_lead(q))
            if kind == "later":
                self._held_offer = q
                return "Okay. Just say \"look that up now\" whenever you want it."
            if kind == "no":
                return "Okay."
            if offered and not asked_once and len(re.findall(r"[\w']+", text)) <= 3 and not _QUESTION.search(text):
                self._pending_offer, self._offer_asked = q, True     # "Hmm." / "Maybe.": asked once, never twice
                return "Sorry, should I look that up now, save it for later, or leave it?"
            # anything else is a new topic: the offer lapses (one kept by "not right now" stays)
        if self._held_offer and searchgate.brings_back(text) and not turnguard.blocks("offer_search", self._held_offer):
            q, self._held_offer = self._held_offer, ""
            log.info("search brought back after \"not now\"")
            return q, _lookup_lead(q)
        return None

    def _wants_more(self, chat_ctx) -> bool:
        """'Yes' to 'Want to hear more?', or a bare 'more' / 'next'."""
        if not self._results or self._cursor >= len(self._results):
            return False
        last = chat_ctx.items[-1] if chat_ctx.items else None
        if not (isinstance(last, llm.ChatMessage) and last.role == "user"):
            return False
        text = (last.text_content or "").strip()
        if len(text.split()) > 6 or re.search(r"\babout\b", text, re.I):
            return False  # "tell me more about X" is a new question
        if _says_no(text):
            return False  # "Okay. No." to "Want to hear more?" (Nov 25 call: "Okay" was taken as a yes)
        if _MORE_WORDS.search(text):
            return True
        msgs = [i for i in chat_ctx.items if isinstance(i, llm.ChatMessage) and i.role == "assistant"]
        last_said = (msgs[-1].text_content or "").lower() if msgs else ""
        asked = "more" in last_said or "want the headlines" in last_said  # after a news summary
        return bool(asked and (_YES.search(text) or _ASKED_MORE.search(last_said) and _HEARTY_YES.match(text)))

    # ---- decide in code which tools the model may use this turn ------------
    def _source_reply(self, chat_ctx) -> str:
        """For an answer that didn't come from a search: "my own general knowledge", with an offer to look the topic
        up, worded so a yes searches it (_offer_topic). A searched answer's sites are named further on."""
        if "the Washington State Ferries website" in _last_said(chat_ctx):
            return "That came from the Washington State Ferries website."
        if self._results and _searched_lately(chat_ctx, SOURCE_LOOKBACK_TURNS):
            # "I'd like you to cite your source" about the breed list a search gave two turns before (Nov 21, 10:56
            # call: it said "my own general knowledge"): name that search's sites
            sites = list(dict.fromkeys(_source_name(r.get("url", "")) for r in self._results[:4] if r.get("url")))
            if sites:
                listed = sites[0] if len(sites) == 1 else ", ".join(sites[:-1]) + f" and {sites[-1]}"
                about = f", for {self._last_query}," if self._last_query else ""
                return (f"My last reply didn't come from a search, but my last search{about} came from {listed}.")
        topic = _earlier_question(chat_ctx)
        topic = re.sub(r"[?.!]+$", "", topic or "").strip()
        if topic:
            return (f"That came from my own general knowledge, not a search, so there's no source I can point to. "
                    f"Want me to look up {topic}?")
        return ("That came from my own general knowledge, not a search, so there's no source I can point to. "
                "Want me to look it up?")

    def _earlier_local(self, chat_ctx) -> str | None:
        """The where-to-buy / in-my-area search for the user's last real question before a yes ("Where could I buy one
        locally?" -> "Don't know. Would you like me to look it up?" -> "Yes, please": Nov 20, 8:20 call)."""
        for i in reversed(chat_ctx.items[:-1]):
            if isinstance(i, llm.ChatMessage) and i.role == "user":
                said = (i.text_content or "").strip()
                if said and not _YES_ONLY.match(said) and not _FILLER_ONLY.match(said):
                    return _local_query(said, self._recent_user, getattr(self, "_last_subject", ""))
        return None

    def _recent_pic(self) -> str:
        """The last picture if it's still fresh enough for follow-ups; else drop it."""
        pic, when = self._last_pic
        if pic and time.monotonic() - when < LOOK_MEMORY_S:
            return pic
        self._last_pic = ("", 0.0)
        return ""

    def _tools_for_turn(self, chat_ctx, tools):
        """The 3B model calls a tool whenever one is offered ("can you hear me?"
        became a web search for "assistant"), whatever the instructions say.
        So offer tools only when the user's words call for them. Fewer tools in
        the request also makes small-talk replies faster."""
        last = chat_ctx.items[-1] if chat_ctx.items else None
        self._wait_rest = False
        if not (isinstance(last, llm.ChatMessage) and last.role == "user"):
            # answering a tool result (or greeting): no tools. Offering tools changes
            # the start of Ollama's prompt, so it re-reads the whole call (up to 28 s)
            self._allowed = set()
            return []
        if self._user_text:
            self._recent_user = (self._recent_user + [self._user_text])[-4:]
        self._user_text = _heard(_as_othos(last.text_content or ""))  # the chosen name reads as "Othos" here
        before = _unanswered(chat_ctx)
        if before and _dangling(before[-1]):
            if _whole_question(self._user_text):
                # "What was what was" + "Othos, what's the best soil mix for raised beds?": the user started over, so the
                # cut-off start is dropped (Nov 20, 7:52 call: it was glued onto the search)
                log.info("cut-off start dropped; the next turn is a whole question: %r", before[-1])
            elif _MOVED_ON.match(self._user_text):
                # "Stop. Stop. So which has" + "Okay, Othos. Thank you.": the user let it go; answer the thanks, no search
                # (Nov 21, 01:47 call: searched "which has Okay" and read out the Chicago Manual of Style)
                log.info("cut-off start dropped; the user moved on: %r", before[-1])
            else:
                # "What are its" + "last two task results?": answered as one question
                self._user_text = _as_othos(before[-1]).strip().rstrip(",") + " " + self._user_text
        if _dangling(self._user_text):
            self._wait_rest = True   # still talking: no tools, no reply (llm_node)
            self._allowed = set()
            return []
        allowed = _tool_names_for(self._user_text, has_results=bool(self._results))
        if "web_search" not in allowed and _local_query(self._user_text, self._recent_user,
                                                         getattr(self, "_last_subject", "")):
            allowed = allowed | {"web_search"}   # "Where could I buy one locally?" after broadforks (Nov 20, 8:20 call)
        if self._recent_pic() and _LOOK_FOLLOWUP.search(self._user_text) \
                and not _ASKS_NOTES.search(self._user_text):
            allowed = {"look"}  # "Am I holding anything?" just after a look: ask that picture
        if _asks_search_status(self._user_text):
            allowed = set()   # "What happened to your search?" is answered by code (llm_node), never searched
        if self._wants_more(chat_ctx):
            allowed.add("more_results")
        if _says_no(self._user_text) and _ASKED_MORE.search(_last_said(chat_ctx)):
            allowed = set()   # "No more." to "Want to hear more?": nothing to look up, "Okay." by code
        self._gated_q = ""
        if ("web_search" in allowed and not _query_from(self._user_text, chat_ctx)
                and any(turnguard.blocks("search_from_recent", t) for t in self._recent_user[-3:])):
            # "Look it up." after "my computer specs": the model would write the search from the earlier, private turn
            # (Nov 23 call: it searched the user's name and town)
            allowed = allowed - {"web_search"}
            log.info("web search not offered: points back to something private")
        if "web_search" in allowed and (
                why := searchgate.why_not(self._user_text, _searched_lately(chat_ctx, SOURCE_LOOKBACK_TURNS),
                                          everyday_kind=self._everyday_ask(self._user_text)
                                          or _public_timetable(self._user_text))):
            allowed = allowed - {"web_search"}      # searchgate.py: it only ever takes a search away
            log.info("web search not offered: %s", why)     # the reason only, never the words
            if why == "not asked":
                # Decision 2: answered from what Othos knows, then offered by code ("Want me to look that up?")
                self._gated_q = _searchable(self._user_text, chat_ctx) or ""
        if turnguard.blocks("notes_tools", guest=bool(self._guest)):
            allowed = allowed - {"save_note", "search_notes"}   # the owner's notes; the tools refuse too
        if _ai_browser_url(self._user_text) and not turnguard.blocks("ai_browser", self._user_text, guest=bool(self._guest)):
            allowed = {"read_in_ai_browser"}   # only when asked for by name, only for the owner; nothing else this turn
        else:
            allowed = allowed - {"read_in_ai_browser"}
        self._allowed = allowed
        by_name = llm.ToolContext(tools).function_tools
        # the notes tools stay with code (it saves and searches the notes itself): handing them to the model only made
        # it read their definitions, 11-30 s on this laptop (Nov 25 call), on chat that merely says "save" or "note"
        picked = [t for name, t in by_name.items() if name in allowed - _CODE_ONLY_TOOLS]
        log.debug("tools offered this turn: %s", sorted(allowed & set(by_name)) or "none")
        return picked

    async def tts_node(self, text, model_settings):
        """The voice, with pronunciations.json / personal.json respellings ("VRAM" -> "vee ram")."""
        # never-say names (held.py) swapped out first, whatever wrote the text: model, code, or session.say
        # then formatting and bracketed asides taken out, so only speech is read (_SpeechTidy)
        async for frame in Agent.default.tts_node(self, _respelled(_tidied(holdon.scrub(self._noting(text), self._held))),
                                                  model_settings):
            yield frame

    async def _noting(self, text):
        """What Othos is saying now, kept for busy_word_heard's echo guard (its own "Goodbye" heard back)."""
        self._saying = ""
        async for piece in text:
            self._saying = (self._saying + str(piece))[-500:]
            yield piece

    def busy_word_heard(self, text: str) -> str | None:
        """A final transcript that is one word, 'Bye.' or 'Stop.', said while Othos is speaking or working: LiveKit holds
        it (fewer words than interruption min_words) until the user speaks again (Nov 24 call: "Bye." waited 11 s).
        Acted on here instead: a goodbye says goodbye and hangs up (not with a guest in the room, whose bye it may be,
        and not after a self-harm turn); a stop interrupts. Returns what was done ('bye', 'stop') or None."""
        s = self.session
        speech = getattr(s, "current_speech", None)
        if speech is None or speech.done() or not speech.allow_interruptions or speech.interrupted:
            return None      # not busy, or not interruptible: LiveKit takes the turn as usual
        kind = _busy_word(text, getattr(self, "_saying", ""), int(s.options.interruption.get("min_words", 0) or 0))
        if kind is None:
            return None
        if kind == "bye" and (self._guest or turnguard.blocks("reply_filters", getattr(self, "_user_text", "") or "")):
            log.info("one-word goodbye while busy left to LiveKit (guest in the room or a grave turn)")
            return None
        try:
            s.clear_user_turn()     # the held word, so it isn't joined to the next turn
            s.interrupt()
        except RuntimeError as e:
            log.info("one-word %s while busy not acted on: %s", kind, e)
            return None
        if kind == "bye":
            name = _user_name()
            s.say(f"Goodbye, {name}! Talk soon." if name else "Goodbye! Talk soon.")
            log.info("one-word goodbye while busy: said goodbye, ending the call")
            self._handoff = asyncio.ensure_future(_end_call(s))
        else:
            s.say("Okay.")
            log.info("one-word stop while busy: interrupted")
        return kind

    async def transcription_node(self, text, model_settings):
        """What the call page shows: never-say names swapped out, the same as the voice (held.py)."""
        async for piece in holdon.scrub(text, self._held):
            yield piece

    def _start_read_ahead(self, chat_ctx, reply: str) -> None:
        """While Othos speaks results worded by code, llama-server reads the conversation so far (with that reply), so
        the next turn the model answers starts mostly read (Nov 21, 00:51 call: three code-answered search turns left
        about 640 tokens, and the next reply took about 40 s just reading them). Stopped when the next turn starts;
        llama-server keeps what it has read by then."""
        self._stop_read_ahead()
        g = self._gaming
        if not llm_server.enabled() or (g is not None and g.use_gaming_model) or not reply.strip():
            return
        try:
            llm_ = self.session.llm
        except Exception:      # no session (tests)
            return
        if llm_ is None:
            return
        ctx = chat_ctx.copy()
        ctx.add_message(role="assistant", content=reply)
        self._ahead = asyncio.create_task(self._read_ahead(llm_, _for_model(ctx)))

    def _show_thinking_after(self, wait: float) -> None:
        """After "One moment." has been said, the screen shows "thinking" while the model still works. LiveKit keeps it
        on "speaking" until the whole reply ends, so Othos looked like it was talking with nothing said (Nov 21, 01:15
        call: 17 s and 24 s on the speaking screen). LiveKit has no public way to set this, so its own setter is used,
        guarded: if a LiveKit update renames it, the screen only stays as before."""
        self._cancel_show_thinking()

        async def later():
            await asyncio.sleep(wait)
            try:
                s = self.session
                if getattr(s, "agent_state", None) == "speaking":
                    s._update_agent_state("thinking")
                    log.info("screen set to thinking while the model works (after the filler)")
            except Exception as e:      # noqa: BLE001
                log.info("screen not set to thinking: %s", type(e).__name__)
        self._think_task = asyncio.create_task(later())

    def _cancel_show_thinking(self) -> None:
        task, self._think_task = getattr(self, "_think_task", None), None
        if task is not None and not task.done():
            task.cancel()

    def _stop_read_ahead(self) -> None:
        task, self._ahead = getattr(self, "_ahead", None), None
        if task is not None and not task.done():
            task.cancel()

    async def _read_ahead(self, llm_, ctx) -> None:
        t = time.monotonic()
        try:
            async with llm_.chat(chat_ctx=ctx, tools=[], extra_kwargs={"max_tokens": 1},
                                 conn_options=APIConnectOptions(max_retry=0, timeout=120)) as stream:
                async for _ in stream:
                    pass
            log.info("read ahead while speaking: %.1f s", time.monotonic() - t)
        except asyncio.CancelledError:
            log.info("read ahead stopped after %.1f s (the next turn began; what was read is kept)",
                     time.monotonic() - t)
            raise
        except Exception as e:
            log.info("read ahead skipped: %s", type(e).__name__)

    async def _model_stream(self, chat_ctx, tools, model_settings):
        """The language model for this turn: the normal one, or in gaming mode
        (GPU-heavy game) the CPU-only gaming model. Chosen per turn, so a switch
        never lands in the middle of a reply."""
        said = False
        try:
            async for chunk in self._model_chunks(chat_ctx, tools, model_settings):
                said = said or isinstance(chunk, str) or bool(getattr(chunk, "delta", None) and (chunk.delta.content or chunk.delta.tool_calls))
                yield chunk
        except Exception as e:
            # "The model produced output that does not match the expected format" twice, then a minute of silence (Nov 25)
            log.warning("the model gave no usable reply: %s", type(e).__name__)      # never its words
            if not said:
                yield MODEL_FAILED

    async def _model_chunks(self, chat_ctx, tools, model_settings):
        chat_ctx = _for_model(chat_ctx)   # results read out word for word aren't sent twice
        g = self._gaming
        if g is None or not g.use_gaming_model or g.cpu_llm is None:
            if llm_server.enabled() and not await llm_server.wait_ready(wait=60):
                log.warning("llama-server isn't answering: this turn can't get a reply")
            async for chunk in Agent.default.llm_node(self, chat_ctx, tools, model_settings):
                yield chunk
            return
        log.info("gaming mode: this turn answered by %s", g.cfg.gaming_model)
        tool_choice = getattr(model_settings, "tool_choice", None)
        kwargs = {"tool_choice": tool_choice} if isinstance(tool_choice, (str, dict)) else {}
        async with g.cpu_llm.chat(chat_ctx=chat_ctx, tools=tools,
                                  conn_options=self.session.conn_options.llm_conn_options, **kwargs) as stream:
            async for chunk in stream:
                yield chunk

    def _prompt_extras(self) -> str:
        """What the user said about the jokes and what they asked Othos to hold on to, as instruction sentences."""
        return humor.prompt_line(self._humor) + holdon.prompt_line(self._held)

    _weather_line = ""   # the weather sentence, set once it arrives (entrypoint's use_weather)

    def _build_instructions(self) -> str:
        """The whole instruction text, built in this one place so no part is lost when another part changes.
        The time goes last: it changes every minute, and anything after it can't reuse the model server's cache from
        the previous call. Without the time it greeted with "Good morning" just after midnight."""
        return (self._instr_base + self._prompt_extras() + self._weather_line
                + f"\n\nIt is {datetime.now():%A, %B %d, %Y, %I:%M %p}.")

    async def _code_chat_after_pin(self, rid: str, request: str, wait: float = 60.0, poll: float = 0.5) -> None:
        """Code chat once the owner's PIN approves request `rid` (typed in the Othos window); after `wait` seconds
        with no approval it's dropped and Othos says so. A wrong PIN approves nothing, so it ends the same way."""
        deadline = time.monotonic() + wait
        try:
            while time.monotonic() < deadline:
                if await asyncio.to_thread(ownerpin.take, rid, "code_chat"):
                    self.session.say("Thanks. Opening code chat.")
                    await _open_code_chat(request, self.session)
                    return
                await asyncio.sleep(poll)
            await asyncio.to_thread(ownerpin.cancel, rid)
            log.info("owner PIN for code chat: none came, code chat stays closed")
            self.session.say("I didn't get the owner's PIN, so code chat stays closed.")
        except asyncio.CancelledError:
            await asyncio.to_thread(ownerpin.cancel, rid)
            raise
        except Exception as e:     # noqa: BLE001  (the call may have ended)
            log.warning("owner PIN wait for code chat stopped: %s", type(e).__name__)

    async def _site_task_after_pin(self, rid: str, wait: float = 110.0, poll: float = 0.5) -> None:
        """A site task started by voice is queued once the owner's PIN approves request `rid`; with no approval in time
        (or a newer start replacing it) it's dropped and never queued. ownerpin keeps a request 2 minutes."""
        deadline = time.monotonic() + wait
        try:
            while time.monotonic() < deadline:
                current = getattr(self._workers, "pin_wait", None)
                if not current or current.get("rid") != rid:
                    return                                   # replaced by a newer start, or already done
                if await asyncio.to_thread(ownerpin.take, rid, "site_task"):
                    said = await asyncio.to_thread(self._workers.pin_done)
                    log.info("owner PIN approved a site task by voice")
                    if said and self.session is not None:
                        self.session.say("Thanks. " + said)
                    return
                await asyncio.sleep(poll)
            current = getattr(self._workers, "pin_wait", None)
            if current and current.get("rid") == rid:
                await asyncio.to_thread(self._workers.pin_dropped)
                log.info("owner PIN for a site task: none came, nothing queued")
                if self.session is not None:
                    self.session.say("I didn't get the owner's PIN, so I haven't started that task.")
        except asyncio.CancelledError:
            current = getattr(self._workers, "pin_wait", None)
            if current and current.get("rid") == rid:
                await asyncio.to_thread(self._workers.pin_dropped)
            raise
        except Exception as e:     # noqa: BLE001  (the call may have ended)
            log.warning("owner PIN wait for a site task stopped: %s", type(e).__name__)

    async def _held_hints(self, msg_id: str, user_text: str) -> str:
        """"I'm permanently disabled", "my pronouns are she/they", "my name is now Jo", "my friend Sam said she...":
        kept for every later call (held.py). Returns the short line to say back when the whole turn was that
        statement, else ''. Caught by code, never by the model."""
        if msg_id in self._held_seen:
            return ""
        self._held_seen.add(msg_id)
        kinds = holdon.catch(user_text, self._held)
        if not _held_whole_turn(user_text):   # the line won't be said, so the one-time pronoun question isn't used up
            kinds = [k for k in kinds if k != "ask_pronouns"]
        if not kinds:
            return ""
        new, line = holdon.apply(self._held, kinds)
        if new != self._held:
            self._held = new
            holdon.save(new)
            self._instr_base = holdon.scrub_text(self._instr_base, new)   # a name just retired leaves the instructions
            try:
                await self.update_instructions(self._build_instructions())
            except Exception as e:
                log.info("held: instructions not updated mid-call: %s", e)
            log.info("held: %s", kinds)   # the kind only, never the words
        return line

    async def _humor_hints(self, msg_id: str, user_text: str, prev_assistant: str) -> str:
        """Apply what the user said about the humor (once per message). Returns the short line to say back
        when the whole turn was the hint, else ''. The setting changes either way."""
        if msg_id in self._humor_seen:
            return ""
        self._humor_seen.add(msg_id)
        kinds = humor.catch(user_text, prev_assistant)
        if not kinds:
            return ""
        new, line = humor.apply(self._humor, kinds)
        if new != self._humor:
            self._humor = new
            humor.save(new)
            try:
                await self.update_instructions(self._build_instructions())
            except Exception as e:
                log.info("humor: instructions not updated mid-call: %s", e)
        humor.log_event(kinds, self._humor)
        log.info("humor hint %s -> level %d, puns %s, keep %s", kinds, self._humor["level"], self._humor["puns"], self._humor["keep"])
        return line if line and humor.whole_hint(user_text, kinds) else ""

    async def _save_by_code(self, note: str, reminder: bool = False, ask: bool = True) -> str:
        """Saves the note the user asked for and gives the line to say; asks for what's missing ("What should I save?",
        "What day and time is it?"), which the next turn answers."""
        if turnguard.blocks("save_by_voice", guest=bool(self._guest)):
            log.info("note asked for by voice: refused")
            return "Notes are only for the owner, so I didn't save that."
        if not note:
            self._note_follow = {"kind": "what"}
            return "Sure. What should I save?"
        self._last_note = None
        said = await self.save_note(None, note)
        log.info("note asked for by voice: %s", "saved" if said.startswith("Saved.") else "refused")     # never the words
        if not said.startswith("Saved."):
            return "That looks like a password or a number I never keep in notes, so I didn't save it."
        reply = f"Saved: {_to_you(note).rstrip('.!')}."
        if ask and notes_intent.needs_when(note):
            self._note_follow = {"kind": "when", "text": note, "path": self._last_note}
            return reply + " What day and time is it?"
        return reply + (" I can't remind you at a set time, but you can ask me for it." if reminder else "")

    async def _answer_note_follow(self, follow: dict) -> str | None:
        """The turn after "What should I save?" or "What day and time is it?"; None when it isn't an answer."""
        text = self._user_text
        if turnguard.blocks("note_follow", text, guest=bool(self._guest)):
            return None
        if follow["kind"] == "remove":
            return self._answer_removal(follow, text)
        if follow["kind"] == "remove_all":
            return self._answer_clean_out(follow, text)
        if follow["kind"] == "remove_what":
            if searchgate.declines(text) or notes_intent.remove_answer(text) == "no":
                return "Okay."
            wanted = notes_intent.remove_request(text)
            if wanted is None and "?" not in text and (notes_intent.key_words(text) or notes_intent.APPOINTMENT.search(text)):
                wanted = text                # "The dentist one."
            return self._offer_removal(wanted) if wanted else None
        if follow["kind"] == "what":
            if notes_intent.when_answer(text) == "no" or searchgate.declines(text):
                return "Okay."
            note = notes_intent.plain_note(text)
            return await self._save_by_code(note) if note else None
        kind = notes_intent.when_answer(text)
        if kind == "no":
            return "Okay, I'll leave it without a time." if follow["kind"] == "when" else "Okay."
        if kind != "when":
            return None                    # something else: the question lapses
        note = notes_intent.add_when(follow["text"], text)
        reply = await self._save_by_code(note, ask=False)      # asked once, not again ("Sometime in March.")
        # the note just saved without a time goes only once the new one is there: a refused or failed save keeps it
        if follow["kind"] == "when" and (old := follow.get("path")) is not None and self._last_note not in (None, old):
            old.unlink(missing_ok=True)
        return reply

    def _note_answer(self, wanted: str, strict: bool, say_none: bool = True) -> str | None:
        """The answer to a question about the user's notes, worded by code; None to fall back on the notes search.
        strict: they asked when something is, so a note must name that very thing (Nov 25 call: "When is that dentist
        appointment?" was answered from an old note about another one, as if it were tomorrow)."""
        if turnguard.blocks("notes_read", guest=bool(self._guest)):
            return "Notes are only for the owner, so I can't check them right now."
        words = notes_intent.key_words(wanted)
        notes = [n for p in NOTES_DIR.glob("*.md") if (n := _read_note(p))]
        if words:
            def hits(n):
                return sum(bool(re.search(rf"\b{re.escape(w)}", f"{n['text']} {n['tags']}", re.I)) for w in words)
            best = max((hits(n) for n in notes), default=0)
            found = [n for n in notes if best and hits(n) == best and (not strict or best == len(words))]
        else:
            found = [n for n in notes if notes_intent.APPOINTMENT.search(n["text"])] if notes_intent.APPOINTMENT.search(wanted) else []
        if not found:
            return "I don't have a note about that." if strict and say_none else None
        today = datetime.now().date()

        def order(n):     # what's coming, soonest first; then notes with no date, newest first; then what's past
            d = notes_intent.note_date(n["text"], n["saved"])
            return (0, d.toordinal()) if d and d >= today else (1 if d is None else 2, -n["saved"].timestamp())
        found.sort(key=order)
        log.info("notes asked about by voice: %d found", len(found))
        first = found[0]

        def line(n):
            return _to_you(n["text"]).strip().rstrip(".")
        if order(first)[0] == 2:
            return f"The last note I have about that, {_when_saved(first['saved'])}, says: {line(first)}. That date has passed."
        reply = f"Here's your note, {_when_saved(first['saved'])}: {line(first)}."
        more = [n for n in found[1:] if order(n)[0] != 2]
        return reply + (f" And another, {_when_saved(more[0]['saved'])}: {line(more[0])}." if more else "")

    # ------------------------------------------------------------ removing a note by voice (Proposal 1, step 1)
    def _removal_reply(self, chat_ctx) -> str | None:
        """Removing a note, or putting the last one back, when the user's own words ask; None when they don't (or on a
        self-harm turn, left whole for the kind reply). Code finds the note and reads it back with "Remove it?"; only a
        plain yes to that, on the next turn, removes it (_answer_removal). Never the model's choice."""
        text = self._user_text
        last = _last_said(chat_ctx)
        # no clean-out to bring back: "Put my notes back" is the last single removal's
        cleared = self._last_cleared if self._last_cleared and self._last_cleared.is_dir() else _newest_clean_out()
        back_all = cleared is not None and notes_intent.puts_all_back(text, self._last_cleared is not None)
        back =not back_all and notes_intent.put_back(text, self._last_removed is not None)
        just_saved = self._last_note is not None and last.startswith("Saved:")
        wanted = None if back or back_all else notes_intent.remove_request(text, just_saved)
        notes_talk = just_saved or bool(re.search(r"\b(?:notes?|reminders?)\b", last, re.I))
        every = not back and not back_all and wanted is None and notes_intent.removes_all(text, notes_talk)
        if not back and not back_all and wanted is None and not every:
            return None
        why = turnguard.why("remove_note", text, guest=bool(self._guest))
        if why == "guest":
            return "Notes are only for the owner, so I didn't change any."
        if why:
            return None
        if back_all:
            put, kept = _put_back_all(cleared)
            self._last_cleared = None
            log.info("notes put back by voice: %d, %d left removed", put, kept)
            if not put:
                return "There are no removed notes I can put back."
            said = f"Put back all {put} notes." if put > 1 else "Put back 1 note."
            return said + (f" {kept} stayed removed, because a note with the same name is there now." if kept else "")
        if back:
            removed = self._last_removed if self._last_removed and self._last_removed.exists() else _newest_removed()
            n = _read_note(removed) if removed else None
            if not n or (path := _put_back_file(removed)) is None:
                return "There's no removed note I can put back."
            self._last_removed, self._last_note = None, path
            log.info("note put back by voice")
            return f"Put back: {_to_you(n['text']).strip().rstrip('.')}."
        if every:
            return self._offer_clean_out()
        return self._offer_removal(wanted)

    def _offer_clean_out(self) -> str:
        """Says how many notes there are and asks first (Proposal 1, step 1b); only a plain yes on the next turn moves
        them (_answer_clean_out). The notes counted are the ones moved: one saved later isn't."""
        paths = sorted(NOTES_DIR.glob("*.md"))
        if not paths:
            return "You don't have any notes, so there's nothing to remove."
        self._note_follow = {"kind": "remove_all", "paths": paths}
        log.info("remove all notes asked: %d, asked first", len(paths))
        if len(paths) == 1:
            return "That's 1 note. Remove it and start clean?"
        return f"That's {len(paths)} notes. Remove all of them and start clean?"

    def _answer_clean_out(self, follow: dict, text: str) -> str | None:
        """The turn after "Remove all of them and start clean?": a plain yes moves every counted note to one clean-out
        folder in deleted\\, a no keeps them, anything else lets the question lapse with nothing removed."""
        answer = notes_intent.remove_all_answer(text)
        if answer == "no":
            return "Okay, I've kept them all."
        if answer != "yes":
            return None
        paths = [p for p in follow["paths"] if p.exists()]
        if not paths:
            return "Those notes are already gone."
        self._last_cleared = _clean_out(paths)
        if self._last_note in paths:
            self._last_note = None
        log.info("notes cleaned out by voice: %d moved to deleted", len(paths))
        said = f"Removed all {len(paths)} notes." if len(paths) > 1 else "Removed your note."
        return said + " You're starting clean. If you change your mind, say put my notes back."

    def _offer_removal(self, wanted: str) -> str:
        """Reads the note back and asks "Remove it?"; '' wanted = the note just saved."""
        if wanted == "":
            found = [(p, n) for p in [self._last_note] if p is not None and p.exists() and (n := _read_note(p))]
        else:
            found = self._notes_named(wanted)
        if not found:
            if wanted == "":
                self._note_follow = {"kind": "remove_what"}
                return "Which note should I remove? Say what it's about."
            log.info("remove a note asked: none found")
            return "I don't have a note about that, so I haven't removed anything."
        log.info("remove a note asked: %d found, asked first", len(found))
        (path, n), rest = found[0], [p for p, _ in found[1:]]
        self._note_follow = {"kind": "remove", "path": path, "rest": rest}
        lead = f"I have {len(found)} notes about that. The first, " if rest else "Your note, "
        return f"{lead}{_when_saved(n['saved'])}: {_to_you(n['text']).strip().rstrip('.')}. Remove it?"

    def _answer_removal(self, follow: dict, text: str) -> str | None:
        """The turn after "Remove it?": a plain yes removes it (moved to deleted\\), a no keeps it and offers the next
        one found, anything else lets the question lapse with nothing removed."""
        answer = notes_intent.remove_answer(text)
        if answer == "yes":
            path = follow["path"]
            if not path.exists():
                return "That note's already gone."
            self._last_removed = _remove_note_file(path)
            if self._last_note == path:
                self._last_note = None
            log.info("note removed by voice (moved to deleted)")
            return "Removed. If that was the wrong one, say put that note back."
        if answer != "no":
            return None
        rest = [p for p in follow.get("rest") or [] if p.exists()]
        if rest and (n := _read_note(rest[0])):
            self._note_follow = {"kind": "remove", "path": rest[0], "rest": rest[1:]}
            return f"Okay, kept. The next, {_when_saved(n['saved'])}: {_to_you(n['text']).strip().rstrip('.')}. Remove that one?"
        return "Okay, I've kept it."

    def _notes_named(self, wanted: str) -> list:
        """(path, note) for the notes that best match the words, soonest coming first, then undated newest first,
        then past ones; [] when none does."""
        words = notes_intent.key_words(re.sub(r"\b(?:last|latest|one|note|notes|reminder|reminders)\b", " ", wanted, flags=re.I))
        notes = [(p, n) for p in NOTES_DIR.glob("*.md") if (n := _read_note(p))]
        if words:
            def hits(n):
                return sum(bool(re.search(rf"\b{re.escape(w)}", f"{n['text']} {n['tags']}", re.I)) for w in words)
            best = max((hits(n) for _, n in notes), default=0)
            found = [(p, n) for p, n in notes if best and hits(n) == best]
        else:
            found = [(p, n) for p, n in notes if notes_intent.APPOINTMENT.search(n["text"])] if notes_intent.APPOINTMENT.search(wanted) else []
        today = datetime.now().date()

        def order(pn):
            d = notes_intent.note_date(pn[1]["text"], pn[1]["saved"])
            return (0, d.toordinal()) if d and d >= today else (1 if d is None else 2, -pn[1]["saved"].timestamp())
        return sorted(found, key=order)

    async def _self_check_reply(self, user_text: str) -> str:
        """The quiet self-check behind "How are you?": looks at this PC and the call, nothing spoken
        until the answer is ready, and words it from templates (selfcheck.py)."""
        workers = []
        for q in workers_voice.INSTALLED:
            try:
                workers.append({"name": q.name, "running": q.running(),
                                "working": q.read_status().get("state") == "working"})
            except Exception:
                pass
        facts = await self._check_facts(workers)
        reply = selfcheck.describe(facts, user_text)
        self._last_check = (facts, time.monotonic(), reply)
        log.info("self-check: %s -> %r", {k: v for k, v in facts.items() if k != "workers"}, reply)
        return reply

    async def _check_facts(self, workers: list | None = None) -> dict:
        g = self._gaming

        def read():
            return selfcheck.gather(
                _OLLAMA_ROOT, llm_server.model_name(),
                health=llm_server.root() + "/health" if llm_server.enabled() else "",
                workers=workers or [], gaming=bool(g and g.mode.on), camera=bool(_camera_publication()),
                starting=llm_server.starting())
        return await asyncio.to_thread(read)

    def _asks_check_more(self, chat_ctx) -> bool:
        check = getattr(self, "_last_check", None)
        if not check or time.monotonic() - check[1] > SELF_CHECK_MEMORY_S:
            return False
        said = next((i.text_content or "" for i in reversed(chat_ctx.items[:-1])
                     if isinstance(i, llm.ChatMessage) and i.role == "assistant"), "")
        return selfcheck.asks_more(self._user_text, right_after=said.strip() == check[2].strip())

    async def _self_check_more(self) -> str:
        """ "Could you expand on that?" after the self-check: what it saw then and sees now, in plain words."""
        then = self._last_check[0]
        now = await self._check_facts()
        reply = selfcheck.explain(then, now)
        log.info("self-check explained: then %s, now %s -> %r", then.get("ollama"), now.get("ollama"), reply)
        return reply

    # ---- keep leaked tool-call text out of speech --------------------------
    async def llm_node(self, chat_ctx, tools, model_settings):
        """Hold back the first few characters of each reply. If they look like a
        tool call written as text, never speak them: run the tool for real when
        it names one of ours, otherwise drop the text."""
        last = chat_ctx.items[-1] if chat_ctx.items else None
        self._stop_read_ahead()   # a new turn: the model's slot is needed now
        self._no_search = False
        self._cancel_show_thinking()
        if isinstance(last, llm.FunctionCallOutput) and self._verbatim:
            # search results already worded by code: speak them, skip the model (and read ahead meanwhile)
            self._verbatim = False
            self._start_read_ahead(chat_ctx, last.output)
            yield last.output
            return
        self._verbatim = False
        if isinstance(last, llm.FunctionCallOutput) and self._say_first:
            yield self._say_first
        self._say_first = ""
        tools = self._tools_for_turn(chat_ctx, tools)  # also reads this turn's words into _user_text
        if isinstance(last, llm.ChatMessage) and last.role == "user" and self._wait_rest:
            # "What are its": cut off mid-question; say nothing and answer it with the rest (_tools_for_turn joins them)
            log.info("unfinished turn: waiting for the rest")
            return
        offer_then = ""   # Othos's last reply offered to look this up (Decision 2); this turn answers it, or moves on
        if isinstance(last, llm.ChatMessage) and last.role == "user":
            _note_her_sky(self._user_text)  # "it's actually gray outside" beats the reading
            offer_then, self._pending_offer = self._pending_offer, ""
        if (isinstance(last, llm.ChatMessage) and last.role == "user" and (ferry := sources.ferry_ask(self._user_text))
                and not searchgate.told_not(self._user_text) and not turnguard.blocks("offer_search", self._user_text)):
            # today's sailings from the official page, worded by code; never a guess (Dec 17 call)
            self._allowed, self._gated_q, self._pending_offer = set(), "", ""
            log.info("ferry times asked: answered from the ferry service's page")
            yield await sources.ferry_answer(*ferry)
            return
        if isinstance(last, llm.ChatMessage) and last.role == "user" and _END_CALL.match(self._user_text.strip()):
            # "Othos, end the call": say goodbye, then hang up (code does it)
            log.info("end call asked for by voice")     # which command ran, never the words
            self._handoff = asyncio.create_task(_end_call(self.session))
            yield "Okay, ending the call. Bye!"
            return
        if isinstance(last, llm.ChatMessage) and last.role == "user":
            # a guest in the room: known from the introduction, or from a second voice when speech-to-text labels
            # speakers (voices.py; none today, so this part waits for Deepgram's labels or a local voiceprint)
            spk = self._voices.take()
            if spk and self._voices.is_new_voice(spk):
                self._voices.note_guest_voice(spk)
                if not self._guest:
                    self._guest = "a guest"   # a name comes with an introduction
                    log.info("guest mode on (a second voice)")
            if guest := _guest_intro(self._user_text):
                self._guest = guest
                self._voices.expect_guest(guest)
                await self._held_hints(last.id, self._user_text)   # "my friend Sam ... She's" kept (held.py)
                log.info("guest mode on")   # never the guest's name
                yield f"Hi {guest}, nice to meet you. I'm {ASSISTANT}."
                return
            if self._guest and _guest_left(self._user_text, self._guest):
                log.info("guest mode off")
                self._guest = None
            pending = _unanswered(chat_ctx)
            last_reply = next((i.text_content or "" for i in reversed(chat_ctx.items[:-1])
                               if isinstance(i, llm.ChatMessage) and i.role == "assistant"), "")
            what = _guest_turn(self._user_text, self._guest, pending, last_reply, speaker=spk, asked=self._asked_speaker)
            if what != "silent":
                self._asked_speaker = spk   # whom Othos is answering: their reply to a question is the one that counts
                if who := self._voices.label_for_model(spk):
                    # the model is told who spoke ("(said by Sam) Othos, what's your name?"); the call keeps the words.
                    # This turn's own words only: a cut-off start joined into _user_text is already in the call.
                    chat_ctx = chat_ctx.copy()
                    chat_ctx.items[-1] = llm.ChatMessage(
                        role="user", content=[f"(said by {who}) {_as_othos(chat_ctx.items[-1].text_content or '')}"])
            if what == "silent":
                await self._held_hints(last.id, self._user_text)   # "Sam's pronouns are..." still kept
                log.info("guest mode: not spoken to, no reply")
                return
            if what == "answer_pending":
                # a side remark right after a question to Othos: answer the question, with the model and no tools
                log.info("guest mode: side remark after a question; answering the question")
                self._user_text = _as_othos(next(p for p in reversed(pending) if _addressed(p)))
                tools, self._allowed = [], set()
        offer = getattr(self, "_code_chat_offer", None)
        if isinstance(last, llm.ChatMessage) and last.role == "user" and offer is not None:
            # the answer to "Switch to code chat? That ends this call." (the user, Nov 22: asked first, a plain yes only)
            self._code_chat_offer = None
            ans = _code_chat_answer(self._user_text)
            log.info("code chat offer answered: %s", ans or "something else")     # the kind only, never the words
            if ans == "yes" and self._guest:
                yield "I can only switch to code chat for the owner."
                return
            if ans == "yes":
                log.info("code chat switched by voice")
                self._handoff = asyncio.create_task(_open_code_chat(offer["request"], self.session))
                yield ("Opening code chat. See you there." if not offer["request"]
                       else "Opening code chat with your question.")
                return
            if ans == "no":
                yield "Okay, staying here."
                return
            if ans == "unclear" and not offer["again"]:
                self._code_chat_offer = {**offer, "again": True}      # asked once more, then it lapses
                yield "I haven't switched. Just say yes if you want code chat."
                return
            # anything else ("Yes, but first...", a new question): the call carries on, nothing switched
        if (isinstance(last, llm.ChatMessage) and last.role == "user"
                and (request := _code_chat_request(self._user_text)) is not None):
            # "Switch to code chat": code handles it; the page ends the call and opens /code
            log.info("code chat asked for by voice%s", " (with a question)" if request else "")
            if self._guest:
                # code chat can change files: never for a guest, yes or no (guest mode: an extra layer, not proof)
                log.info("code chat refused: guest mode is on")
                yield "I can only switch to code chat for the owner."
                return
            if ownerpin.needs_pin("code_chat"):
                # any voice reaches this, guests included, so the owner types the PIN in a window (never spoken);
                # typing it is the confirmation, so there's no spoken question as well
                rid = await asyncio.to_thread(ownerpin.request, "code_chat")
                self._handoff = asyncio.create_task(self._code_chat_after_pin(rid, request))
                yield "That needs the owner's PIN. Type it in the Othos window."
                return
            # asked first (the user, Nov 22): a phrase said in passing, or to someone else, must not end the call
            self._code_chat_offer = {"request": request, "again": False}
            yield "Switch to code chat? That ends this call." + (" I'll take your question there." if request else "")
            return
        if isinstance(last, llm.ChatMessage) and last.role == "user":
            # the workers refuse to start tasks while a guest is in the room (The Smithy's plan, Nov 22). Guest mode
            # knows a guest only from an introduction or a second voice, so this is an extra layer, not proof.
            self._workers.guest_on = bool(self._guest)
        if (isinstance(last, llm.ChatMessage) and last.role == "user"
                and (fs_reply := await asyncio.to_thread(self._workers.handle, self._user_text)) is not None):
            # Firestarter / the Smithy (the CPU workers), handled in code: workers_voice.py
            # ('' = say nothing: a step of a how-to being recorded, howto_recorder.py)
            log.info("workers by voice (%s)", "spoke" if fs_reply else "silent")     # never the words
            wait = getattr(self._workers, "pin_wait", None)
            if wait and wait.get("rid") != getattr(self, "_pin_watched", None):
                # a site task waits for the owner's PIN, typed in the Othos window (workers_voice._pin_hold)
                self._pin_watched = wait["rid"]
                if (older := getattr(self, "_pin_task", None)) and not older.done():
                    older.cancel()           # a newer start replaced it (workers_voice cancelled its request)
                self._pin_task = asyncio.create_task(self._site_task_after_pin(wait["rid"]))   # kept: not garbage-collected
            if fs_reply:
                yield fs_reply
            return
        if (isinstance(last, llm.ChatMessage) and last.role == "user" and self._gaming is not None
                and (cmd := _gaming_command(self._user_text))):
            # "Gaming mode on/off" or "is gaming mode on?": code does it and says so
            if cmd == "status":
                yield self._gaming.mode.describe()
                return
            log.info("gaming mode %s by voice", cmd)
            mode = await self._gaming.set_override(cmd)
            if cmd == "off":
                yield "Gaming mode off. I'm back on the normal model."
            elif self._gaming.failed_gaming_model:
                yield "Gaming mode on, but the gaming model didn't load, so I'm staying on the normal one."
            elif mode.voice_on_cpu:
                yield "Gaming mode on. I'll use the lighter model while you play."
            else:
                yield f"Gaming mode on. {mode.game or 'This game'} doesn't need the graphics card freed, so I'm keeping my normal model."
            return
        if isinstance(last, llm.ChatMessage) and last.role == "user":
            # notes and the camera done by code when the user's own words ask, never left to the model to call the
            # tool (model output fixes plan, fix 2: Granite said "I've saved Jane's birthday" and saved nothing)
            follow, self._note_follow = self._note_follow, None
            if follow and (reply := await self._answer_note_follow(follow)):
                yield reply
                return
            if (reply := self._removal_reply(chat_ctx)) is not None:
                # "Remove the note about the dentist." (Proposal 1, step 1): asked first, never saved as a note
                yield reply
                return
            # "Save it for later." to an offer to look something up is that answer, not a note
            to_offer = (offer_then or _offered_lookup(chat_ctx)) and searchgate.offer_reply(self._user_text) != ""
            if (not to_offer and (note := _save_ask(self._user_text, _user_before(chat_ctx))) is not None
                    and not holdon.catch(self._user_text, self._held) and not humor.catch(self._user_text)):
                # ("Remember that I use they/them" is held.py's and "Remember I hate puns" humor.py's, further down)
                yield await self._save_by_code(note, reminder=bool(_REMIND.search(self._user_text)))
                return
            if ("?" not in self._user_text and not turnguard.blocks("ask_when", self._user_text, guest=bool(self._guest))
                    and (news := notes_intent.new_appointment(self._user_text)) and not notes_intent.has_when(self._user_text)):
                # "I've got a dentist appointment coming up." with no day or time (the user's ask, Nov 25)
                self._note_follow = {"kind": "new", "text": news}
                log.info("appointment with no day or time: asked for one")
                yield "What day and time is it? I'll save it for you."
                return
            if (wanted := _find_ask(self._user_text)) is not None:
                when, own = notes_intent.asks_when(self._user_text), notes_intent.own(self._user_text)
                if (reply := self._note_answer(wanted, strict=when, say_none=own)) is not None:
                    yield reply
                    return
                if when:
                    wanted = None        # "When's the bus coming?" with no note about it: not a question about notes
            if wanted is not None:
                found = await self.search_notes(None, wanted)
                self._verbatim = False       # spoken here, not as a tool's output
                lines = [ln for ln in found.splitlines() if ln.startswith("[")]
                log.info("notes asked about by voice: %d found", len(lines))
                if "only for the owner" in found:
                    yield "Notes are only for the owner, so I can't check them right now."
                elif found.startswith("I don't have a note that says that exactly"):
                    yield found              # the closest note, already worded for the user
                elif lines and not found.startswith("No note uses"):
                    when, _, text = lines[0][1:].partition("] ")
                    reply = f"Here's your note, {when}: {_to_you(text).strip().rstrip('.')}."
                    if len(lines) > 1:
                        when2, _, text2 = lines[1][1:].partition("] ")
                        reply += f" And another, {when2}: {_to_you(text2).strip().rstrip('.')}."
                    yield reply
                else:
                    yield "I don't have a note about that."
                return
            if self._allowed == {"look"}:
                # the camera is on and the user asked Othos to look: code looks (the only tool offered this turn)
                said = await self.look(None, self._user_text)
                self._verbatim = False
                yield ("The camera's off. Turn it on with the camera button, then ask me again."
                       if said.startswith("The camera is off") else said)
                return
        if (isinstance(last, llm.ChatMessage) and last.role == "user"
                and (about := about_othos.kind(self._user_text))):
            # questions about Othos itself, answered from its own settings by code (Nov 23 call: "what model are you
            # working on?" got "I don't know"). Before the specs check: "how busy is my computer" isn't its specs.
            log.info("question about Othos answered by code (%s)", about)
            try:
                if about == "model":
                    g = self._gaming
                    gaming_cpu = bool(g is not None and g.use_gaming_model)
                    yield about_othos.model_reply(
                        g.cfg.gaming_model if gaming_cpu else llm_server.model_name(),
                        "llama-server" if llm_server.enabled() and (not gaming_cpu or llm_server.others_enabled()) else "ollama", gaming_cpu)
                elif about == "version":
                    yield await asyncio.to_thread(about_othos.version_reply)
                elif about == "online":
                    yield about_othos.online_reply(SPEECH, about_othos.livekit_is_local())
                else:
                    yield await asyncio.to_thread(about_othos.busy_reply)
            except Exception as e:
                log.info("answering a question about Othos failed: %s", type(e).__name__)
                yield "I couldn't read that from my settings just now."
            return
        if isinstance(last, llm.ChatMessage) and last.role == "user" and (
                searchgate.this_computer(self._user_text)
                or (any(searchgate.this_computer(t) for t in self._recent_user[-2:])   # "Yes." may come between
                    and (_YES_ONLY.match(self._user_text.strip()) or _SEARCH_WORDS.search(self._user_text))
                    and not _query_from(self._user_text, chat_ctx))):
            # "What are my computer specs?" (or "Look it up." right after it): read from this PC by code, never searched
            # (Nov 23 call: the model searched the user's name and town for it)
            log.info("this computer's specs answered by code")
            try:
                yield await asyncio.to_thread(_this_computer_reply)
            except Exception as e:
                log.info("reading this computer's specs failed: %s", type(e).__name__)
                yield "I couldn't read this computer's details just now."
            return
        if (isinstance(last, llm.ChatMessage) and last.role == "user"
                and _WEATHER_NOW.search(self._user_text) and not _WEATHER_LATER.search(self._user_text)
                and not _PLACE_NAMED.search(self._user_text) and (wx := _weather_reply())):
            # "What's the weather like outside?": the user's town's weather from the call-start check
            # (before the code-written search below, which would search with no place)
            log.info("weather answered from the call-start check")
            yield wx
            return
        if isinstance(last, llm.ChatMessage) and last.role == "user" and self._news and self._results:
            # follow-ups on a news roundup, answered from the stories already found
            if (reply := await self._news_followup(self._user_text)) is not None:
                yield reply
                return
            if self._followup_query and turnguard.blocks("follow_up", self._user_text):
                self._followup_query = ""
            if self._followup_query:  # a question about one story: search it, keep the roundup
                q, self._followup_query = self._followup_query, ""
                yield _lookup_lead(self._user_text) + " "
                yield await self._story_answer(q, self._user_text)
                return
        if NEW_SEARCH and isinstance(last, llm.ChatMessage) and last.role == "user":
            try:
                out = await self._search_turn(chat_ctx, offer_then)
            except Exception:      # a fault in the new code never costs a reply: the code below carries on
                log.exception("the new search understanding failed; the old code takes this turn")
                out = None
            if out is not None:
                for piece in out:
                    yield piece
                return
            if self._no_search:
                tools = [f for n, f in llm.ToolContext(tools).function_tools.items() if n in self._allowed]
        if isinstance(last, llm.ChatMessage) and last.role == "user" and (reply := self._answer_to_offer(chat_ctx, offer_then)):
            # Decision 2: the answer to "Want me to look that up?": yes, save it for later, not now, or no
            if isinstance(reply, str):
                yield reply
                return
            q, lead = reply
            self._answer_for = q      # the question that was offered decides an answer or a list, not the words of the yes
            yield lead
            yield llm.ChatChunk(
                id="othos-search",
                delta=llm.ChoiceDelta(role="assistant", tool_calls=[llm.FunctionToolCall(
                    name="web_search", arguments=json.dumps({"query": q, "count": 4}),
                    call_id=f"search_{uuid.uuid4().hex[:12]}",
                )]),
            )
            return
        if (isinstance(last, llm.ChatMessage) and last.role == "user" and self._saved_search
                and _ASKS_SAVED.search(self._user_text)):
            # "What did you find?" after "save it for later": the saved results, read out by code
            q, results, news = self._saved_search
            self._results, self._news, self._cursor = list(results), news, 0
            text = self._read_page(0, READOUT_COUNT, f"Here's what I saved about {q}.")
            self._verbatim = False   # spoken here, not as a tool's output
            yield text
            return
        if (isinstance(last, llm.ChatMessage) and last.role == "user" and self._offered_web
                and _YES.match(self._user_text) and not _STOP.match(self._user_text.strip())
                and searchgate.go_ahead(self._user_text) and not turnguard.blocks("offer_search", self._offered_web)):
            # "Yes" to "Want me to search the web?" after a Q and A answer: Tavily this time
            asked_web = next((i.text_content or "" for i in reversed(chat_ctx.items[:-1])
                              if isinstance(i, llm.ChatMessage) and i.role == "assistant"), "")
            if re.search(r"\b(?:search|look)\b[^.?!]*\b(?:web|online|internet)\b", asked_web, re.I):
                q, self._offered_web, self._force_web = self._offered_web, "", True
                log.info("web search after the Q and A answer: %r", q)
                yield _lookup_lead(q)
                yield llm.ChatChunk(
                    id="othos-search",
                    delta=llm.ChoiceDelta(role="assistant", tool_calls=[llm.FunctionToolCall(
                        name="web_search", arguments=json.dumps({"query": q, "count": 4}),
                        call_id=f"search_{uuid.uuid4().hex[:12]}",
                    )]),
                )
                return
        if (isinstance(last, llm.ChatMessage) and last.role == "user" and _offered_lookup(chat_ctx)
                and (_YES_ONLY.match(self._user_text.strip()) and searchgate.go_ahead(self._user_text)
                     or searchgate.offer_reply(self._user_text) == "yes")
                and (q := _offer_topic(chat_ctx) or self._earlier_local(chat_ctx) or _earlier_question(chat_ctx)
                     or (_same_topic_question(chat_ctx) if _offered_lookup(chat_ctx) else None))
                and not turnguard.blocks("offer_search", q)):
            # "Please do." to the model's own "Can I look that up for you?": search the question it offered to look
            # up (Nov 19 call: two yeses never searched, then the model said "Let me check..." without searching)
            log.info("search after a yes to Othos's offer: %r", q)
            self._answer_for = q
            yield _lookup_lead(q)
            yield llm.ChatChunk(
                id="othos-search",
                delta=llm.ChoiceDelta(role="assistant", tool_calls=[llm.FunctionToolCall(
                    name="web_search", arguments=json.dumps({"query": q, "count": 4}),
                    call_id=f"search_{uuid.uuid4().hex[:12]}",
                )]),
            )
            return
        if isinstance(last, llm.ChatMessage) and last.role == "user" and _asks_search_status(self._user_text):
            reply = _search_status(chat_ctx)
            log.info("search status answered by code: %r", reply)
            yield reply
            return
        if (isinstance(last, llm.ChatMessage) and last.role == "user"
                and _ASKED_WHAT_TO_SEARCH.search(_last_said(chat_ctx)) and searchgate.declines(self._user_text)):
            # "I'm good, Othos, but thank you." heard as "'m glad at Othos, but thank you." was searched (Nov 24 call)
            log.info("nothing to search: the user said no")
            yield "Okay."
            return
        if (isinstance(last, llm.ChatMessage) and last.role == "user"
                and _ASKED_WHAT_TO_SEARCH.search(_last_said(chat_ctx)) and _SAME_TOPIC.match(self._user_text)
                and (q := _same_topic_question(chat_ctx))):
            log.info("search for the topic just talked about")     # the kind only, never the words
            yield _lookup_lead(q)
            yield llm.ChatChunk(
                id="othos-search",
                delta=llm.ChoiceDelta(role="assistant", tool_calls=[llm.FunctionToolCall(
                    name="web_search", arguments=json.dumps({"query": q, "count": 4}),
                    call_id=f"search_{uuid.uuid4().hex[:12]}",
                )]),
            )
            return
        if (isinstance(last, llm.ChatMessage) and last.role == "user"
                and _ASKED_WHAT_TO_SEARCH.search(_last_said(chat_ctx))
                and not _YES_ONLY.match(self._user_text.strip()) and not _NOTHING_TO_SEARCH.match(self._user_text)
                and not searchgate.not_a_topic(self._user_text)
                and (q := _local_query(self._user_text, self._recent_user, getattr(self, "_last_subject", ""))
                     or _query_from(self._user_text, chat_ctx) or _bare_topic(self._user_text))):
            # "What would you like me to search for?" -> "Broadforks.": search it (Nov 20, 8:47 call: "I don't know
            # what broadforks are")
            log.info("search for what the user named after Othos asked: %r", q)
            yield _lookup_lead(q)
            yield llm.ChatChunk(
                id="othos-search",
                delta=llm.ChoiceDelta(role="assistant", tool_calls=[llm.FunctionToolCall(
                    name="web_search", arguments=json.dumps({"query": q, "count": 4}),
                    call_id=f"search_{uuid.uuid4().hex[:12]}",
                )]),
            )
            return
        if (isinstance(last, llm.ChatMessage) and last.role == "user" and not _last_reply_searched(chat_ctx)
                and (_ASKS_SOURCE.search(self._user_text) or _ASKS_WHERE_FROM.search(self._user_text))):
            # "Can you cite your source on that?": said by code, honestly (Nov 20, 8:47 call: "I don't know. Want me to
            # look it up?", and the yes then searched nothing)
            reply = self._source_reply(chat_ctx)
            log.info("source asked: %r", reply)
            yield reply
            return
        if isinstance(last, llm.ChatMessage) and last.role == "user":
            self._offered_web = "" if not _YES.match(self._user_text) else self._offered_web
        if (isinstance(last, llm.ChatMessage) and last.role == "user" and self._results and not self._news
                and (_ASKS_SOURCE.search(self._user_text) or _ASKS_WHERE_FROM.search(self._user_text))
                and (not _SEARCH_WORDS.search(self._user_text) or searchgate.why_not(self._user_text) == "not a search")):
            # "Can you reference the source?" / "the sources for the last search?" after a search answer: the real sites, said by
            # code (the model made up "The Spruce, Gardeners.com" on the Nov 10 call)
            sites = list(dict.fromkeys(_source_name(r.get("url", "")) for r in self._results[:4] if r.get("url")))
            if sites:
                listed = sites[0] if len(sites) == 1 else ", ".join(sites[:-1]) + f" and {sites[-1]}"
                log.info("sources of the last answer: %s", listed)
                yield f"That came from {listed}."
                return
        if isinstance(last, llm.ChatMessage) and last.role == "user" and self._wants_more(chat_ctx):
            # "Yes." to "Want to hear more?": the model didn't call more_results
            # for that, so call it directly
            n = _count_from(self._user_text) or 4
            yield llm.ChatChunk(
                id="othos-more",
                delta=llm.ChoiceDelta(role="assistant", tool_calls=[llm.FunctionToolCall(
                    name="more_results", arguments=json.dumps({"count": n}),
                    call_id=f"more_{uuid.uuid4().hex[:12]}",
                )]),
            )
            return
        if isinstance(last, llm.ChatMessage) and last.role == "user" and self._allowed == {"look"}:
            # "What am I holding?" with the camera on: code starts the look (the
            # language model can't see, so it has nothing to add)
            log.info("look started by code: %r", self._user_text)
            yield "Let me look."  # a new picture takes ~20 s on this laptop
            yield llm.ChatChunk(
                id="othos-look",
                delta=llm.ChoiceDelta(role="assistant", tool_calls=[llm.FunctionToolCall(
                    name="look", arguments=json.dumps({"question": self._user_text}),
                    call_id=f"look_{uuid.uuid4().hex[:12]}",
                )]),
            )
            return
        if (isinstance(last, llm.ChatMessage) and last.role == "user" and "look" not in self._allowed
                and _LOOK_CHALLENGE.search(self._user_text)
                and time.monotonic() - self._last_look[1] < LOOK_MEMORY_S):
            # "There's no red cup. Where did you see that?" right after a look: own
            # the mistake instead of letting the model deny saying it
            log.info("look questioned; told the user it was the vision model's mistake")
            yield ("Sorry, that's my mistake. It came from my camera picture: the vision model "
                   "sometimes describes things that aren't there. Ask me to look again if you like.")
            return
        if (isinstance(last, llm.ChatMessage) and last.role == "user" and "look" not in self._allowed
                and _asks_look(self._user_text) and not _ASKS_NOTES.search(self._user_text)
                and not _SEARCH_WORDS.search(self._user_text)):
            # asked to look with the camera off
            log.info("look asked with the camera off")
            yield "I can't see anything right now. Turn on the camera with the camera button, then ask me again."
            return
        if isinstance(last, llm.ChatMessage) and last.role == "user":
            # Twitch stays the subject for a few turns ("a user whose name is X" after a Twitch question)
            self._twitch_turns = 3 if re.search(r"\btwitch\b", self._user_text, re.I) else max(0, self._twitch_turns - 1)
        if (isinstance(last, llm.ChatMessage) and last.role == "user"
                and (channel := sources.twitch_channel_asked(self._user_text, self._twitch_turns > 0))):
            # "How many videos does Justice Brewing have on Twitch?", "Search Twitch for users
            # named Griffin": the Twitch API (free), worded by code (Nov 10 call went to Tavily)
            log.info("twitch channel lookup by code: %r", channel)
            yield "Let me check Twitch. "
            reply = await self._twitch_channel_reply(channel, self._user_text)
            yield reply[:1].upper() + reply[1:]  # "shroud isn't live" starts a sentence
            return
        if isinstance(last, llm.ChatMessage) and last.role == "user" and self._asks_check_more(chat_ctx):
            # "You mentioned you couldn't reach your local model. Could you expand on that?": from the check's readings,
            # before any search (Nov 20, 8:20 call: the model made up "trouble accessing the local data center")
            yield await self._self_check_more()
            return
        if (isinstance(last, llm.ChatMessage) and last.role == "user" and self._allowed == {"web_search"}
                and (q := (_news_query(self._user_text) or [None])[0]
                     # "Please verify that" / "double-check it": search the last topic again, deeper
                     or (self._last_query if _RESEARCH_ONLY.search(self._user_text) else None)
                     or _local_query(self._user_text, self._recent_user, getattr(self, "_last_subject", ""))
                     or _query_from(self._user_text, chat_ctx))):
            # Search with the user's own words, so the model doesn't spend 5-11 s
            # writing the call. Falls back to the model for follow-ups and anything personal.
            log.info("search query written by code: %r", q)
            n = _count_from(self._user_text) or 4
            yield _lookup_lead(self._user_text)  # spoken while Tavily searches, instead of silence
            yield llm.ChatChunk(
                id="othos-search",
                delta=llm.ChoiceDelta(role="assistant", tool_calls=[llm.FunctionToolCall(
                    name="web_search", arguments=json.dumps({"query": q, "count": n}),
                    call_id=f"search_{uuid.uuid4().hex[:12]}",
                )]),
            )
            return
        if (isinstance(last, llm.ChatMessage) and last.role == "user" and "search_notes" in self._allowed
                and _notes_question(self._user_text)):
            # "What did I say about X?": search notes with the user's own words.
            # The model spent ~12.5 s writing this call; search_notes drops the
            # filler words itself. Saving is code's too (_save_by_code); the model never holds the notes tools.
            q = _ADDRESS.sub("", self._user_text).strip() or self._user_text
            log.info("notes search started by code: %r", q)
            yield llm.ChatChunk(
                id="othos-notes",
                delta=llm.ChoiceDelta(role="assistant", tool_calls=[llm.FunctionToolCall(
                    name="search_notes", arguments=json.dumps({"query": q, "limit": 5}),
                    call_id=f"notes_{uuid.uuid4().hex[:12]}",
                )]),
            )
            return
        if (isinstance(last, llm.ChatMessage) and last.role == "user" and google_tools.asks_calendar(self._user_text)
                and not _SEARCH_WORDS.search(self._user_text) and _use_calendar(self._user_text)):
            # "What's on my calendar tomorrow?" / "Am I free Thursday afternoon?": Google Calendar, read-only, worded by code
            try:
                reply = await asyncio.wait_for(asyncio.to_thread(google_tools.calendar_answer, self._user_text), timeout=12)
            except Exception as e:
                log.info("calendar failed: %s", type(e).__name__)
                reply = "I couldn't reach your Google calendar just now. Try again in a minute."
            log.info("calendar answered by code (%d chars)", len(reply))   # never the events themselves
            self._verbatim = True
            yield reply
            return
        if (isinstance(last, llm.ChatMessage) and last.role == "user" and not _PLACE_NAMED.search(self._user_text)
                and not _SEARCH_WORDS.search(self._user_text)
                and (_ASKS_QUAKE.search(self._user_text) or _ASKS_AIR.search(self._user_text))):
            # "Any earthquakes?" / "How's the air? Any wildfire smoke?": USGS, AirNow and NOAA, worded by code
            replies = []
            if _ASKS_QUAKE.search(self._user_text) and (r := await _quake_reply(self._user_text)):
                replies.append(r)
            if _ASKS_AIR.search(self._user_text) and (r := await _air_reply(self._user_text)):
                replies.append(r)
            if replies:
                log.info("quake/air answered by code: %r", " ".join(replies)[:300])
                yield " ".join(replies)
                return
        if (isinstance(last, llm.ChatMessage) and last.role == "user"
                and _WHERE_LIVE.search(self._user_text) and not _SEARCH_WORDS.search(self._user_text)):
            # "Where do I live?" / "Where am I?": from the user's home town, never the web
            if not HOME_LOCATION:
                yield f"I don't know where you live yet. You can set your town in {ASSISTANT}'s settings."
            elif re.search(r"\bwhere (?:am i|are we)\b", self._user_text, re.I):
                yield f"As far as I know, you're home in {_home_spoken()}."
            else:
                yield f"You live in {_home_spoken()}."
            log.info("home location answered by code")
            return
        if (isinstance(last, llm.ChatMessage) and last.role == "user"
                and (filler := _filler_turn(self._user_text, pending := _unanswered(chat_ctx)))):
            if filler == "silent":
                # "Also," on its own: the user is still talking; say nothing and wait for the rest
                log.info("filler-only turn %r: no reply", self._user_text)
                return
            if filler == "name":
                log.info("only the name: answered yes")
                yield "Yes?"
                return
            # "Oh," right after an unanswered turn cut that reply off: answer that turn instead (Nov 18, Sam)
            log.info("filler-only turn %r after an unanswered turn: answering that one", self._user_text)
            self._user_text = _as_othos(next(p for p in reversed(pending) if not _FILLER_ONLY.match(p.strip())))
            tools, self._allowed = [], set()
        if isinstance(last, llm.ChatMessage) and last.role == "user":
            # "Go easy on the puns", "I like the humor, keep it": caught by code, kept for next time (humor.py)
            prev = next((i.text_content or "" for i in reversed(chat_ctx.items[:-1])
                         if isinstance(i, llm.ChatMessage) and i.role == "assistant"), "")
            hint_reply = await self._humor_hints(last.id, self._user_text, prev)
            held_reply = await self._held_hints(last.id, self._user_text)   # said only when that was the whole turn
            if held_reply and not self._allowed and _held_whole_turn(self._user_text):
                yield held_reply
                return
            if hint_reply and not self._allowed:
                yield hint_reply
                return
        if (isinstance(last, llm.ChatMessage) and last.role == "user" and not self._allowed
                and selfcheck.asks_back(self._user_text)):
            # "I'm fine, how are you?": a quiet self-check, answered by code (no model)
            yield await self._self_check_reply(self._user_text)
            return
        asked = next((i.text_content or "" for i in reversed(chat_ctx.items[:-1])
                      if isinstance(i, llm.ChatMessage) and i.role == "assistant"), "")
        # words about self-harm: the model's reply isn't shortened or reworded, and no quick "Goodbye! Talk soon." (the
        # crisis plan's own reply isn't built)
        grave = isinstance(last, llm.ChatMessage) and last.role == "user" and turnguard.blocks("reply_filters", self._user_text)
        if isinstance(last, llm.ChatMessage) and last.role == "user" and not self._allowed and not grave and (
                reply := _quick_reply(self._user_text, _user_name(), asked)):
            # plain "thank you" / "bye": no need to wait ~10 s for the model
            log.info("quick reply: %r", reply)
            if reply.startswith("Goodbye") and not self._guest:
                # a whole-turn goodbye ("Bye.", "Right, I'm off. Bye.") hangs up once it's said (the user, Nov 25:
                # "Yes, hang up"); with a guest in the room the bye may be theirs, so the call stays
                log.info("ending the call after a goodbye")
                self._handoff = asyncio.create_task(_end_call(self.session))
            yield reply
            return
        name = _user_name()
        namef = _NameFilter(name) if name and not _name_allowed(chat_ctx) else None
        greeting =not any(isinstance(i, llm.ChatMessage) and i.role in ("user", "assistant")
                           for i in chat_ctx.items)
        # hold a greeting's opening words until "Good afternoon" etc. has fully arrived
        check_chars = 40 if greeting else _LEAK_CHECK_CHARS

        # day/time talk: fixed in greetings; taken out of plain chat the user didn't ask that of
        # (not from answers built on notes, search or camera results)
        timef = None
        if greeting:
            timef = _TimeFilter(greeting=True)
        elif (isinstance(last, llm.ChatMessage) and last.role == "user"
              and not _ASKS_TIME.search(self._user_text)):
            timef = _TimeFilter(greeting=False)

        # a reply to the user's own words, not to a search result: "I found that..." can't be true (no search has run)
        claimf = _ClaimFilter() if isinstance(last, llm.ChatMessage) and last.role == "user" else None
        # ...and "I've saved that" / "I'll remember" can't be true either (no save has run): said as it is
        savef = _SavedClaimFilter() if claimf and not grave else None
        if isinstance(last, llm.FunctionCallOutput) and last.name == "search_notes" and not turnguard.blocks("notes_found_reply", self._user_text):
            # "Saved: you have a dentist appointment tomorrow morning" after a notes search, with nothing saved (Nov 24 call)
            savef = _SavedClaimFilter(found=True)
        # a closing "Would you like me to...?" left out when the last reply ended with one too (fix 7)
        offerf = _OfferFilter(_ends_with_offer(asked)) if claimf and not grave else None
        # two sentences, or six for a story / explanation / steps (fix 5); last, on what is really spoken
        capf = _SentenceCap(6 if _LONG_ASK.search(self._user_text) else 2) if claimf and not grave else None
        # no "I don't have feelings / as an AI" unless the user asked about it (fix 6)
        feelf = (_NoFeelingsFilter("?" in self._user_text)
                 if claimf and not grave and not _ASKS_ABOUT_SELF.search(self._user_text) else None)

        toolf = _ToolNameFilter()    # "web_search" is never said out loud (Nov 21, 01:47 call)
        said: list[str] = []         # what was spoken this turn (did the model already offer to look it up?)

        def speak(text: str) -> str:
            if greeting:
                text = _fix_greeting(text)
            text = namef.feed(text) if namef else text
            text = claimf.feed(text) if claimf and text else text
            text = savef.feed(text) if savef and text else text
            text = feelf.feed(text) if feelf and text else text
            text = toolf.feed(text) if text else text
            text = timef.feed(text) if timef and text else text
            text = offerf.feed(text) if offerf and text else text
            text = capf.feed(text) if capf and text else text
            said.append(text or "")
            return text

        def speak_rest() -> str:
            rest = namef.flush() if namef else ""
            if claimf:
                rest = (claimf.feed(rest) if rest else "") + claimf.flush()
            if savef:
                rest = (savef.feed(rest) if rest else "") + savef.flush()
            if feelf:
                rest = (feelf.feed(rest) if rest else "") + feelf.flush()
            rest = (toolf.feed(rest) if rest else "") + toolf.flush()
            rest = timef.feed(rest) if timef and rest else rest
            rest += timef.flush() if timef else ""
            if offerf:
                rest = (offerf.feed(rest) if rest else "") + offerf.flush()
            if capf:
                rest = (capf.feed(rest) if rest else "") + capf.flush()
            said.append(rest)
            return rest

        held = ""
        mode = None  # None = undecided, "speech" = normal reply, "leak" = tool-call text
        chunk_id = "othos"
        called = False  # the model made a real tool call this turn
        claimed = False  # the model began "Let me check..." on a turn with no search
        flushed = False  # the reply reached its sentence limit, and what was said went to the voice
        stream = self._model_stream(chat_ctx, tools, model_settings)
        if isinstance(last, llm.ChatMessage) and last.role == "user" and "web_search" in self._allowed:
            # a turn that may search: the model reads the search tool's instructions first (~10 s on this laptop), so
            # say something if it's still silent after a few seconds (Nov 20, 7:52 call: 15-19 s of silence)
            stream = _say_if_silent(stream, SEARCH_SILENCE_S)
        async for chunk in stream:
            if chunk is _SILENT:
                yield "One moment. "
                # the voice holds a last sentence until the next one starts: send it now, or it waits for the whole
                # reply (Nov 20, 8:20 call: said at 3 s, heard at 47 s)
                yield FlushSentinel()
                self._show_thinking_after(SHOW_THINKING_AFTER_S)
                continue
            if isinstance(chunk, llm.ChatChunk) and chunk.delta and chunk.delta.content:
                self._cancel_show_thinking()   # it's speaking again
            elif isinstance(chunk, str) and chunk.strip():
                self._cancel_show_thinking()
            if isinstance(chunk, llm.ChatChunk):
                chunk_id = chunk.id
                text = chunk.delta.content if chunk.delta else None
            else:
                text = chunk if isinstance(chunk, str) else None

            if not text:
                if isinstance(chunk, llm.ChatChunk) and chunk.delta and chunk.delta.tool_calls:
                    called = True
                yield chunk  # real tool calls, usage, markers
                continue
            if mode == "speech":
                if out := speak(text):
                    yield out
                if capf and capf.over and not flushed:
                    flushed = True
                    yield FlushSentinel()    # the voice holds its last sentence until more comes: say it now
                if capf and capf.full:
                    log.info("reply read to %d sentences; the model was stopped", capf.READ)
                    break            # stop the model writing what won't be said (saves the laptop's processor)
                continue

            held += text
            if mode is None:
                held = _ROLE_PREFIX.sub("", held)
                if len(held.lstrip()) >= check_chars and _TOOL_WORD.match(held) and not _LEAK_START.match(held):
                    log.warning("dropped a tool name the model said as a word: %r", held[:60])
                    held = _TOOL_WORD.sub("", held)
                if not (self._allowed - _CODE_ONLY_TOOLS) and not called and not grave and (claim := _claim_state(held)) != "no":
                    # "Let me check..." with no search to run: hold until it's clear, then search for real
                    if claim == "yes":
                        claimed = True
                        break
                    continue
                if len(held.lstrip()) >= check_chars:
                    mode = "leak" if _LEAK_START.match(held) else "speech"
                    if mode == "speech":
                        if out := speak(held):
                            yield out
                        held = ""

        if (mode is None and not claimed and not (self._allowed - _CODE_ONLY_TOOLS) and not called and not grave
                and _claim_state(held, final=True) == "yes"):
            claimed = True   # a short reply that was only "Let me check."
        if claimed:
            # the model said it was searching, but no search was offered or run (Nov 19 call: "Let me check... Ah, it
            # looks like I don't have the latest information"): run the search it promised, or say none was run
            # a yes, or a wordier one right after an offer ("Sure, if you can find it, that'd help me.")
            yes = bool(_YES_ONLY.match(self._user_text.strip()) or (_YES.match(self._user_text) and _offered_lookup(chat_ctx)
                                                                    and searchgate.offer_reply(self._user_text) != "later")
                       ) and searchgate.go_ahead(self._user_text)
            q = None if yes or searchgate.why_not(self._user_text) else _searchable(self._user_text, chat_ctx)
            q = q or (_offer_topic(chat_ctx) or self._earlier_local(chat_ctx) if yes else None) \
                or _earlier_question(chat_ctx, consented=yes and _offered_lookup(chat_ctx))
            if q and turnguard.blocks("offer_search", q):
                q = None
            if self._no_search:
                yield "Okay."          # the user said no: no search, whatever the model promised
                return
            if not q and (helped := await _help_in_rest(held, stream)):
                # nothing to search, but the reply goes on to say where to get help: say that
                yield helped
                self._gated_q = ""
                return
            if not q and self._gated_q:
                # Decision 2: the question wasn't asked as a search; offer it instead of searching unasked
                self._pending_offer, self._gated_q = self._gated_q, ""
                log.info("model claimed a lookup on a turn not asked as a search; offered instead")
                yield "I haven't looked that up yet. Want me to?"
                return
            if not q:
                log.info("model claimed a lookup with nothing to search; said so instead")
                yield "I haven't looked anything up yet. What would you like me to search for?"
                return
            log.info("model claimed a lookup; searching for real: %r", q)
            yield _lookup_lead(q)
            yield llm.ChatChunk(
                id="othos-search",
                delta=llm.ChoiceDelta(role="assistant", tool_calls=[llm.FunctionToolCall(
                    name="web_search", arguments=json.dumps({"query": q, "count": 4}),
                    call_id=f"search_{uuid.uuid4().hex[:12]}",
                )]),
            )
            return
        if mode is None:  # very short reply: decide now
            held = _ROLE_PREFIX.sub("", held)
            if _TOOL_WORD.match(held) and not _LEAK_START.match(held):
                log.warning("dropped a tool name the model said as a word: %r", held[:60])
                held = _TOOL_WORD.sub("", held)
            if _ROLE_ONLY.match(held):  # the model said only "assistant" and stopped
                log.warning("model replied with only its role label")
                held = ""
            if not held.strip():
                if not called and not any(
                        isinstance(i, llm.ChatMessage) and i.role == "assistant" for i in chat_ctx.items):
                    yield "Hi! How can I help?"  # greeting came out empty: don't start in silence
                return
            mode = "leak" if _LEAK_START.match(held) else "speech"
            if mode == "speech":
                if out := speak(held):
                    yield out
        if mode != "leak":
            if rest := speak_rest():
                yield rest
            if grave:
                self._gated_q = ""           # no "Want me to look that up?" here
            if self._gated_q and not called and isinstance(last, llm.ChatMessage) and last.role == "user":
                # Decision 2: answered from what Othos knows; the offer is said by code (no model time), once
                if not _OFFERS_LOOKUP.search("".join(said)):
                    yield " Want me to look that up?"
                self._pending_offer, self._gated_q = self._gated_q, ""
                log.info("offered to look it up")
            return

        names = set(llm.ToolContext(tools).function_tools)
        call = _parse_leaked_call(held, names)
        if call is None:
            log.warning("dropped tool-call text the model tried to speak: %r", held[:200])
            yield "Sorry, I got tangled up there. Could you say that again?"
            return
        log.warning("model wrote a %s call as text; running it as a real tool call", call[0])
        yield llm.ChatChunk(
            id=chunk_id,
            delta=llm.ChoiceDelta(
                role="assistant",
                tool_calls=[llm.FunctionToolCall(
                    name=call[0], arguments=call[1], call_id=f"leak_{uuid.uuid4().hex[:12]}",
                )],
            ),
        )

    # ---- the new search understanding (SEARCH_FLOW) ------------------------
    def _sync_search(self, chat_ctx, offered: str) -> None:
        """Brings the search state up to date from what really happened: the web_search calls in the conversation, the
        results held here, and the offer waiting. "I searched" can only come from a call that is there."""
        state, call, turns = self._search, None, 0
        lately = False
        for i in reversed(chat_ctx.items[:-1]):
            if isinstance(i, llm.FunctionCall) and i.name in ("web_search", "more_results"):
                lately = lately or turns < SOURCE_LOOKBACK_TURNS
                if i.name == "web_search":
                    call = i
                    break
            elif isinstance(i, llm.ChatMessage) and i.role == "user":
                turns += 1
        state.searched_turn = None if call is None else state.turn - turns
        state.status, state.results, state.cursor = "none", [], self._cursor
        if call is None:
            state.request = Request()
        else:
            try:
                q = str(json.loads(call.arguments or "{}").get("query") or "").strip()
            except (ValueError, AttributeError):
                q = ""
            if q and q != state.request.query:      # a search started elsewhere: its words are all that is known
                state.request = Request(subject=q)
            out = next((i for i in chat_ctx.items
                        if isinstance(i, llm.FunctionCallOutput) and i.call_id == call.call_id), None)
            if out is None or out.is_error or (out.output or "").startswith("Search failed"):
                state.status = "failed"
            elif lately:
                state.status, state.results = "found", list(self._results)
        state.offer = Offer(Request(subject=offered), state.turn) if offered else None
        state.held = Request(subject=self._held_offer) if self._held_offer else None

    async def _search_turn(self, chat_ctx, offer_then: str) -> list | None:
        """The new understanding of a turn: what to say or call for it, or None to leave it to the code below, which is
        unchanged. It takes what that code doesn't understand: corrections, more ways of saying yes, no, more, "where
        from?" and "did you search?", and a search asked for in words that code misses."""
        text = self._user_text
        if (_ASKED_WHAT_TO_SEARCH.search(_last_said(chat_ctx)) or _RESEARCH_ONLY.search(text)
                or sources.twitch_channel_asked(text, self._twitch_turns > 0)
                or (self._saved_search and _ASKS_SAVED.search(text))):     # "What did you find?": the saved results
            return None
        offered = offer_then
        if not offered and _offered_lookup(chat_ctx):
            offered = (_offer_topic(chat_ctx) or self._earlier_local(chat_ctx) or _earlier_question(chat_ctx)
                       or _same_topic_question(chat_ctx) or "")
        if offered and turnguard.blocks("offer_search", offered):
            offered = ""
        self._sync_search(chat_ctx, offered)
        state, prior = self._search, self._recent_user[-1] if self._recent_user else ""
        g = self._gaming
        use_model = llm_server.enabled() and not (g is not None and g.use_gaming_model) and not _machine_strained()
        turn = await understand_model.read(text, state, prior, use_model)
        action = search_flow.decide(text, state, prior, turn=turn)
        log.info("search understanding: %s -> %s", turn.kind, action.name)     # the kinds only, never the words
        words = len(text.split())

        def call(name: str, args: dict):
            return llm.ChatChunk(id=f"othos-{name}", delta=llm.ChoiceDelta(role="assistant", tool_calls=[
                llm.FunctionToolCall(name=name, arguments=json.dumps(args), call_id=f"{name}_{uuid.uuid4().hex[:12]}")]))

        if turn.kind == "no":
            self._no_search = True
            self._allowed = self._allowed - {"web_search", "more_results"}
            if "?" not in text:
                self._gated_q = ""          # no "Want me to look that up?" right after a no
            if offered and (turn.reason.startswith("model:") or (turn.reason == "told not to search" and words <= 6)):
                if turn.answer == "later":
                    self._held_offer = offered
                    return ["Okay. Just say \"look that up now\" whenever you want it."]
                return ["Okay."]
            return None
        if turn.kind == "more":
            if self._results and self._cursor < len(self._results) and not self._news and words <= 8:
                return [call("more_results", {"count": _count_from(text) or 4})]
            return None
        if turn.kind == "sources":
            if state.searched_turn is None and not re.search(r"\b(?:sources?|web ?sites?|sites?|pages?|links?|url)\b", text, re.I):
                return None
            sites = list(dict.fromkeys(_source_name(r.get("url", "")) for r in self._results[:4] if r.get("url")))
            if sites and _last_reply_searched(chat_ctx):
                return [f"That came from {', '.join(sites[:-1]) + ' and ' + sites[-1] if len(sites) > 1 else sites[0]}."]
            return [self._source_reply(chat_ctx)]
        if turn.kind == "status":
            # "Any luck with the garden?", "Is it done?" are talk: the turn must name the search, or point at one just run
            if not (_NAMES_SEARCH.search(text) or state.searched_lately() and _POINTS_AT_SEARCH.search(text)):
                return None
            q = state.request.query.rstrip("?.!")
            if state.status == "failed" and q:
                return [f"My search for {q} didn't go through. Would you like me to search for {q} now?"]
            return [_search_status(chat_ctx)]
        if action.name != "search":
            return None
        query = action.query
        if turn.kind == "search":
            # only one asked for in words: "Is there a place locally with a ramp?" is offered, not searched
            if (turn.reason != "asked" or "web_search" in self._allowed or self._allowed & {"search_notes", "look"}       # the code below has it
                    or _ASKS_NOTES.search(text) or google_tools.asks_calendar(text) or _WHERE_LIVE.search(text)
                    or _ASKS_QUAKE.search(text) or _ASKS_AIR.search(text)):
                return None
            own = ((_news_query(text) or [None])[0] or _local_query(text, self._recent_user, self._last_subject)
                   or _query_from(text, chat_ctx))
            if not own and any(turnguard.blocks("search_from_recent", x) for x in self._recent_user[-3:]):
                return None
            query = own or query
        elif turn.kind == "yes":
            plain = searchgate.offer_reply(text) in ("yes", "save") and offered
            if plain or (self._held_offer and searchgate.brings_back(text)):
                return None                 # the code below already does this one
            self._held_offer = ""
        if turnguard.blocks("offer_search", query) or (turn.kind == "correction" and turnguard.blocks("search_context", query)):
            return None
        self._save_next, self._answer_for, self._gated_q = action.read_later, query if turn.kind == "yes" else "", ""
        lead = "I'll look that up and save it for you. " if action.read_later else _lookup_lead(text)
        return [lead, call("web_search", {"query": query, "count": _count_from(text) or 4})]

    # ---- web search -------------------------------------------------------
    def _read_page(self, start: int, count: int, intro: str) -> str:
        """Results worded for speech by code: 'N. site: what it is.'"""
        items = self._results[start:start + (count if self._news else min(count, READOUT_COUNT))]
        self._cursor = start + len(items)
        if self._news:
            # a roundup, like someone catching you up; sources are on request ("where's that from?")
            self._read_urls |= {r.get("url", "") for r in items}
            lines = []
            for i, r in enumerate(items):
                line = _news_line(r)
                ago = _ago(r) if self._breaking else ""
                join = _ROUNDUP_JOIN[min(i, len(_ROUNDUP_JOIN) - 1)] if start == 0 else _ROUNDUP_JOIN[1 + i % 4]
                if ago:  # breaking news: "An hour ago: Ohio State is investigating..."
                    text = f"{join}{ago if join else ago[0].upper() + ago[1:]}: {line}"
                else:    # headlines keep their own capitals ("Meanwhile, Trump to meet...")
                    text = f"{join}{line}"
                lines.append(text.rstrip(".") + ".")
            more = self._cursor < len(self._results)
            tail = ("Want more on any of these, or where they came from? I can also keep going."
                    if more else "Want more on any of these, or where they came from?")
            text = "\n".join([intro, *lines, tail])
            self._verbatim = True
            log.info("news roundup: %s", text.replace("\n", " "))
            return text
        else:
            words = _ORDINALS if start == 0 else _ORDINALS[1:]  # a "more" page starts at "Next"
            lines = [f"{words[min(i, len(words) - 1)]}, from {_source_name(r.get('url', ''))}: {_spoken_headline(r)}."
                     for i, r in enumerate(items)]
        more = self._cursor < len(self._results)
        tail = "Want to hear more?" if more else "That's everything I found."
        text = "\n".join([intro, *lines, tail])
        self._verbatim = True
        log.info("search readout: %s", text.replace("\n", " "))
        return text

    def _answer_page(self, count: int) -> str:
        """Cleaned results for the model to answer a question from. Kept short: the
        model re-reads them on later turns (5 x 300 chars cost ~14 s, 3 x 200 ~7 s)."""
        items = self._results[:count]
        self._cursor = len(items)
        return "\n".join(
            # site last: put first, the model took "emeraldpalate.com" for a restaurant
            f"{i}. {_headline(r)}: {_clean_text(r.get('content', ''))[:200]} (from {_site(r.get('url', ''))})"
            for i, r in enumerate(items, 1)
        )

    @function_tool()
    async def web_search(self, context: RunContext, query: str, count: _Count = 4) -> str:
        """Search the web. Use for what something is or does, news, prices.
        Never for the user's own plans, appointments, or chit-chat.

        Args:
            query: Short search query, no personal details.
            count: Results to read, default 4.
        """
        save, self._save_next = getattr(self, "_save_next", False), False
        before = self._results
        reply = await self._web_search(query, count)
        if not save:
            return reply
        if self._results is before or not self._results:
            return reply          # nothing new was found: say what happened instead
        return self._save_found(query)

    def _save_found(self, query: str) -> str:
        """'Search it, but save it for later' (Decision 2, the user, Nov 22): the results go to the user's library as one
        page (library\\saved-searches\\), kept for "what did you find?" this call and found by later searches."""
        q = re.sub(r"\s+", " ", query).strip()
        results = list(self._results)
        self._saved_search = (q, results, self._news)
        lines = [f"Saved search: {q}", ""]
        for r in results[:8]:
            url = r.get("url", "")
            lines.append(f"- {_headline(r)}: {_clean_text(r.get('content', ''))[:600]}" + (f" ({url})" if url else ""))
        slug = time.strftime("%Y-%m-%d-%H%M-") + re.sub(r"[^a-z0-9]+", "-", q.lower()).strip("-")[:50]
        first = next((r.get("url", "") for r in results if r.get("url", "").startswith("http")), "")
        try:
            library.add_page("saved-searches", slug or "search", f"Saved search: {q}", first, "\n".join(lines),
                             licence="web pages, for your own reference")
            log.info("search saved to the library (%d results)", len(results))   # never the words
            where = " in your library"
        except Exception as e:
            log.info("saving the search failed: %s", type(e).__name__)
            where = " for this call"
        self._verbatim, self._say_first = True, ""
        return f"Done, I've saved it{where}. Ask me \"what did you find?\" when you want it."

    async def _web_search(self, query: str, count) -> str:
        user = self._user_text
        if turnguard.blocks("web_search", query, user or ""):
            self._verbatim = True
            log.info("web_search refused: self-harm")
            return "I won't look that up on the web."
        asked_n = _count_from(user)
        count = max(1, min(asked_n or _to_int(count, 4), MAX_PAGE))
        stripped = _strip_personal(_clean_query(query, user), user)   # never the user's name or town, unless said
        if not stripped:
            self._verbatim = True
            log.info("web_search refused: nothing left after taking out personal words")
            return "I won't search for that: it was only about you, and that stays on this computer."
        clean, dates = _dated_query(stripped)  # "yesterday's game" -> "November 8, 2026 game"
        topic = ""
        local_ask = bool(user) and searchctx.wants_local(user, clean)   # "near me", "in my area", "local"
        if user and not _WEATHER_TOPIC.search(clean):
            # "What are any good recommendations?" after "I'm looking for a butcher in my area": keep the topic,
            # and "near me" / "local" becomes the user's city and state (searchctx.py)
            clean, topic = searchctx.resolve(clean, user, [t for t in self._recent_user if not turnguard.blocks("search_context", t)],
                                              HOME_LOCATION,
                                              getattr(self, "_last_subject", ""))
        if (HOME_LOCATION and _WEATHER_TOPIC.search(clean) and not _PLACE_NAMED.search(user or "")
                and not _PLACE_NAMED.search(clean) and not sources.topic_of(f"{user} {clean}")):
            # (not "keep the solar battery warm": that's off-grid, not weather)
            clean = f"{clean} in {HOME_LOCATION}"  # "will it rain tomorrow?" -> in the user's town
        log.info("web_search %r (model wrote %r), count %d", clean, query, count)
        news = _news_query(user) if user else None
        if news:
            return await self._news_search(*news, count=min(count, 4) if not asked_n else count,
                                           summarize=bool(_SUMMARIZE.search(user)))
        self._news = False
        offered, self._answer_for = getattr(self, "_answer_for", ""), ""
        as_list = not user or _wants_list(offered or user)
        # "a plumber near me" is places, "activities in my area" an answer: _search_style decides (and is tested)
        place_ask = not as_list and _search_style(user, clean, topic, local_ask, offered or user) == "sites"
        self._last_query = clean  # for "verify that" / "double-check it"
        # recent events (games, scores, elections, "yesterday"...): Tavily's news search,
        # limited to those dates, searched more deeply; "verify" also searches deeply
        recent = bool(dates or _RECENT.search(user or "") or _RECENT.search(clean))
        deep = recent or bool(_RESEARCH.search(user or ""))
        # free sources first (the user, Nov 10: save Tavily credits); "search the web" skips them
        force_web, self._force_web = self._force_web or bool(_SEARCH_ONLINE.search(user or "")), False
        if not force_web:
            try:
                free = await asyncio.wait_for(self._free_answer(clean, user or clean, as_list, count, recent),
                                              timeout=12)
            except Exception as e:
                log.info("free sources failed: %s", e)
                free = None
            if free is not None:
                return free
        # the user's own library (library.py): reference pages kept on this PC, found only when every keyword matches
        if (not force_web and not local_ask and not recent and not _WEATHER_TOPIC.search(clean)
                and not _PRICE_ASK.search(user or clean) and library.available()):
            lib = await self._library_answer(clean, user or clean)
            if lib is not None:
                return lib
        # OpenStreetMap (sources.py): "Where's a butcher near me?" lists the nearest named places around the user's town,
        # by code. It has no reviews, so it offers a web search for those (Brave).
        brave_next, self._brave_next = self._brave_next, False
        if (local_ask or topic) and not force_web and not _PLACE_NAMED.search(user or ""):
            if kind := sources.osm_kind(topic or clean):
                try:
                    places = await asyncio.wait_for(sources.osm_places(kind), timeout=25)
                except Exception as e:
                    log.info("OpenStreetMap failed: %s", e)
                    places = []
                if places:
                    return self._osm_reply(kind, places)
        # Brave (sources.py) first for lists and local searches (and when Tavily is out or has failed); Tavily writes the
        # answers to questions. OTHOS_BRAVE=all sends every web search to Brave first.
        brave = []
        engine_used = "Tavily"
        if (sources.brave_ready() and not _PRICE_ASK.search(user or clean)
                and (as_list or place_ask or brave_next or BRAVE_ALL or _tavily_out())):
            try:
                brave = await asyncio.wait_for(sources.brave_search(clean, FETCH_N, "pw" if recent else ""), timeout=8)
            except Exception as e:
                log.info("Brave search failed: %s", e)
        if brave:
            result, engine_used = {"results": brave, "answer": None}, "Brave"
            as_list = as_list or place_ask   # "butchers near me": a list of places, read out by code
            log.info("search with Brave: %r (%d results)", clean, len(brave))
        else:
            if _tavily_out():
                self._verbatim = True
                log.info("Tavily credits used up; not searching %r", clean)
                return ("I've used up this month's web searches, and my free sources didn't have that. "
                        "Ask me something else, or try again next month.")
            if _PRICE_ASK.search(user or clean):
                return await self._price_answer(clean)
            try:
                global _tavily
                if _tavily is None:  # creating it blocks for ~0.7 s, so only once per process
                    _tavily = AsyncTavilyClient(api_key=os.getenv("TAVILY_API_KEY"))
                # for a question, Tavily also writes an answer from the pages it found
                # (~1 s), which saves the model 10-15 s of reading the results.
                # "advanced" names its sources and says when they disagree.
                extra_opts = {} if as_list else {"include_answer": "advanced"}
                if deep:
                    extra_opts["search_depth"] = "advanced"
                if recent:
                    news_opts = {"topic": "news"}
                    if dates:
                        news_opts["start_date"] = (min(dates) - timedelta(days=1)).isoformat()
                        news_opts["end_date"] = (max(dates) + timedelta(days=1)).isoformat()
                    else:
                        news_opts["time_range"] = "week"
                    log.info("news-style search: %s", news_opts)
                    result = await asyncio.wait_for(
                        _tavily_search(query=clean, max_results=FETCH_N, **extra_opts, **news_opts), timeout=10)
                    if not result.get("results"):  # nothing in the news index: try the whole web
                        log.info("news search found nothing; searching the whole web")
                        result = await asyncio.wait_for(
                            _tavily_search(query=clean, max_results=FETCH_N, **extra_opts), timeout=10)
                else:
                    result = await asyncio.wait_for(
                        _tavily_search(query=clean, max_results=FETCH_N, **extra_opts), timeout=8
                    )
            except Exception as e:
                rs = []
                if sources.brave_ready():   # Tavily failed: Brave, if it's set up
                    try:
                        rs = await asyncio.wait_for(sources.brave_search(clean, FETCH_N, "pw" if recent else ""), timeout=8)
                    except Exception:
                        rs = []
                if not rs:
                    return f"Search failed: {e}"
                result, engine_used = {"results": rs, "answer": None}, "Brave"
        self._results = result.get("results", [])
        self._cursor = 0
        if self._results and _WHERE_TO_BUY.search(clean):
            self._results = _rank_for_buying(self._results, HOME_LOCATION)
            log.info("where-to-buy order: %s", [_site(r.get("url", "")) for r in self._results[:4]])
        if not self._results:
            return "No results found."
        if len(clean.split()) <= 6 and not searchctx.is_generic(clean) and not _WEATHER_TOPIC.search(clean):
            self._last_subject = topic or clean     # "hairless cats": the next "options for breeders" is about them
        if topic and not searchctx.relevant(topic, self._results, result.get("answer")):
            # nothing that came back mentions what was asked for (TV shows for a butcher): don't read it out
            log.info("search for %r came back off-topic (%d results); not read out", topic, len(self._results))
            self._results, self._cursor, self._verbatim = [], 0, True
            return searchctx.no_match_reply(topic, HOME_LOCATION)
        weather = bool(_WEATHER_TOPIC.search(clean))
        if weather:  # Fahrenheit only: the model said "13 degrees" from "(about 13 °C)"
            for r in self._results:
                r["content"] = _fahrenheit_only(r.get("content", ""))
        engine = _engine_named(user)
        note = f"I search with {engine_used}, not {engine}. " if engine else ""
        if as_list:
            return self._read_page(0, count, note + "Here's what I found.")
        spoken = _short_answer(_fahrenheit_only(result.get("answer")) if weather else result.get("answer"))
        if spoken and topic and not searchctx.answer_fits(topic, spoken):
            log.info("search answer doesn't mention %r; not spoken: %s", topic, spoken[:120])
            spoken = ""      # (Nov 20: hairless cat breeders, answered with the Kennel Club's advice for dogs)
        if spoken and (weather or _NOW_ASKED.search(clean)) and _dated_past(spoken, datetime.now().date()):
            log.info("search answer is dated in the past; not read out as now: %s", spoken[:120])
            spoken = ""
        if spoken and _ABOUT_A_PAGE.search(spoken):
            # "The speaker says they don't use a broadfork...": a summary of one video, not an answer (Nov 20, 8:47 call)
            log.info("search answer describes a page or video; not spoken: %s", spoken[:120])
            spoken = ""
        if spoken and _backed_by(spoken, self._results):
            self._cursor = len(self._results)  # nothing left to page through
            self._verbatim = True
            log.info("search answer (Tavily): %s", spoken)
            return note + spoken
        if _machine_strained():
            # memory nearly full: the local model reads the results at 1-5 words a second (Dec 13 call: no search was
            # ever answered, 65 s and more). Read them out by code instead, as a list.
            log.info("machine strained (memory %.0f%%): results read out by code, not summarised by the model",
                     psutil.virtual_memory().percent)
            return self._read_page(0, count, note + "Here's what I found.")
        if engine:
            self._say_first = note
        extra = f" Name up to {asked_n}." if asked_n else ""
        if weather:
            extra += " Give temperatures in Fahrenheit."
        return self._answer_page(max(3, min(asked_n or 3, 5))) + _ANSWER_FROM_RESULTS + extra

    async def _library_answer(self, clean: str, user: str) -> str | None:
        """Passages from the user's own library (library\\), for the model to answer from; None if nothing fits.
        Needs two or more keywords and every one of them in the page, so a stray word doesn't pull in a page."""
        if len(library.keywords(clean)) < 2:
            return None
        try:
            hits = await asyncio.wait_for(asyncio.to_thread(library.search, clean, "", 3, True), timeout=4)
        except Exception as e:
            log.info("library search failed: %s", e)
            return None
        if not hits:
            return None
        log.info("library answer for %r from %s", clean, [h["path"].rsplit("library", 1)[-1] for h in hits])
        self._results = [{"title": h["title"], "url": h["url"] if h["url"].startswith("http") else "",
                          "content": h["text"], "outlet": "your library"} for h in hits]
        self._cursor = len(self._results)
        lines = []
        for i, h in enumerate(hits, 1):
            when = f", saved {h['fetched']}" if h.get("fetched") else ""
            lines.append(f"{i}. {h['title']}: {_clean_text(h['text'])[:320]} (from your library, {h['source'].split('/')[0]}{when})")
        return "\n".join(lines) + _ANSWER_FROM_LIBRARY

    def _osm_reply(self, kind, places: list[dict]) -> str:
        """The places OpenStreetMap lists near the user's town, worded by code. It has no reviews: says so."""
        one, many, _tags = kind
        us = bool(re.search(r"\b(?:US|USA)\s*$", HOME_LOCATION or "")) or not HOME_LOCATION
        place = searchctx.city_state(HOME_LOCATION).split(",")[0] or "you"

        def far(km: float) -> str:
            d = km * 0.621371 if us else km
            unit = "mile" if us else "kilometer"
            if d < 0.15:
                return "right nearby"
            d = round(d, 1)
            return f"about {d:g} {unit}{'' if d == 1 else 's'} away"

        def one_line(p: dict) -> str:
            return f"{p['name']}, {far(p['km'])}" + (f", at {p['street']}" if p.get("street") else "")

        top = places[:4]
        parts = [f"OpenStreetMap lists {len(places)} {many if len(places) != 1 else one} near {place}."]
        parts.append(f"The closest is {one_line(top[0])}.")
        if len(top) > 1:
            rest = [one_line(p) for p in top[1:]]
            parts.append("Next: " + "; ".join(rest) + ".")
        parts.append("It doesn't have reviews, so I can't say which is best. Want me to search the web for reviews?")
        self._results = [{"title": p["name"], "url": p["website"] or f"https://www.openstreetmap.org/{p['id']}",
                          "content": ", ".join(x for x in (p["street"], p["city"], p["phone"], p["hours"]) if x)}
                         for p in places]
        self._cursor, self._news, self._verbatim = len(top), False, True
        loc = searchctx.city_state(HOME_LOCATION)
        self._offered_web = f"best {one} reviews" + (f" near {loc}" if loc else "")
        self._brave_next = True
        log.info("OpenStreetMap: %d %s near the town, nearest %s", len(places), many, places[0]["name"])
        return " ".join(parts)

    async def _free_answer(self, q: str, user: str, as_list: bool, count: int, recent: bool) -> str | None:
        """An answer from the free sources (sources.py), or None to search with Tavily.
        Code words the reply for weather, Twitch, videos, patterns and Joomla releases;
        Q and A answers go to the model, framed as what people there suggest."""
        text = f"{user} {q}"
        # weather words only when it's really about the weather ("keep the battery warm" isn't)
        if (HOME_LOCATION and sources.topic_of(text) is None and not _PLACE_NAMED.search(user)
                and (_ASKS_WEATHER.search(user) or re.search(r"\b(?:weather|forecast|rain\w*|snow\w*|"
                                                             r"temperatures?|wind\w*)\b", user, re.I))
                and not _PLACE_NAMED.search(re.sub(r"\s+in " + re.escape(HOME_LOCATION) + r"$", "", q))):
            if said := await _forecast_reply(user):  # "Will it rain tomorrow?": NWS for the user's town
                self._results, self._cursor, self._verbatim = [{"url": "https://www.weather.gov/"}], 1, True
                return said
            return None
        if sources.BOOKS_ASK.search(user):  # "What's on the bestseller list?": NYT Books
            try:
                name, books = await asyncio.wait_for(sources.nyt_books(user), timeout=12)
            except Exception:
                name, books = "", []
            if books:
                self._results, self._cursor, self._news, self._verbatim = (
                    [{"url": "https://www.nytimes.com/books/best-sellers/"}], 1, False, True)
                parts = [f"{b['title']} by {b['author']}" + (", its first week" if b["weeks"] == 1 else
                                                              f", {b['weeks']} weeks on the list" if b["weeks"] > 8 else "")
                         for b in books[:5]]
                listed = "; ".join(parts[:-1]) + f"; and {parts[-1]}" if len(parts) > 1 else parts[0]
                return f"Top of the New York Times {name} list this week: {listed}."
        if game := sources.twitch_game_asked(user):  # "How many people are streaming Minecraft?"
            if t := await sources.twitch_category(game):
                self._results, self._cursor, self._news, self._verbatim = [{"url": "https://www.twitch.tv/"}], 1, False, True
                return _twitch_line(t)
        if sources.wants_videos(user):  # "Any good OBS tutorials?"
            vids = await sources.youtube(q, n=6)
            if vids:
                picked, seen = [], set()
                for v in vids:  # one per channel
                    if v["channel"] not in seen:
                        picked.append(v)
                        seen.add(v["channel"])
                self._results, self._cursor, self._news, self._verbatim = picked, 0, False, True
                return _videos_line(picked[:3])
        topic = sources.topic_of(text)
        if topic == "crafts" and sources.wants_patterns(user):  # "Any free beginner crochet hat patterns?"
            craft = re.search(r"\b(knit|crochet)", user, re.I)
            pats = await sources.ravelry_patterns(q if re.search(r"knit|crochet", q, re.I)
                                                  else f"{q} {craft.group(1) if craft else ''}")
            if pats:
                self._results, self._cursor, self._news, self._verbatim = pats, 0, False, True
                return _patterns_line(pats)
        if topic == "joomla" and re.search(r"\b(?:version|release[ds]?|update[ds]?|came out|upgrade)\b", user, re.I) \
                and not re.search(r"\bhow\b|\b(?:security|vulnerab\w*|exploits?|patch(?:es)?|cve)\b", user, re.I):
            if rel := await sources.joomla_release():
                self._results, self._cursor, self._news, self._verbatim = [{"url": rel["url"]}], 1, False, True
                return f"Joomla's latest release is {rel['version']}, from {_fmt_day(rel['when'].astimezone())}."
        if topic == "joomla" and re.search(r"\b(?:security|vulnerab\w*|exploits?|patch(?:es)?|cve)\b", user, re.I):
            notes = await sources.feed(sources.JOOMLA_SECURITY_FEED, "Joomla")
            if notes:
                first = sources._when(notes[0]["published_date"])
                names = [re.sub(r"^\[\d+\]\s*-\s*(?:Core\s*-\s*)?", "", n["title"]) for n in notes[:3]]
                self._results, self._cursor, self._news, self._verbatim = notes[:3], 3, False, True
                return (f"Joomla's latest security notices, from {_fmt_day(first) if first else 'recently'}: "
                        + "; ".join(names) + ". Keeping Joomla up to date covers those.")
        if topic and not recent and not as_list:
            found = await sources.stack_exchange(q, sources.TOPICS[topic]["se"])
            if found:
                self._results, self._cursor, self._news = found, len(found), False
                self._offered_web = q  # "Yes" to "want me to search the web?" searches Tavily
                lines = [f"{i}. Question: {r['title']}. Answer voted best ({r['votes']} votes): {r['content'][:380]}"
                         for i, r in enumerate(found, 1)]
                return "\n".join(lines) + _ANSWER_FROM_QA.format(where=sources.TOPICS[topic]["where"])
        if not recent and not as_list and (m := _DEFINITION.match(q)) \
                and not re.search(r"\b(?:of|in|on|for|between|does|do|did|to|from|with)\b", m.group("x"), re.I):
            if w := await sources.wikipedia(m.group("x")):  # "What is permaculture?"
                self._results, self._cursor, self._news, self._verbatim = [w], 1, False, True
                return _short_answer(w["content"], 55, 2)
        return None

    async def _price_answer(self, q: str) -> str:
        """A stock or crypto price from web search (no quote service, the user's choice):
        spoken only if a $ figure sits next to price words, not estimate words, in the
        sources; said with its source and how current it is. Never the model's guess."""
        self._verbatim, self._news = True, False
        try:  # Tavily's finance search gave a timed market price (Nov 10 test); news as a fallback
            result = await asyncio.wait_for(_tavily_search(
                query=f"{q} today", topic="finance", include_answer="advanced", max_results=8), timeout=12)
            if not result.get("results"):
                raise RuntimeError("no finance results")
        except Exception as e:
            log.info("finance search: %s; trying news", e)
            try:
                result = await asyncio.wait_for(_tavily_search(
                    query=f"{q} today", topic="news", time_range="day", search_depth="advanced",
                    include_answer="advanced", max_results=8), timeout=12)
            except Exception as e2:
                log.info("price search failed: %s", e2)
                return "Sorry, I couldn't reach the web just now."
        self._results, self._cursor = result.get("results", []), len(result.get("results", []))
        answer = _clean_text(result.get("answer") or "")
        site = _source_name(self._results[0].get("url", "")) if self._results else "the web"
        # "a regular-market price of 168.25 (as of 2026-11-10 18:35 UTC)": said by code, in the user's time
        m = re.search(r"(?:regular[\s‑-]?market |current |last |latest |trading )?price (?:of|is|at|was)\s*\$?"
                      r"(\d[\d,]*(?:\.\d+)?)[^.;]*?\bas of\s+(\d{4})\D?(\d{2})\D?(\d{2})\s+(\d{1,2}:\d{2})\s*UTC", answer, re.I)
        if m and _in_context(f"The stock price is ${m.group(1)}.", self._results):
            from datetime import timezone
            when = datetime.strptime(f"{m.group(2)}-{m.group(3)}-{m.group(4)} {m.group(5)}", "%Y-%m-%d %H:%M") \
                .replace(tzinfo=timezone.utc).astimezone()
            day = "" if when.date() == datetime.now().date() else f" on {when:%A}"
            name = re.sub(r"\b(?:what(?:'s| is)|the|current(?:ly)?|stock|share|price|today|right now|now|of|how much is|"
                          r"othos)\b|[?.,!]", " ", q, flags=re.I)
            name = " ".join(name.split()) or "It"
            log.info("price answer (Tavily finance): %s at %s %s", name, m.group(1), when)
            return (f"{name} was at ${m.group(1)} as of {when:%I:%M %p}{day}, going by {site}. "
                    "Prices move fast, so treat that as a rough figure.").replace(" 0", " ", 1)
        # no time given: "a regular-market price of 168.25" with the day it's for, if any
        m = re.search(r"(?:regular[\s‑-]?market |current |latest |trading )price (?:of|is|at|was)\s*\$?"
                      r"(\d[\d,]*(?:\.\d+)?)", answer, re.I)
        if m and _in_context(f"The stock price is ${m.group(1)}.", self._results):
            d = re.search(r"\b(\d{4})\D?(\d{2})\D?(\d{2})\b", answer)
            today = bool(d) and f"{d.group(1)}-{d.group(2)}-{d.group(3)}" == datetime.now().strftime("%Y-%m-%d")
            name = re.sub(r"\b(?:what(?:'s| is)|the|current(?:ly)?|stock|share|price|today|right now|now|of|how much is|"
                          r"othos)\b|[?.,!]", " ", q, flags=re.I)
            name = " ".join(name.split()) or "It"
            log.info("price answer (Tavily finance, no time): %s at %s", name, m.group(1))
            return (f"{name} was at ${m.group(1)} {'today' if today else 'recently'}, going by {site}, "
                    "though I couldn't tell the exact time. Prices move fast, so treat that as a rough figure.")
        spoken = _short_answer(answer, 45, 2)
        has_price = bool(re.search(r"\$\s?\d", spoken or ""))
        if not (spoken and has_price and _PRICE_WORDS.search(spoken) and not _ESTIMATE.search(spoken)
                and _backed_by(spoken, self._results)):
            log.info("price: no clear figure in context (%r)", spoken)
            return ("I found pages about it, but no clear current price I can trust: the numbers there "
                    "are mixed up with estimates and older figures.")
        when = re.search(r"\b(?:as of|at (?:the )?close|closed|today|this morning|this afternoon|yesterday|"
                         r"on (?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
                         r"jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec))\b", spoken, re.I)
        site = _source_name(self._results[0].get("url", "")) if self._results else "the web"
        log.info("price answer (Tavily, in context): %s", spoken)
        return (f"{spoken} That's going by {site}"
                + ("." if when else ", and I couldn't tell how current it is."))

    async def _twitch_channel_reply(self, name: str, user: str) -> str:
        """Twitch channels for a name, or one channel's videos and followers."""
        try:
            found = await asyncio.wait_for(sources.twitch_channels(name), timeout=8)
        except Exception as e:
            log.info("twitch channel search failed: %s", e)
            found = []
        self._results, self._cursor, self._news = [{"url": "https://www.twitch.tv/"}], 1, False
        if not found:
            return f"I couldn't find a Twitch channel called {name}."
        best = found[0]
        exact = best.get("exact", False)
        if re.search(r"\bhow many\b|\bvideos?\b|\bvods?\b|\bfollowers?\b", user, re.I):
            try:
                st = await asyncio.wait_for(sources.twitch_channel_stats(best), timeout=10)
            except Exception:
                st = {}
            lead = "" if exact else f"The closest channel I found is {best['name']}. "
            parts = []
            if st.get("videos") is not None:
                n = st["videos"]
                parts.append(f"more than {n} videos" if st.get("videos_more") else
                             f"{n} video{'' if n == 1 else 's'}" if n else "no saved videos")
            if st.get("followers") is not None:
                parts.append(f"{st['followers']:,} follower{'' if st['followers'] == 1 else 's'}")
            if not parts:
                return lead + f"I found {best['name']} on Twitch, but couldn't get their numbers."
            live = f" They're live right now{', playing ' + best['game'] if best['game'] else ''}." if best["live"] else ""
            return lead + f"{best['name']} has " + " and ".join(parts) + " on Twitch." + live
        if re.search(r"\b(?:live|on air|streaming (?:right )?now)\b", user, re.I):  # "Is Shroud live?"
            lead = "" if exact else f"The closest channel I found is {best['name']}. "
            if best["live"]:
                return lead + f"Yes, {best['name']} is live right now" + (f", playing {best['game']}." if best["game"] else ".")
            return lead + f"{best['name']} isn't live right now" + (f"; they usually stream {best['game']}." if best["game"] else ".")
        def say(c):
            if c["live"]:
                return f"{c['name']}, live now" + (f" playing {c['game']}" if c["game"] else "")
            return c["name"] + (f", who streams {c['game']}" if c["game"] else "")
        names = [say(c) for c in found[:5]]
        listed = names[0] if len(names) == 1 else "; ".join(names[:-1]) + f"; and {names[-1]}"
        lead = f"There's a channel called exactly {best['name']}. " if exact and len(found) > 1 else ""
        return lead + f"On Twitch I found: {listed}."

    def _fresh_stories(self, lists: list[list]) -> list[dict]:
        """Stories from several outlets: untold ones only, taking turns between outlets, the
        same story from two outlets once."""
        per = [[r for r in items if r.get("url") not in self._read_urls and _is_story(r)] for items in lists]
        mixed = []
        while any(per):
            for items in per:
                if items:
                    mixed.append(items.pop(0))
        kept, seen = [], []
        for r in mixed:
            words = set(sources.keywords(r["title"]))
            if any(len(words & s) >= max(3, min(len(words), len(s)) // 3) for s in seen):
                continue
            seen.append(words)
            kept.append(r)
        return kept

    async def _free_news(self, query: str, label: str, count: int, wider: bool = False) -> str | None:
        """A roundup from NYT Top Stories and The Guardian, or None (then Tavily)."""
        general, us = label in ("", "world"), label.lower() in _US_LABELS
        days = 7 if wider else 2
        try:
            if general:
                lists = await asyncio.wait_for(asyncio.gather(
                    sources.nyt_top("world" if label == "world" else "home"),
                    sources.guardian(section="world", days=days, n=12)), timeout=15)
            elif us:
                political = label.lower() in ("political", "politics", "election", "congress", "us political",
                                              "national political", "white house", "supreme court")
                lists = await asyncio.wait_for(asyncio.gather(
                    sources.nyt_top("politics" if political else "us"),
                    sources.guardian(section="us-news", days=days, n=12)), timeout=15)
            else:  # "news about salmon farming": The Guardian's search, stories that are really about it
                topic = re.sub(r"\s*news$", "", query, flags=re.I).strip()
                words = sources.keywords(topic)
                found = await asyncio.wait_for(sources.guardian(topic, n=15, days=10 if wider else 4), timeout=10)
                lists = [[r for r in found if words and sum(w in (r["title"] + " " + r["content"][:400]).lower()
                                                            for w in words) >= max(1, len(words) // 2)]]
        except Exception as e:
            log.info("free news failed: %s", e)
            return None
        kept = self._fresh_stories(lists)
        log.info("free news %r (%s): %d new stories from %s", query, label or "general", len(kept),
                 [len(x) for x in lists])
        if len(kept) < 3:
            return None
        self._breaking, self._news_q = False, (query, label)
        self._results, self._cursor, self._news = kept, 0, True
        topic = "" if general else f" on {'the US' if us and label.lower() in ('us', 'u.s.') else _LABEL_SAID.get(label.lower(), label)}"
        return self._read_page(0, max(count, NEWS_COUNT), f"Here's what's in the news{topic}.")

    async def _popular_news(self, count: int) -> str:
        try:
            found = await asyncio.wait_for(sources.nyt_popular(), timeout=12)
        except Exception:
            found = []
        kept = self._fresh_stories([found])
        if not kept:
            self._verbatim = True
            return ("That's everything on the most-read list." if found
                    else "I couldn't get the most-read list just now.")
        self._breaking, self._news_q = False, ("most popular", "popular")
        self._results, self._cursor, self._news = kept, 0, True
        return self._read_page(0, max(count, NEWS_COUNT), "Here's what people are reading most at The New York Times.")

    async def _wa_news(self, label: str, count: int, wider: bool = False) -> str:
        """Local, state or PC hardware headlines from free feeds (sources.py), as a roundup."""
        state = label == sources.STATE_LABEL
        where = sources.STATE or "the state"
        self._breaking = bool(_BREAKING.search(self._user_text or ""))
        self._news_q = ({"local": "local news", "hardware": "PC hardware news", "tech": "tech news",
                         "design": "design news", **sources.TOPIC_QUERY}.get(label, f"{sources.STATE_LABEL} news"), label)
        # magazines and blogs post less often than newspapers: look back further
        slow = label in ("design", *sources.TOPIC_FEED_SETS)
        hours = 72 if wider else BREAKING_HOURS if self._breaking else 36
        if slow:
            days = sources.TOPIC_DAYS.get(label, 30)
            hours = 24 * (days * 3 if wider else days)
        found = [r for r in await sources.feed_news(label, hours=hours) if r["url"] not in self._read_urls]
        kept, seen = [], []
        for r in found:  # the same story from three stations -> once
            words = set(sources.keywords(r["title"]))
            if any(len(words & s) >= max(3, min(len(words), len(s)) // 3) for s in seen):
                continue
            seen.append(words)
            kept.append(r)
        log.info("%s news: %d new stories", label, len(kept))
        if not kept:
            return f"That's all the {label} news I have right now; nothing new since I last checked."
        self._results, self._cursor, self._news = kept, 0, True
        if label in ("hardware", "tech", "design", *sources.TOPIC_FEED_SETS):
            intro = {"hardware": "Here's the latest in PC hardware.", "tech": "Here's the latest in tech.",
                     "design": "Here's what's new in digital art and design.",
                     "gardening": "Here's what's new in gardening.", "recipes": "Here are some fresh recipes.",
                     "books": "Here's what's new in books.", "movies": "Here's what's new in movies and TV."}[label]
        elif self._breaking:
            intro = f"Here's the latest from around {where}." if state else "Here's the latest around here."
        else:
            intro = f"Here's what's in the news around {where}." if state else "Here's what's happening around here."
        return self._read_page(0, max(count, NEWS_COUNT), intro)

    async def _news_search(self, query: str, label: str, count: int, summarize: bool = False,
                           wider: bool = False) -> str:
        """Today's headlines, read by code with their source (the sources' own words).
        Asked to summarize, Tavily's summary of them is spoken instead (only if its
        numbers are in the pages), then "Want the headlines?"."""
        if label in sources.FEED_SETS:  # local / state / hardware: free feeds, no Tavily credits
            return await self._wa_news(label, count, wider)
        if label in ("local", sources.STATE_LABEL):  # asked, but no feeds in personal.json
            self._verbatim = True
            return (f"I don't have any {'local' if label == 'local' else 'state'} news feeds set up yet. "
                    "You can add them in personal.json.")
        if label == "popular":  # "What are people reading?": NYT Most Popular
            return await self._popular_news(count)
        if not summarize and not _BREAKING.search(self._user_text or ""):
            # NYT Top Stories and The Guardian first (the user's keys, Nov 10); Tavily only if
            # they have fewer than 3 new stories (roundups were the biggest credit spender)
            if (free := await self._free_news(query, label, count, wider)) is not None:
                return free
        if _tavily_out():
            self._verbatim = True
            return ("I've used up this month's web searches, so world news will have to wait. "
                    + ("Local and " + sources.STATE + " news still work: just ask." if sources.STATE and "local" in sources.FEED_SETS
                       else "Local news still works: just ask." if "local" in sources.FEED_SETS else "Sorry."))
        global _tavily
        if _tavily is None:
            _tavily = AsyncTavilyClient(api_key=os.getenv("TAVILY_API_KEY"))
        results, span, answer = [], "day", None
        general = label in ("", "world")
        us = label.lower() in _US_LABELS
        breaking = bool(_BREAKING.search(self._user_text or ""))
        self._breaking, self._news_q = breaking, (query, label)
        # major outlets first (preferred, not required): world -> NEWS_SITES, US/politics ->
        # US_NEWS_SITES, any other topic -> both, like the top of a news search
        sites = (NEWS_SITES + US_NEWS_SITES if breaking or not (general or us)  # breaking: both lists
                 else NEWS_SITES if general else US_NEWS_SITES)
        spans = ([("hours", BREAKING_HOURS)] if breaking else []) + [("day", None), ("week", None)]
        if wider:
            spans = [("week", None)]
        extra = {"include_answer": "advanced", "search_depth": "advanced"} if summarize else {}
        if breaking and general:
            query = "breaking news"  # "world news" over 6 hours brought small sites and digests
        extra_task = None
        if breaking:  # NYT and Guardian stories from the last few hours join Tavily's (free)
            extra_task = asyncio.create_task(asyncio.gather(
                sources.nyt_top("us" if us else "home"),
                sources.guardian(section="us-news" if us else "world" if general else "", days=1, n=12,
                                 q="" if (general or us) else re.sub(r"\s*news$", "", query), newest=True),
                return_exceptions=True))
        try:
            best = ([], "day", None)
            for span, hours in spans:  # a quiet topic may have nothing recent
                when_opts = {"max_age_hours": hours} if span == "hours" else {"time_range": span}
                # major outlets only first; if they have under 3 stories, prefer them over the rest
                for mode in ("restrict", "prefer"):
                    result = await asyncio.wait_for(_tavily_search(
                        query=query, topic="news", max_results=FETCH_N, include_domains=sites,
                        include_domains_mode=mode, **when_opts, **extra), timeout=10)
                    found = [r for r in result.get("results", []) if _is_story(r)
                             and r.get("url", "") not in self._read_urls]  # nothing already told
                    if len(found) > len(best[0]):  # keep the best try, not just the last
                        best = (found, span, result.get("answer"))
                    if len(found) >= 3:
                        break
                if len(best[0]) >= 3:
                    break
            results, span, answer = best
        except Exception as e:
            if extra_task:
                extra_task.cancel()
            return f"Search failed: {e}"
        if extra_task:
            from datetime import timezone
            cutoff = datetime.now(timezone.utc) - timedelta(hours=BREAKING_HOURS)
            try:
                extra = await asyncio.wait_for(extra_task, timeout=10)
            except Exception:
                extra = []
            have = {r.get("url") for r in results}
            for items in extra:
                if isinstance(items, list):
                    results += [r for r in items if r.get("url") not in have and r.get("url") not in self._read_urls
                                and _is_story(r) and (_published(r) or cutoff) > cutoff]
            log.info("breaking: %d stories with NYT/Guardian added", len(results))
        log.info("news search %r (%s): %d new results", query, span, len(results))
        if not results:
            return "That's all the news I have right now; nothing new since I last checked."
        # newest first for breaking news; then one story per site first, so the first
        # few come from different outlets; same headline twice -> once
        if breaking:
            from datetime import timezone
            oldest = datetime(1970, 1, 1, tzinfo=timezone.utc)
            results.sort(key=lambda r: _published(r) or oldest, reverse=True)
        seen, titles, first, rest = set(), set(), [], []
        for r in results:
            key = re.sub(r"\W+", " ", _news_line(r).lower())[:60]
            if key in titles:
                continue
            titles.add(key)
            site = _site(r.get("url", ""))
            (rest if site in seen else first).append(r)
            seen.add(site)
        self._results, self._cursor, self._news = first + rest, 0, True
        if summarize:
            spoken = _short_answer(answer)
            if spoken and _backed_by(spoken, results):
                self._verbatim = True  # "Yes" next reads the headlines from the start
                log.info("news summary (Tavily): %s", spoken)
                return f"{spoken} Want the headlines?"
            log.info("news summary not usable; reading headlines instead")
        topic = "" if general else f" on {'the US' if us and label.lower() in ('us', 'u.s.') else _LABEL_SAID.get(label.lower(), label)}"
        intro = f"Here's the latest{topic}." if breaking else f"Here's what's in the news{topic}."
        return self._read_page(0, max(count, NEWS_COUNT), intro)

    async def _guardian_answer(self, q: str, ask: str) -> str | None:
        """A story question answered from The Guardian's own reporting (free): the sentence
        that says most about what the user asked, if it really does. None -> Tavily."""
        story_words = set(sources.keywords(re.sub(re.escape(ask), " ", q, flags=re.I)))
        ask_words = [w for w in sources.keywords(ask) if w not in story_words and len(w) > 3 and w not in
                     ("othos", "actually", "really", "story", "news", "statement", "said", "says", "tell", "think",
                      "happen", "happened", "about", "there", "they", "them", "this", "that", "does", "were")]
        if not ask_words:
            return None
        # The Guardian's search wants every word: the story's key words only (names first)
        headline = re.sub(re.escape(ask), " ", q, flags=re.I)
        names = [w.lower() for w in re.findall(r"\b[A-Z][a-z]{2,}\b", headline) if w.lower() in story_words]
        key = list(dict.fromkeys(names + [w for w in sources.keywords(headline) if len(w) > 4]))[:3]
        try:
            arts = await asyncio.wait_for(sources.guardian(" ".join(key), n=6, days=10), timeout=10)
        except Exception:
            return None
        best, best_score = None, 0
        for a in arts:
            head = f"{a.get('title', '')} {a.get('content', '')[:300]}".lower()
            if sum(w in head for w in story_words) < min(2, len(story_words)):
                continue  # this article isn't about the story

            sentences = re.split(r"(?<=[.!?])\s+(?=[A-Z\"'])", a.get("content", ""))
            for i, s in enumerate(sentences):
                low = s.lower()
                ask_hits = sum(any(t.startswith(w[:5]) for t in re.findall(r"[a-z0-9'-]+", low)) for w in ask_words)
                topic_hits = sum(w in low for w in story_words)
                score = ask_hits * 2 + topic_hits
                if ask_hits >= min(2, len(ask_words)) and ask_words and score > best_score:
                    best, best_score = (a, " ".join(sentences[i:i + 2])), score
        if not best:
            log.info("story answer: nothing in The Guardian for %r", ask)
            return None
        a, text = best
        spoken = _short_answer(text, 55, 2)
        log.info("story answer (The Guardian): %s", spoken)
        return f"{spoken} That's going by The Guardian."

    async def _story_answer(self, q: str, ask: str = "") -> str:
        """A question about one story: The Guardian's reporting first (free), then Tavily news
        search (deeper, past week), its written answer spoken only if its numbers are in the
        pages. The roundup stays as it was."""
        if ask and (said := await self._guardian_answer(q, ask)):
            return said
        global _tavily
        if _tavily is None:
            _tavily = AsyncTavilyClient(api_key=os.getenv("TAVILY_API_KEY"))
        try:
            r = await asyncio.wait_for(_tavily_search(
                query=q, topic="news", time_range="week", search_depth="advanced", include_answer="advanced",
                max_results=8, include_domains=NEWS_SITES + US_NEWS_SITES + list(sources.OUTLETS)[:10],
                include_domains_mode="prefer"), timeout=12)
        except Exception as e:
            log.warning("story search failed: %s", e)
            return "Sorry, I couldn't reach the news just now."
        results = r.get("results", [])
        spoken = _short_answer(r.get("answer"))
        if spoken and results and _backed_by(spoken, results):
            names = list(dict.fromkeys(_outlet(x) for x in results[:3]))
            log.info("story answer (Tavily): %s", spoken)
            return f"{spoken} That's going by {names[0]}" + (f" and {names[1]}." if len(names) > 1 else ".")
        story = self._story or {}
        log.info("story answer: no sourced answer for %r", q)
        return ("I couldn't find that detail in the reporting. "
                f"What {_outlet(story) if story else 'they'} said was: {_news_line(story)}." if story
                else "I couldn't find that detail in the reporting.")

    async def _news_followup(self, text: str) -> str | None:
        """'Tell me more about the fridge hacking', 'Where's that from?', 'Any other news?'
        after a roundup: answered from the stories found, without a new search. None =
        not a follow-up (or no matching story): the turn goes on as usual."""
        told = [r for r in self._results if r.get("url", "") in self._read_urls] or self._results
        if _ASKS_SOURCE.search(text):
            rest = _ASKS_SOURCE.sub(" ", text)
            story = _match_story(rest, told) or self._story
            if story is not None:
                self._story = story
                log.info("news follow-up: source of %r", _news_line(story))
                return f"That one's from {_outlet(story)}."
            names = list(dict.fromkeys(_outlet(r) for r in told))
            listed = names[0] if len(names) == 1 else ", ".join(names[:-1]) + f" and {names[-1]}"
            log.info("news follow-up: all sources")
            return f"Those came from {listed}."
        if m := _MORE_ON.search(text):
            story = _match_story(m.group("topic"), told)
            if story is not None:
                self._story = story
                # drop writer bios ("Alex Sundby is a senior editor at CBSNews.com...")
                body = " ".join(s for s in re.split(r"(?<=[.!?])\s+", _clean_text(story.get("content", "")))
                                if not _AUTHOR_BIO.search(s))
                detail = _short_answer(body) or _news_line(story)
                log.info("news follow-up: more on %r", _news_line(story))
                return f"{detail} That's from {_outlet(story)}. Want me to look for more on it?"
            return None
        # A specific question about one story ("Did McConnell give that statement himself, or
        # was it written?" got "I don't know" twice, 12:45 PM call): search that story plus
        # the user's question; Tavily's sourced answer is spoken (code starts the search)
        # ...but only when the user is asking about a story: it points back ("that story", "he") or
        # shares words with a headline. "What's the NVIDIA stock price?" after the roundup was
        # searched as the Iran story plus the user's question (10:36 AM call, Nov 10)
        headlines = [{"title": r.get("title", ""), "url": r.get("url", "")} for r in told]
        points_back = bool(re.search(r"\b(?:that|this|the) (?:story|one|article|report|news)\b|"
                                     r"\b(?:he|she|they|his|her|their|them|it)\b", text, re.I))
        by_title = _match_story(text, headlines, min_score=2)
        if (_QUESTION.search(text) or re.match(r"^\W*(?:did|does|do|is|was|were|are|has|have|will|can)\b", text, re.I)) \
                and not _PRICE_ASK.search(text) \
                and (by_title is not None or points_back) \
                and (story := (next((r for r in told if r.get("url") == by_title["url"]), None) if by_title
                               else _match_story(text, told, min_score=2))) is not None:
            self._story = story
            topic = " ".join(_news_line(story).split()[:12])
            ask = re.sub(r"\b(?:othos|actually|really|please|can you tell me|do you know)\b", " ", text, flags=re.I)
            q = re.sub(r"\s+", " ", f"{topic} {ask}").strip(" ?.,!")
            log.info("news follow-up: question about %r -> search %r", _news_line(story), q)
            self._followup_query = q
            return None  # llm_node says a lead-in, then _story_answer searches
        if _MORE_NEWS.search(text) and self._news_q[0]:
            if self._cursor < len(self._results):
                out = self._read_page(self._cursor, NEWS_COUNT, "Here's more.")
            else:  # everything found was told: search again over a wider window, skipping those
                out = await self._news_search(*self._news_q, NEWS_COUNT, wider=True)
            self._verbatim = False  # spoken here, not as a tool result
            log.info("news follow-up: more news")
            return out
        return None

    @function_tool()
    async def more_results(self, context: RunContext, count: _Count = 4) -> str:
        """Read the next results from the last search.

        Args:
            count: Results to read, default 4.
        """
        if not self._results:
            return "There is no search to continue. Ask what to search for."
        if self._cursor >= len(self._results):
            return "That was every result I have. Offer to search again with different words."
        count = NEWS_COUNT if self._news else max(1, min(_to_int(count, 4), MAX_PAGE))
        if self._news and self._cursor > 0 and len(self._results) - self._cursor < 3 and self._news_q[0]:
            # "Let's keep going" read just one more story (10:35 AM call): when fewer than 3
            # are left, look further back for more (stories already told are skipped)
            log.info("news: only %d left; searching wider", len(self._results) - self._cursor)
            before, left = self._results, self._results[self._cursor:]
            out = await self._news_search(*self._news_q, NEWS_COUNT, wider=True)
            if self._news and self._results and self._results is not before:  # found new stories
                urls = {r.get("url") for r in self._results}
                self._results = [r for r in left if r.get("url") not in urls] + self._results
                return self._read_page(0, NEWS_COUNT, "Here's more.")
            if left:  # nothing new further back: read what's left
                return self._read_page(self._cursor, count, "Here's the rest.")
            return out
        intro = "Here are the headlines." if self._cursor == 0 else "Here's more."  # after a news summary
        return self._read_page(self._cursor, count, intro)

    # ---- AI-only Opera ------------------------------------------------------
    @function_tool()
    async def read_in_ai_browser(self, context: RunContext, url: str) -> str:
        """Open a web page in the AI browser (Opera) and read what is on it. Only when the user asks for that browser.

        Args:
            url: The web address to open.
        """
        if self._guest or turnguard.blocks("ai_browser", self._user_text, guest=bool(self._guest)):
            return "I can't do that right now."
        url = _ai_browser_url(self._user_text) or url   # the user's own words win over what the model wrote
        try:
            text = await opera_browser.read_page(url)
        except opera_browser.OperaBrowserError as e:
            log.info("AI browser failed: %s", e)
            return str(e)
        log.info("AI browser read %d characters", len(text))
        return text[:3000] or "The page had no text on it."

    # ---- camera -----------------------------------------------------------
    @function_tool()
    async def look(self, context: RunContext, question: str = "") -> str:
        """Look through the user's camera and say what is there.

        Args:
            question: What the user asked about what they're showing.
        """
        if self._looking:
            return "I'm still looking at the last one."
        text = question or self._user_text
        # a follow-up just after a look is answered from the same picture
        pic = self._recent_pic() if (_LOOK_FOLLOWUP.search(text) and not _LOOK_AGAIN.search(text)) else ""
        pub = None if pic else _camera_publication()
        if not pic and pub is None:
            return "The camera is off. Ask the user to turn it on with the camera button."
        self._looking = True
        try:
            t0 = time.monotonic()
            if not pic:
                frame = await _grab_frame(pub)
                if frame is None:
                    log.warning("look: no picture from the camera within 5 s")
                    return "I couldn't get a picture from the camera. Check that it's on and try again."
                # kept in memory only, for follow-ups for LOOK_MEMORY_S (never written to disk)
                pic = base64.b64encode(encode_image(frame, EncodeOptions(
                    format="JPEG", quality=85,
                    resize_options=ResizeOptions(width=768, height=768, strategy="scale_aspect_fit")))).decode()
                del frame
                self._last_pic = (pic, time.monotonic())
                reused = False
            else:
                reused = True
            t1 = time.monotonic()
            prompt = _vision_prompt(text)
            if reused and prompt == _GENERIC_LOOK:
                prompt = _DETAIL_PROMPT  # "Do you notice anything else?"

            async def ask(p: str) -> str:
                if llm_server.others_enabled():
                    # the camera model on its own llama-server (Dec 18): started now if it isn't running; it leaves
                    # memory by itself after a few idle minutes
                    if not await asyncio.to_thread(llm_server.other_running, "vision"):
                        await asyncio.to_thread(llm_server.other_start, "vision", "", 90.0)
                    r = await llm_server._http().post(f"{llm_server.other_root('vision')}/v1/chat/completions",
                                                      timeout=90, json=llm_server.vision_body(p, pic))
                    r.raise_for_status()
                    return llm_server.vision_text(r.json())
                async with httpx.AsyncClient() as client:
                    r = await client.post(f"{_OLLAMA_ROOT}/api/generate", timeout=90, json={
                        "model": VISION_MODEL, "prompt": p, "stream": False, "images": [pic],
                        "keep_alive": VISION_KEEP_ALIVE,
                        "options": {"num_predict": 80, "temperature": 0},
                    })
                    r.raise_for_status()
                    return r.json().get("response", "")

            try:
                raw = await ask(prompt)
                held = ""
                if prompt == _HELD_PROMPT:  # "Am I holding anything?"
                    held, raw = _held_from(raw), ""
                elif prompt in (_GENERIC_LOOK, _DETAIL_PROMPT) and not re.search(r"\bholding\b", raw, re.I):
                    # the short description left out what the user held up; Moondream has
                    # read the picture already, so this costs a few seconds
                    held = _held_from(await ask(_HELD_PROMPT))
                answer = _spoken_vision(raw, held)
                if prompt == _HELD_PROMPT and not answer:
                    answer = "It doesn't look like you're holding anything."
            except Exception as e:
                log.warning("look: vision model failed: %s", e)
                return "My eyes aren't working right now; the vision model didn't answer."
            t3 = time.monotonic()
            log.info("look took %.1f s (%s, vision model %.1f s) for %r: %s",
                     t3 - t0, "same picture" if reused else f"new picture {t1 - t0:.1f} s",
                     t3 - t1, prompt, answer)
            # spoken as-is either way: given an empty result, the language model
            # told the user it can't see at all
            self._verbatim = True
            if answer:
                self._last_look = (answer, time.monotonic())
            return answer or "I looked, but I couldn't make out anything clearly. Try asking again."
        finally:
            self._looking = False

    # ---- notes ------------------------------------------------------------
    @function_tool()
    async def save_note(self, context: RunContext, text: str, tags: str = "") -> str:
        """Save something the user asked you to remember. Never passwords or card numbers.

        Args:
            text: The note, in the user's words.
            tags: Optional keywords.
        """
        if turnguard.blocks("save_tool", guest=bool(self._guest)):
            # notes are the owner's (guest mode: an extra layer, not proof of who is speaking)
            log.info("note not saved: guest mode is on")
            return "Not saved: notes are only for the owner. Say so briefly."
        if _secret_in(text) or _secret_in(tags):
            log.info("note not saved: it looked like a secret")     # never the words
            return ("Not saved: it looked like a password, PIN, card, bank or social security number, and those are "
                    "never kept in notes. Say so briefly, without repeating it.")
        if turnguard.blocks("save_tool", f"{text} {tags}", self._user_text):
            # the model can call this tool by itself, with the words changed: the user's own words count too
            log.info("note not saved: self-harm")                   # never the words
            return "Not saved. Don't mention notes or saving; answer the user kindly."
        now = datetime.now()
        text = _resolve_dates(text.strip(), now)
        stem = f"{now:%Y-%m-%d-%H%M%S}-{_slug(text)}"
        path, n = NOTES_DIR / f"{stem}.md", 1
        while path.exists():      # the same second and the same opening words: never replace a note
            n += 1
            path = NOTES_DIR / f"{stem}-{n}.md"
        self._last_note = path
        path.write_text(
            f"---\ndate: {now:%Y-%m-%d %H:%M} ({now:%A})\ntags: {_clean_tags(tags)}\n---\n{text}\n",
            encoding="utf-8",
        )
        # embed now, before the reply is spoken (~40 ms); if it fails, the
        # backfill at the next worker start or the next notes search catches it
        if n := _read_note(path):
            doc = _note_doc(n)
            t = time.perf_counter()
            if vecs := await _embed_async([doc]):
                _store_vectors({path.name: {"key": _doc_key(doc), "v": vecs[0]}})
                log.info("note embedded in %.0f ms", (time.perf_counter() - t) * 1000)
        return f"Saved. Read it back to the user: {text}"

    @function_tool()
    async def search_notes(self, context: RunContext, query: str, limit: int = 5) -> str:
        """Find things the user told you before: their appointments, plans, people.

        Args:
            query: A few keywords.
            limit: Max notes, default 5.
        """
        if turnguard.blocks("notes_read", guest=bool(self._guest)):
            # the owner's notes are never read out with a guest in the room
            log.info("notes not searched: guest mode is on")
            return "Not searched: notes are only for the owner. Say so briefly."
        limit = max(1, min(int(limit or 5), 8))
        if re.search(r"\b(?:saved?|search(?:ed|es)?|looked up)\b", self._user_text or "", re.I) and library.available():
            # "What did I save about broadforks?": searches saved for later (Decision 2) are library pages
            try:
                hits = await asyncio.wait_for(asyncio.to_thread(library.search, query, "saved-searches", 2), timeout=4)
            except Exception as e:
                log.info("saved-search lookup failed: %s", type(e).__name__)
                hits = []
            if hits:
                log.info("notes search: %d saved search(es) found", len(hits))
                return "\n".join(f"[saved search, {h['fetched']}] {h['title']}: {_clean_text(h['text'])[:500]}"
                                 for h in hits) + "\nSay these came from a search the user saved, and when."
        user_name = {w.lower() for w in re.findall(r"address the user as (\w+)", load_profile(), re.I)}
        if _user_name():
            user_name.add(_user_name().lower())
        words = set()
        for w in re.findall(r"[a-z0-9]+(?:'[a-z]+)?", query.lower()):
            w = re.sub(r"'s$", "", w)
            if len(w) > 2 and w not in _FILLER and w not in user_name:
                words.add(w)
                words.update(_SYNONYMS.get(w, []))

        notes = [(p.name, n) for p in NOTES_DIR.glob("*.md") if (n := _read_note(p))]
        if not notes:
            return "No notes saved yet."
        keyword = {}
        for name, n in notes:
            hay = f"{n['text']} {n['tags']}".lower()
            score = sum(len(re.findall(rf"\b{re.escape(w)}", hay)) for w in words)
            if score:
                keyword[name] = score
        meaning = await self._note_meanings(query, notes)
        # Blend: a note counts if its words match or its meaning is close enough.
        # Keyword hits are scaled 0-1 against the best one, then averaged with
        # how close the meaning is.
        top_kw = max(keyword.values(), default=0)
        close = {name for name, s in meaning.items() if s >= SEM_MIN}
        ranked = sorted(meaning.values(), reverse=True) + [0.0, 0.0]
        scored = []
        for name, n in notes:
            kw = keyword.get(name, 0) / top_kw if top_kw else 0.0
            sem = meaning.get(name, 0.0)
            if kw or name in close:
                scored.append((0.5 * kw + 0.5 * sem, name, n))
        scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
        log.info("notes search: %d keyword hit(s), %d by meaning (best %.2f, next %.2f), %d returned",
                 len(keyword), len(close), ranked[0], ranked[1], min(len(scored), limit))

        def fmt(n):
            gone = (d := notes_intent.note_date(n["text"], n["saved"])) is not None and d < datetime.now().date()
            return f"[{_when_saved(n['saved'])}] {n['text'][:300]}{' (that date has passed)' if gone else ''}"

        if scored:
            return "\n".join(fmt(n) for _, _, n in scored[:limit])
        # Borderline: one note stands out by meaning but not strongly. Scores
        # can't tell "backup power" -> generator (0.52) from "car insurance" ->
        # generator (0.52), and the 3B model judged it wrongly half the time (or
        # made details up), so code reads the note out and the user decides.
        if ranked[0] >= SEM_FLOOR and ranked[0] - ranked[1] >= SEM_MARGIN:
            best = next(n for name, n in notes if meaning.get(name) == ranked[0])
            log.info("notes search: closest note read out (%.2f)", ranked[0])
            self._verbatim = True
            text = best["text"].strip().rstrip(".") + "."
            return (f"I don't have a note that says that exactly. The closest one, "
                    f"{_when_saved(best['saved'])}, says: {text}")
        # Nothing matched the words: hand back the latest notes so the model
        # can still answer questions like "what's on Sunday?"
        recent = sorted(notes, key=lambda t: t[0], reverse=True)[:limit]
        return ("No note uses those words. The most recent notes are below; "
                "answer from them if they fit, otherwise say nothing was saved.\n"
                + "\n".join(fmt(n) for _, n in recent))

    async def _note_meanings(self, query: str, notes: list) -> dict:
        """{note file name: closeness 0-1} between the question and each note, or
        {} if the embedding model can't be reached. Uses the user's own words
        (fuller than the model's keywords), with "tomorrow" etc. pinned to dates
        the same way notes are, so "my schedule tomorrow" meets the right day."""
        question = _resolve_dates(self._user_text or query, datetime.now())
        vectors = _load_vectors()
        missing = _missing_vectors(notes, vectors)[:16]  # normally none
        t = time.perf_counter()
        vecs = await _embed_async([f"search_query: {question}"] + [doc for _, doc, _ in missing])
        if not vecs:
            return {}
        if missing:
            new = {name: {"key": key, "v": v} for (name, _, key), v in zip(missing, vecs[1:])}
            _store_vectors(new)
            vectors.update(new)
        qv = vecs[0]
        out = {}
        for name, n in notes:
            rec = vectors.get(name)
            if rec and rec.get("key") == _doc_key(_note_doc(n)):
                out[name] = _cosine(qv, rec["v"])
        log.info("notes meaning search took %.0f ms (%d notes)", (time.perf_counter() - t) * 1000, len(out))
        return out


# ---------------------------------------------------------------- server setup
# Fixed health-check port (dev mode otherwise picks a random one) so the
# Claude app's run panel can tell when the agent is up: http://127.0.0.1:8081
# num_idle_processes=1 keeps one agent process loaded and ready, so a new call
# does not have to start one from scratch (dev mode otherwise keeps none).
server = AgentServer(
    port=int(os.getenv("AGENT_HTTP_PORT", "8081")),
    num_idle_processes=1,
    # One person, one call: the worker's "too busy" check (it turns a call away when the processor is 70%+ busy)
    # only ever sent the user's call away (Nov 20, 7:42: three tries, "no servers available", PC at 65-84% right after
    # The Smithy loaded its model). The load is always reported as 0, so a call is never declined for it.
    load_fnc=lambda: 0.0,
    # starting a call's process took 8.2 s of the default 10 s on a busy PC, and failed at 7:18 ("error initializing
    # process"): give it a minute
    initialize_process_timeout=60.0,
)


def prewarm(proc: JobProcess):
    # Runs once when the worker starts, before any session
    proc.userdata["vad"] = silero.VAD.load()
    atexit.register(opera_browser.shutdown)   # the AI Opera, if this process started one, never outlives the call
    # Each call runs in its own process; make the search client here, before the
    # call, so the first search doesn't spend ~0.7 s setting it up
    global _tavily, _embed_client
    try:
        _tavily = AsyncTavilyClient(api_key=os.getenv("TAVILY_API_KEY"))
    except Exception as e:
        log.warning("search client not ready at start: %s", e)
    _embed_client = httpx.AsyncClient()  # for notes meaning search, same reason
    _ssl_context()  # the certificate list, read once (see _llm_client)
    _env_note = env_audit.warning(BASE_DIR / ".env")   # names of keys still in plain text in .env; never a value
    if _env_note:
        log.warning(_env_note)
    # load llama + the embedding model and embed any new notes, in the
    # background so a call can start straight away
    threading.Thread(target=_warm_models, name="warm-models", daemon=True).start()


server.setup_fnc = prewarm


# ---------------------------------------------------------------- the model connection
# Building a web client reads the whole certificate list, about 2.5 s of CPU on this
# laptop, and it blocked every call's start (Nov 12 call: the loop froze 3.2 s, speech
# detection fell 4 s behind during the greeting). The list is read once in prewarm and
# shared; each call still gets its own client, on its own event loop.
def _ssl_context() -> ssl.SSLContext:
    return sources.ssl_context()  # one shared list for the model and the free sources


def _llm_client(ollama: bool = False, base: str = ""):
    """The conversation's client: llama-server when voice-llm.json says so, else Ollama. ollama=True: always Ollama
    (gaming mode's model, when "other_models" is "ollama"). base: another server's address (gaming mode's own
    llama-server)."""
    import openai as openai_sdk
    ollama_url = base or os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    # the same settings LiveKit's plugin uses for its own client
    return openai_sdk.AsyncClient(
        api_key="ollama",
        base_url=ollama_url if base or ollama or not llm_server.enabled() else llm_server.root() + "/v1",
        max_retries=0,
        http_client=httpx.AsyncClient(
            verify=_ssl_context(),
            timeout=httpx.Timeout(connect=15.0, read=5.0, write=5.0, pool=5.0),
            follow_redirects=True,
            limits=httpx.Limits(max_connections=50, max_keepalive_connections=50, keepalive_expiry=120),
        ),
    )


# ---------------------------------------------------------------- speech
# OTHOS_SPEECH in .env: "cloud" (default) = Deepgram hears, Rime speaks (as always);
# "local" = an OpenAI-compatible speech-to-text server on this computer (Speaches /
# faster-whisper) and Kokoro-FastAPI for the voice, so no audio leaves the computer.
# Local speech needs a graphics card to be quick; it hasn't been tested on a CPU laptop.
SPEECH = os.getenv("OTHOS_SPEECH", "cloud").strip().lower()


def _make_stt():
    if SPEECH == "local":
        return openai.STT(
            model=os.getenv("LOCAL_STT_MODEL", "Systran/faster-whisper-small.en"),
            base_url=os.getenv("LOCAL_STT_URL", "http://127.0.0.1:8000/v1"),
            api_key=os.getenv("LOCAL_STT_KEY", "local"),
            language="en",
            # the place names it should listen for (Whisper takes them as a hint)
            prompt=", ".join([ASSISTANT, *personal.keyterms()]),
            use_realtime=False,
        )
    return deepgram.STT(
        mip_opt_out=os.getenv("DEEPGRAM_MIP_OPT_OUT", "true").lower() == "true",
        # names it kept mishearing ("Otis" for Othos, the town); Deepgram already
        # hears them in the user's voice, so listing them shares nothing new
        keyterm=[ASSISTANT, *personal.keyterms()],  # its name, and place names from personal.json
    )


def _make_tts():
    if SPEECH == "local":
        return openai.TTS(
            model=os.getenv("LOCAL_TTS_MODEL", "kokoro"),
            voice=os.getenv("LOCAL_TTS_VOICE", "af_heart"),
            base_url=os.getenv("LOCAL_TTS_URL", "http://127.0.0.1:8880/v1"),
            api_key=os.getenv("LOCAL_TTS_KEY", "local"),
        )
    return rime.TTS(
        model=os.getenv("RIME_MODEL", "coda"),
        speaker=os.getenv("RIME_SPEAKER", "holloway"),
    )


# "Calls come first" (Nov 21, The Smithy and Othos main, the user's OK): while a call is on, this file holds a fresh
# timestamp; the workers hold their heavy local steps (a Sandbox run, checks, this PC's model) at step boundaries until
# it's gone. The 10:56 call wrote at 0.7-4.5 tokens a second during a Sandbox run, against 5-6 with the workers idle.
# A file older than CALL_ON_STALE_S counts as no call, so a crashed agent never holds the workers for long.
CALL_ON_FILE = BASE_DIR / "state" / "call-on.json"
CALL_ON_BEAT_S = 10
CALL_ON_STALE_S = 60   # (read by worker_shared.call_on; kept here so both sides agree)
CALL_ON_RETRY_S = 1.5  # a worker reading the file holds it for milliseconds; Windows won't replace or delete it then
_call_on_lock = threading.Lock()        # LiveKit runs calls as threads of one process on Windows
_calls_on: set["_CallOn"] = set()       # this process's calls that haven't ended


class _CallOn:
    """One call's hold on the flag. Writes and the clear take turns, so a write can't land after the hang-up, and the
    flag comes off only when this process's last call ends (another process's flag is left alone)."""

    def __init__(self):
        self._beat: asyncio.Task | None = None
        with _call_on_lock:
            _calls_on.add(self)

    def write(self) -> bool:
        with _call_on_lock:
            if self not in _calls_on:
                return False                # already hung up
            # whole or not at all: a reader never sees half a file (tried again while a worker holds it open)
            write_atomic(CALL_ON_FILE, json.dumps({"ts": time.time(), "pid": os.getpid(), "stale_after_s": CALL_ON_STALE_S}))
        return True

    def clear(self) -> None:
        with _call_on_lock:
            _calls_on.discard(self)
            if _calls_on:
                return                      # another call in this process is still on
            try:
                if json.loads(CALL_ON_FILE.read_text(encoding="utf-8")).get("pid") != os.getpid():
                    return
            except FileNotFoundError:
                return
            except (OSError, ValueError) as e:
                log.info("call-on flag unreadable at hang-up: %s", type(e).__name__)
            try:
                _while_held_open(lambda: CALL_ON_FILE.unlink(missing_ok=True))
            except OSError:
                # a reader is keeping it open: it can still be written, and ts 0 reads as "no call"
                try:
                    CALL_ON_FILE.write_text(json.dumps({"ts": 0, "pid": os.getpid()}), encoding="utf-8")
                except OSError as e:
                    log.warning("call-on flag not cleared (it goes stale in %d s): %s", CALL_ON_STALE_S, type(e).__name__)
                    return
            log.info("call-on flag cleared")

    async def _run(self) -> None:
        first = True
        while True:
            try:
                if not await asyncio.to_thread(self.write):
                    return
                if first:
                    log.info("call-on flag set (workers hold their heavy steps during the call)")
                    first = False
            except OSError as e:
                log.info("call-on flag not written: %s", type(e).__name__)
            await asyncio.sleep(CALL_ON_BEAT_S)

    def start(self) -> None:
        self._beat = asyncio.create_task(self._run())

    async def end(self) -> None:
        if self._beat is not None:
            self._beat.cancel()
        await asyncio.to_thread(self.clear)


def _while_held_open(do) -> None:
    """Runs do(), trying again for up to CALL_ON_RETRY_S while someone has the file open."""
    give_up = time.monotonic() + CALL_ON_RETRY_S
    while True:
        try:
            do()
            return
        except PermissionError:
            if time.monotonic() >= give_up:
                raise
            time.sleep(0.03)


@server.rtc_session()
async def entrypoint(ctx: JobContext):
    # Audio only: the user's camera video is fetched only for the moment Othos looks
    # (see _grab_frame), never received or decoded in the background
    await ctx.connect(auto_subscribe=AutoSubscribe.AUDIO_ONLY)

    llm_client = _llm_client()
    ctx.add_shutdown_callback(llm_client.close)  # ours, so LiveKit won't close it
    session = AgentSession(
        stt=_make_stt(),
        # (openai.LLM rather than with_ollama, which can't pass keep_alive: it
        # keeps llama loaded between calls instead of unloading after 5 minutes)
        llm=openai.LLM(
            model=llm_server.model_name(),
            client=llm_client,  # made with the shared certificate list (_llm_client)
            # llama-server: the call's own slot, keeping what's been read; Ollama: stay loaded between calls
            extra_body=llm_server.request_extras() if llm_server.enabled() else {"keep_alive": KEEP_ALIVE},
        ),
        tts=_make_tts(),
        vad=ctx.proc.userdata["vad"],
        # LiveKit gives the LLM 10s by default, then cancels and retries up to
        # 3 times. A CPU-only laptop needs longer, and retries only add load.
        conn_options=SessionConnectOptions(
            llm_conn_options=APIConnectOptions(
                timeout=float(os.getenv("LLM_TIMEOUT", "45")),
                max_retry=1,
            ),
        ),
        # Preemptive generation starts the LLM before the user has finished
        # talking and throws the work away if they keep going. On a CPU-only
        # laptop that wasted run delays the real reply, so it is off.
        # Interruptions need 2 words from speech-to-text, not just sound: with
        # speakers, the mic hears Othos's own voice, and that echo alone paused
        # it, then it resumed 2 s later (the "stutter").
        turn_handling=TurnHandlingOptions(
            # Local turn detector only. The default is the cloud one in "dev" mode
            # (sends audio to LiveKit's gateway); "v1-mini" runs on this PC.
            turn_detection=inference.TurnDetector(version="v1-mini"),
            preemptive_generation={"enabled": False},
            # "vad": interruptions are judged on this PC. The default ("adaptive") connects to LiveKit's
            # cloud gateway (agent-gateway.livekit.cloud) with the call's audio, which isn't an approved service.
            interruption={"mode": "vad", "min_words": 2},
        ),
    )

    # End the job as soon as the call ends. Otherwise it lingers ~20 s until the
    # server closes the empty room, and calling straight back could fail to get
    # an agent.
    session.on("close", lambda ev: ctx.shutdown(reason=f"session closed: {ev.reason}"))

    # counters for the quiet self-check ("How are you?"): how long answers take, errors this call
    selfcheck.reset()

    # each message's timing (where a slow reply's wait went) and the self-check's reply times; this replaces the
    # deprecated metrics_collected event
    session.on("conversation_item_added", lambda ev: _note_timing(ev.item))
    # (only errors that weren't retried away: a recoverable one worked on the next try)
    session.on("error", lambda ev: None if getattr(ev.error, "recoverable", False) else selfcheck.note_error())

    assistant = Assistant()
    # who said each final piece of transcript, when speech-to-text labels speakers (voices.py; none yet)
    # and when the user was last heard at all, so worker announcements never start mid-sentence (workers_voice.py)
    def _on_transcribed(ev) -> None:
        assistant._workers.heard()
        if ev.is_final:
            assistant._voices.heard(ev.speaker_id, ev.transcript)
            try:    # "Bye." / "Stop." over Othos's speech: LiveKit would hold it (Nov 27)
                assistant.busy_word_heard(ev.transcript)
            except Exception as e:      # noqa: BLE001
                log.warning("one-word check failed: %s", e)
    session.on("user_input_transcribed", _on_transcribed)
    # gaming mode: watches for listed games and switches the voice model between turns
    monitor = gaming.GamingMonitor(session, _OLLAMA_ROOT, KEEP_ALIVE)
    gaming_client = llm_client
    if llm_server.enabled():
        # the conversation is on llama-server. Gaming mode's model runs on its own llama-server (on the processor
        # only) unless "other_models" says "ollama"; Ollama's copy of the normal model is never loaded either way
        if llm_server.others_enabled():
            gaming_client = _llm_client(base=llm_server.other_root("gaming") + "/v1")
            monitor.engine = "llama-server"
        else:
            gaming_client = _llm_client(ollama=True)
        ctx.add_shutdown_callback(gaming_client.close)
        monitor.normal_on_ollama = False

        async def warm(instructions: str = str(assistant.instructions)):
            await llm_server.warm(instructions)          # instructions read while greeting
            if NEW_SEARCH:
                await understand_model.warm()            # then the search examples, in the other slot
        asyncio.create_task(warm())
    monitor.cpu_llm = openai.LLM(
        model=monitor.cfg.gaming_model,
        client=gaming_client,  # a client for gaming mode's server (the model name goes with each request)
        extra_body={"cache_prompt": True} if monitor.engine == "llama-server" else {"keep_alive": KEEP_ALIVE},
    )
    assistant._gaming = monitor
    weather_task = asyncio.create_task(_fetch_weather())  # runs while the call connects
    usage_task = asyncio.create_task(sources.tavily_usage())  # this month's Tavily credits (free check)
    # "calls come first": the workers hold their heavy steps while this file is fresh (worker_shared.call_on)
    call_flag = _CallOn()
    ctx.add_shutdown_callback(call_flag.end)
    async def _close_ai_opera():
        opera_browser.shutdown()
    ctx.add_shutdown_callback(_close_ai_opera)
    call_flag.start()
    await session.start(room=ctx.room, agent=assistant)
    monitor.start()

    async def use_weather(wait: float) -> None:
        """Give Othos the real weather (and the filter its sky word). If Tavily is slow,
        the greeting doesn't wait: the weather is added when it arrives."""
        global _weather_now
        try:
            w = await asyncio.wait_for(asyncio.shield(weather_task), timeout=wait)
        except asyncio.TimeoutError:
            weather_task.add_done_callback(lambda t: asyncio.ensure_future(use_weather(0.1)))
            return
        except Exception:
            return
        if not w or _weather_now is not None:
            return
        _weather_now = w
        assistant._weather_line = (f" Weather now in {WEATHER_LOCATION}: {w['summary']} "
                                   "Don't comment on the weather unless the user brings it up (the reading can be "
                                   "off: 'mostly sunny' while the user saw gray); then use only this, never guess it.")
        await assistant.update_instructions(assistant._build_instructions())

    if WEATHER_LOCATION:
        await use_weather(3.0)

    if os.getenv("GREET_ON_START", "true").lower() == "true":
        # not interruptible: the call is just starting, and echo protection only
        # covers the first 3 s, so the greeting's own echo used to pause it.
        # Said by code (no model): the model took 10-15 s to write two short sentences.
        # OTHOS_GREETING=model brings back the model-written greeting.
        if os.getenv("OTHOS_GREETING", "").lower() == "model":
            await session.generate_reply(instructions="Greet the user briefly.", allow_interruptions=False)
        else:
            line = _opening_line(datetime.now().hour, _user_name())
            log.info("greeting by code: %r", line)
            await session.say(line, allow_interruptions=False)

    # Firestarter and the Smithy: "Smithy task 3 is ready" between turns; results finished while the user was away
    assistant._workers.session = session
    assistant._workers.start_announcer()

    # Tavily credits: counted from Tavily's own figure; a spoken heads-up once past the
    # warning point (the user: 1,400), and no Tavily at all at the limit
    global _tavily_used, _tavily_limit
    try:
        usage = await asyncio.wait_for(usage_task, timeout=5)
    except Exception:
        usage = None
    if usage:
        _tavily_used, _tavily_limit = usage["used"], TAVILY_LIMIT or usage.get("limit")
        log.info("Tavily credits this month: %s of %s (warn at %s)", _tavily_used, _tavily_limit, TAVILY_WARN)
        if _tavily_out():
            session.say(f"Heads up: I've used all {_tavily_limit:,} of this month's Tavily searches, so I'll stick "
                        "to my free sources until it resets.")
        elif _tavily_used >= TAVILY_WARN:
            left = f", {_tavily_limit - _tavily_used:,} left" if _tavily_limit else ""
            session.say(f"Heads up: Tavily's at {_tavily_used:,} of its "
                        f"{_tavily_limit:,} searches this month{left}." if _tavily_limit else
                        f"Heads up: Tavily's at {_tavily_used:,} searches this month.")
    else:
        log.info("Tavily usage check failed; credits not counted this call")
    # Brave Search: its own count of this month's searches (state\brave-usage.json); a spoken heads-up near the limit
    if os.getenv("BRAVE_API_KEY"):
        used = sources.brave_used()
        log.info("Brave searches this month: %s of %s (warn at %s)", used, sources.BRAVE_LIMIT, sources.BRAVE_WARN)
        if used >= sources.BRAVE_LIMIT:
            session.say(f"Heads up: I've used all {sources.BRAVE_LIMIT:,} of this month's Brave searches, so I'll use "
                        "my free sources and Tavily until it resets.")
        elif used >= sources.BRAVE_WARN:
            session.say(f"Heads up: Brave's at {used:,} of its {sources.BRAVE_LIMIT:,} searches this month.")


if __name__ == "__main__":
    agents.cli.run_app(server)