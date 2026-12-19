"""The current web search, kept as data: what was asked, what came back, how far it was read, and any offer waiting.

Othos remembers here instead of re-reading its own
spoken words. It decides nothing about the user's words and runs no search: the caller says which part of a request
changed, and searchgate.py / turnguard.py stay the safety checks. Nothing here is logged or saved to disk; one
SearchState lasts one call.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, replace

# Words that only say which side of a subject is wanted. A request made of these alone keeps the subject: "Washington
# breeders" after Maine Coon cats is still about the cats (Dec 8 call: it searched "Washington State breeders").
_ASPECTS = frozenset("""breeder price cost store shop seller supplier club rescue shelter vet review class lesson
 course video pattern recipe hours map directions""".split())
_FILLER = frozenset("a an the any some local good nearby other more".split())
_PLACED = re.compile(r"^(?:near|in|around|close|at|round|nearby|locally)\b", re.I)    # "near me" needs no "in"


def is_aspect(words: str) -> bool:
    core = [w for w in re.findall(r"[a-z]+", words.lower()) if w not in _FILLER]
    return bool(core) and all(w in _ASPECTS or w.removesuffix("s") in _ASPECTS or w.removesuffix("es") in _ASPECTS
                              for w in core)


@dataclass(frozen=True)
class Request:
    """One search request in parts, so a correction can change one of them and keep the rest."""
    subject: str = ""       # "Maine Coon cats"
    aspect: str = ""        # "breeders"
    place: str = ""         # "Washington State", "near me"
    detail: str = ""        # "second-hand"

    @property
    def query(self) -> str:
        place = self.place if not self.place or _PLACED.match(self.place) else f"in {self.place}"
        return " ".join(p for p in (self.detail, self.subject, self.aspect, place) if p)

    def changed(self, subject: str = "", aspect: str = "", place: str = "", detail: str = "") -> Request:
        """This request with the given parts changed. A "subject" that is only an aspect word doesn't replace the
        subject. A new subject drops the old aspect and detail, which belonged to the old one; the place stays."""
        if subject and self.subject and is_aspect(subject):
            subject, aspect = "", aspect or subject
        new = replace(self, aspect=aspect or self.aspect, place=place or self.place, detail=detail or self.detail)
        if subject and subject.lower() != self.subject.lower():
            new = replace(new, subject=subject, aspect=aspect, detail=detail)
        return new


@dataclass
class Offer:
    request: Request        # what would be searched: stored, never read back from the spoken sentence
    turn: int
    asked_again: bool = False


@dataclass
class SearchState:
    request: Request = Request()
    status: str = "none"                    # none, running, found, empty, failed
    results: list = field(default_factory=list)
    cursor: int = 0                         # results already read out
    offer: Offer | None = None              # waiting for the answer on the very next turn
    held: Request | None = None             # "not right now": kept until asked for, for this call
    saved: tuple | None = None              # (request, results) searched to be read later
    turn: int = 0
    searched_turn: int | None = None        # the turn the last search was started

    def new_turn(self) -> None:
        """Call once at the start of each user turn. An offer not answered on the next turn lapses."""
        self.turn += 1
        if self.offer and self.turn > self.offer.turn + 1:
            self.offer = None

    # ---- searching ----------------------------------------------------------
    def start(self, request: Request) -> str:
        """A search is about to run: returns the query. The old results go, so they aren't passed off as its answer."""
        if not request.query:
            raise ValueError("nothing to search")
        self.request, self.status, self.results, self.cursor = request, "running", [], 0
        self.offer, self.searched_turn = None, self.turn
        return request.query

    def correct(self, **parts: str) -> str | None:
        """"I meant the ones in Washington": the last search (or the one on offer) again with those parts changed.
        None when there is nothing to correct."""
        base = self.offer.request if self.offer else self.request
        return self.start(base.changed(**parts)) if base.query else None

    def found(self, results: list) -> None:
        self.results, self.cursor = list(results), 0
        self.status = "found" if self.results else "empty"

    def failed(self) -> None:
        self.results, self.cursor, self.status = [], 0, "failed"

    def searched_this_turn(self) -> bool:
        """The only ground for saying "I'm looking" or "I searched" on this turn."""
        return self.searched_turn == self.turn

    def searched_lately(self, turns: int = 3) -> bool:
        return self.searched_turn is not None and self.turn - self.searched_turn <= turns

    # ---- reading ------------------------------------------------------------
    def has_more(self) -> bool:
        return self.cursor < len(self.results)

    def read(self, count: int) -> list:
        """The next results to read out; they count as read."""
        page = self.results[self.cursor:self.cursor + max(0, count)]
        self.cursor += len(page)
        return page

    def sources(self, count: int = 4) -> list:
        """The addresses of the pages behind the current results, for "where did that come from?"."""
        return [r["url"] for r in self.results[:count] if r.get("url")]

    # ---- offers -------------------------------------------------------------
    def offer_search(self, request: Request) -> None:
        if request.query:
            self.offer = Offer(request, self.turn)

    def accept(self) -> str | None:
        """A yes: start the offered search and return its query."""
        return self.start(self.offer.request) if self.offer else None

    def decline(self) -> None:
        self.offer = None

    def put_off(self) -> None:
        """"Not right now": keep it for later."""
        if self.offer:
            self.held, self.offer = self.offer.request, None

    def bring_back(self) -> str | None:
        """"Look that up now": the put-off search."""
        if not self.held:
            return None
        request, self.held = self.held, None
        return self.start(request)

    def ask_again(self) -> bool:
        """An unclear answer: True the first time (ask which), False after that (let the offer go)."""
        if self.offer and not self.offer.asked_again:
            self.offer.asked_again, self.offer.turn = True, self.turn
            return True
        self.offer = None
        return False

    def keep_for_later(self) -> None:
        """"Save it for later": the current results are kept to read on request, not read now."""
        if self.results:
            self.saved, self.cursor = (self.request, list(self.results)), len(self.results)
