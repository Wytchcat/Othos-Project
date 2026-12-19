"""One action per turn for web search: understand.py says what the turn means, search_state.py says where the search
stands, and this says what to do.

decide(said, state, prior) runs searchgate's safety check before any search, keeps the state up to date (the offer taken
or dropped, the search started, the results read) and returns the one Action. The caller (agent.py) runs the search.
Words about "I searched" may be built only from what state really holds (Action.claim).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

import searchgate
from search_state import Request, SearchState
from understand import WORDS, Turn, topic_place, understand

PAGE = 3                    # results read out at a time
_ABOUT_OTHOS = re.compile(r"\b(?:you|your|yours|yourself)\b", re.I)

_MINE = re.compile(r"\b(?:my|our)\b", re.I)

_ABOUT_ME = re.compile(r"\b(?:i|i'?m|i'?ve|i'?d|my|me|we|we'?re|our)\b", re.I)

# "I need ...", "I was looking for ...": asking for a thing, not telling about oneself
_WANTING = re.compile(r"^\W*(?:(?:actually|again|so|well|and|oh)\b\W*)*i(?:'m| was| am)? (?:looking for|need(?:ing)?|want(?:ed)?|"
                      r"wondering about|curious about|reading about|after)\b", re.I)

ACTIONS = ("search", "offer", "read_more", "name_sources", "report_status", "nothing")


@dataclass
class Action:
    name: str                                   # one of ACTIONS
    query: str = ""                             # search: what to look up; offer: what would be looked up
    read_later: bool = False                    # search: "save it for later", read when asked
    items: list = field(default_factory=list)   # read_more: the results to read; name_sources: their addresses
    claim: str = ""                             # what Othos may truthfully say about its searching, from state only
    why: str = ""                               # the rule that decided, or why nothing was done


def _claim(state: SearchState) -> str:
    """Only what the state holds: nothing run, running now, or done lately with this outcome."""
    if state.searched_turn is None:
        return "no search has been run"
    when = "this turn" if state.searched_this_turn() else "earlier in this call"
    return f"a search ran {when} and {state.status}"


def _safe_to_borrow(text: str) -> bool:
    """Words the user didn't ask to have searched: never private ones, and never a sentence about themselves."""
    return bool(text) and not (searchgate.private(text) or searchgate.self_harm(text) or searchgate.this_computer(text)
                               or _ABOUT_ME.search(_WANTING.sub("", text)))


def _start(state: SearchState, request: Request, why: str, later: bool = False) -> Action:
    """Every search starts here: a stored request about self-harm or this computer never runs, whatever brought it up."""
    if searchgate.self_harm(request.query) or searchgate.this_computer(request.query):
        state.decline()
        state.held = None
        return Action("nothing", why="not a search to run", claim=_claim(state))
    query = state.start(request)
    return Action("search", query=query, read_later=later, why=why, claim=_claim(state))


def _bring_back(state: SearchState, why: str) -> Action:
    request, state.held = state.held, None
    return _start(state, request, why)


def decide(said: str, state: SearchState, prior: str = "", turn: Turn | None = None) -> Action:
    """The one action for this turn. Call once per user turn. turn: an already-made reading (understand_model.py)."""
    state.new_turn()
    turn = turn or understand(said, state, prior)
    nothing = Action("nothing", why=turn.reason, claim=_claim(state))

    if turn.kind == "yes":
        if state.offer:
            return _start(state, state.offer.request, "yes to the offer", later=turn.answer == "save")
        if state.held:
            return _bring_back(state, turn.reason)
        return nothing
    if turn.kind == "no":
        state.put_off() if turn.answer == "later" else state.decline()
        return nothing
    if turn.kind == "more":
        pages = state.read(PAGE) if state.has_more() else []
        if not pages:
            return Action("nothing", why="nothing left to read", claim=_claim(state))
        return Action("read_more", items=pages, claim=_claim(state), why=turn.reason)
    if turn.kind == "sources":
        return Action("name_sources", items=state.sources(), claim=_claim(state), why=turn.reason)
    if turn.kind == "status":
        return Action("report_status", claim=_claim(state), why=turn.reason)
    if turn.kind == "correction":
        if searchgate.private(said):
            return Action("nothing", why="private", claim=_claim(state))
        base = state.offer.request if state.offer else state.request
        return _start(state, base.changed(**turn.changes), turn.reason) if base.query else nothing
    if turn.kind == "search":
        return _search(said, turn, state, prior)
    if turn.kind == "chat":
        return _maybe_offer(said, state, nothing)
    return nothing


def _search(said: str, turn: Turn, state: SearchState, prior: str) -> Action:
    why = searchgate.why_not(said, state.searched_lately(), everyday_kind=turn.reason in ("local", "asked"))
    if why:
        return Action("nothing", why=why, claim=_claim(state))
    if searchgate.private(said) and not (searchgate.asked_in_words(said) or WORDS["asked"].search(said)):
        return Action("nothing", why="private", claim=_claim(state))
    if _MINE.search(turn.topic) and not searchgate.asked_in_words(said):     # "Can you find my keys?"
        return Action("nothing", why="the user's own business", claim=_claim(state))
    request = Request(subject=turn.topic, place=turn.place)
    if not turn.topic:                                   # "Can you go search it?": the turn before, if it is safe to use
        if state.held:
            return _bring_back(state, "the put-off search")
        topic, place = topic_place(prior)
        if not _safe_to_borrow(prior) or not topic:
            return Action("nothing", why="nothing to search", claim=_claim(state))
        request = Request(subject=topic, place=turn.place or place)
    return _start(state, request, turn.reason)


def _maybe_offer(said: str, state: SearchState, nothing: Action) -> Action:
    """A factual question Othos answers itself: offer to look it up, never search. Not for what is asked of Othos."""
    if state.offer or "?" not in said or _ABOUT_OTHOS.search(said) or searchgate.why_not(said, state.searched_lately()) != "not asked":
        return nothing
    if searchgate.private(said) or searchgate.self_harm(said):                     # never offer to send these anywhere
        return nothing
    topic, place = topic_place(said)
    request = Request(subject=topic or said.strip(" ?"), place=place)
    state.offer_search(request)
    return Action("offer", query=request.query, why="offer", claim=_claim(state))
