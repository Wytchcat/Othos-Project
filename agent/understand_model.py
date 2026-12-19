"""The small local model's half of the search understanding (agent.py, SEARCH_FLOW).

The rules (understand.py) read every turn first. Only a turn they call plain talk, with something to do with a search
(an offer waiting, results being read, a put-off search, or a search word), goes to the voice model, on the llama-server
slot the call doesn't use (llm_server.py). The model only proposes a label, held to one shape by a grammar; code checks
it: it can never start a search nobody asked for, a yes must be short and say to look it up, a correction needs a correcting word, a topic or place the person never said
is thrown away, and searchgate.why_not still runs in search_flow before any search. Slow, down or unusable: the rules'
answer stands. Nothing is logged but the time and that it failed; never the words.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time

import llm_server
import searchgate
from search_state import SearchState
from understand import Turn, topic_place, understand

log = logging.getLogger("othos")
SLOT = 1                                                    # slot 0 is the call's own (llm_server.CALL_SLOT)
SLOT_FILE = "search-labels.bin"                              # the examples, read once and kept (state\\slots)
TIMEOUT = float(os.getenv("SEARCH_FLOW_MODEL_TIMEOUT", "4"))     # seconds; the reply waits for this

GRAMMAR = r'''
root ::= "yes" | "save" | "later" | "no" | "more" | "sources" | "status" | "chat" | "other" | "search|" text "|" text | "correction|" part ("|" part)?
part ::= ("subject" | "place" | "detail" | "aspect") "=" text
text ::= [^|=\n]{0,40}
'''

SYSTEM = """You label one thing a person said to a voice assistant that can search the web. Answer with one label only.

yes - takes the offer to look something up
save - takes the offer, but wants the results kept for later
later - puts the offer off
no - turns down the offer, or says stop, or says not to search
more - wants the next results, or the rest, read out
sources - asks where the information came from: which website, page, author, or how trustworthy it is
status - asks about the search itself: did you search, has it finished, did you find anything
correction|part=value - changes the search just made or offered. Parts: subject, place, detail (which kind), aspect (price, sellers, courses)
search|topic|place - asks for a new web search, or asks about weather, news, sports results, or where to buy or find something nearby
other - an order for something else: notes, reminders, timers, the computer, another helper
chat - anything else: talking, telling, or a question answered without the web

Use only words the person said. Never invent a topic or place."""

# invented for this prompt; none is in any test set
_EXAMPLES = [
    ("none", "none", "Now then.", "Get online and see what you can turn up about pickling walnuts.", "search|pickling walnuts|"),
    ("none", "none", "Now then.", "Who does chimney sweeping in Otterby?", "search|chimney sweeping|Otterby"),
    ("none", "none", "Now then.", "The chimney has been smoking all week.", "chat"),
    ("clog dancing", "none", "What is clog dancing?", "Mm, find out then.", "yes"),
    ("clog dancing", "none", "What is clog dancing?", "Look, but tell me another day.", "save"),
    ("clog dancing", "none", "What is clog dancing?", "Hang on to that for now.", "later"),
    ("clog dancing", "none", "What is clog dancing?", "Ah, I'm not fussed.", "no"),
    ("clog dancing", "none", "What is clog dancing?", "My aunt used to do it.", "chat"),
    ("none", "weather vanes", "Search for weather vanes.", "Let me have the following few.", "more"),
    ("none", "weather vanes", "Search for weather vanes.", "Whose website is that out of?", "sources"),
    ("none", "weather vanes", "Search for weather vanes.", "Get anywhere with that?", "status"),
    ("none", "weather vanes", "Search for weather vanes.", "Copper ones, I should have said.", "correction|detail=copper"),
    ("none", "weather vanes in Otterby", "Search for weather vanes in Otterby.", "Not there, try Saltby.", "correction|place=Saltby"),
    ("none", "weather vanes", "Search for weather vanes.", "Wind chimes is what I was on about.", "correction|subject=wind chimes"),
    ("none", "weather vanes", "Search for weather vanes.", "And what would one set me back?", "correction|aspect=price"),
    ("none", "weather vanes", "Search for weather vanes.", "That one sounds smart.", "chat"),
    ("none", "weather vanes", "Search for weather vanes.", "That's your lot, thanks.", "no"),
    ("none", "none", "Now then.", "Set me a timer for the bread.", "other"),
]


def _turn_text(offer: str, search: str, before: str, said: str) -> str:
    return f"Offer waiting: {offer}\nResults being read: {search}\nTurn before: {before}\nSaid: {said}"


_SHOTS = [{"role": "system", "content": SYSTEM}]
for _o, _s, _b, _said, _label in _EXAMPLES:
    _SHOTS += [{"role": "user", "content": _turn_text(_o, _s, _b, _said)}, {"role": "assistant", "content": _label}]

_ASPECT_WORDS = {"price", "cost", "seller", "shop", "course", "class", "club", "review", "hours", "map", "directions"}
# what code asks of the sentence itself before it takes the model's word for anything that starts a search
_LOOK_IT_UP = re.compile(r"\b(?:look|search|google|check|find out)\b", re.I)
_NOT_A_YES = re.compile(r"\?|\b(?:no|not|don'?t|can'?t|never|yet|leave|wait|stop|second|minute|later|thanks?|i|i'?m|i'?ll|my|me)\b", re.I)
_SEARCH_VERB = re.compile(r"\b(?:look(?: \w+)? up|look for|search|google|find|online|on the web|on the internet)\b", re.I)
_NOT_ASKING = re.compile(r"^\W*(?:i|we|we'?re|they|he|she|it)\b|\b(?:don'?t|do not|never|without|myself|no)\b", re.I)
_CUE = re.compile(r"\b(?:no|nope|meant|mean|instead|rather|actually|sorry|wrong|try|make it|i said|i asked|on about)\b", re.I)


def worth_asking(said: str, state: SearchState) -> bool:
    """Only a turn that could be about a search is worth the wait."""
    return bool(state.offer or state.held or state.status in ("found", "empty") or _SEARCH_VERB.search(said))


def _request(messages: list, max_tokens: int = 32) -> dict:
    return {"messages": messages, "temperature": 0, "max_tokens": max_tokens, "grammar": GRAMMAR, "id_slot": SLOT,
            "cache_prompt": True}


async def _ask(said: str, state: SearchState, prior: str) -> str:
    offer = state.offer.request.query if state.offer else "none"
    search = state.request.query if state.status in ("found", "empty") else "none"
    body = _request(_SHOTS + [{"role": "user", "content": _turn_text(offer, search, prior, said)}])
    r = await llm_server._http().post(f"{llm_server.root()}/v1/chat/completions", json=body, timeout=TIMEOUT)
    r.raise_for_status()
    return (r.json()["choices"][0]["message"]["content"] or "").strip()


async def warm() -> None:
    """At a call's start: the labelled examples, kept from the last call (read fresh the first time, about a minute on
    this laptop), so the first real question is answered in time."""
    body = _request(_SHOTS + [{"role": "user", "content": _turn_text("none", "none", "Now then.", "Hello.")}], 1)
    start = time.monotonic()
    try:
        c, slot = llm_server._http(), f"{llm_server.root()}/slots/{SLOT}?action="
        restored = (await c.post(slot + "restore", json={"filename": SLOT_FILE}, timeout=20)).status_code == 200
        (await c.post(f"{llm_server.root()}/v1/chat/completions", json=body, timeout=180)).raise_for_status()
        (await c.post(slot + "save", json={"filename": SLOT_FILE}, timeout=20)).raise_for_status()
        log.info("search understanding: model ready in %.1f s (%s)", time.monotonic() - start,
                 "kept from the last call" if restored else "read fresh")
    except Exception as e:
        log.info("search understanding: model warm-up skipped: %s", type(e).__name__)


def _said_it(value: str, *texts: str) -> str:
    """The value, if every word of it is in what was said (or the stored search); else nothing."""
    value = " ".join((value or "").split()).strip(" .?!,")
    heard = set(re.findall(r"[a-z0-9]+", " ".join(texts).lower()))
    return value if value and set(re.findall(r"[a-z0-9]+", value.lower())) <= heard else ""


def checked(label: str, said: str, state: SearchState, prior: str = "") -> Turn:
    """The model's label as a Turn, or plain talk when code won't take it."""
    t = (said or "").replace("’", "'").strip()
    kind, *parts = label.split("|")
    chat = Turn("chat", reason="model: not taken")
    if searchgate.told_not(t) and kind in ("yes", "save", "search", "correction"):
        return Turn("no", answer="no", reason="told not to search")
    if kind in ("yes", "save"):
        plain = len(t.split()) <= 6 and _LOOK_IT_UP.search(t) and not _NOT_A_YES.search(t)
        return Turn("yes", answer=kind, reason="model: yes") if plain and (state.offer or state.held) else chat
    if kind in ("no", "later"):
        return Turn("no", answer=kind, reason="model: " + kind)
    if kind in ("more", "sources", "status"):
        return Turn(kind, reason="model: " + kind)
    if kind == "search":
        if not _SEARCH_VERB.search(t) or _NOT_ASKING.search(t):
            return chat
        named, where = (parts + ["", ""])[:2]
        rule_topic, rule_place = topic_place(t)
        topic = _said_it(named, t) or (rule_topic if named else "")
        return Turn("search", topic=topic, place=_said_it(where, t) or rule_place, reason="asked")
    stored = (state.offer.request if state.offer else state.request).query
    if kind == "correction" and stored and _CUE.search(t):
        changes = {}
        for part in parts:
            name, _, value = part.partition("=")
            clean = _said_it(value, t, prior, stored)
            if name == "aspect" and not clean and value.strip().lower().rstrip("s") in _ASPECT_WORDS:
                clean = value.strip().lower()
            if name in ("subject", "place", "detail", "aspect") and clean:
                if name == "place":
                    clean = re.sub(r"^(?:in|near) (?=[A-Z])", "", clean)
                changes[name] = clean
        if changes:
            return Turn("correction", place=changes.get("place", ""), changes=changes, reason="model: correction")
    return chat


async def read(said: str, state: SearchState, prior: str = "", use_model: bool = True) -> Turn:
    """The turn, by the rules and then (only for plain talk that could be about a search) the model."""
    first = understand(said, state, prior)
    if not use_model or first.kind != "chat" or first.reason == "empty" or not worth_asking(said, state):
        return first
    start = time.monotonic()
    try:
        label = await asyncio.wait_for(_ask(said, state, prior), TIMEOUT)
    except Exception as e:      # too slow, not running, or a reply in another shape
        log.info("search understanding: model skipped after %.1f s: %s", time.monotonic() - start, type(e).__name__)
        return first
    turn = checked(label, said, state, prior)
    log.info("search understanding: model took %.1f s (%s)", time.monotonic() - start, turn.kind)     # the kind only
    return turn
