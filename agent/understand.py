"""What one spoken turn means for web search: one answer, from one table of words and rules.

The new search understanding (agent.py, SEARCH_FLOW). searchgate.py stays the safety check, with one list of
self-harm and private wordings for old and new: understand() only reads; search_flow.py asks searchgate before anything
runs, and understand_model.py asks a small local model only about what these rules call plain talk.
Pure functions: no network, no files, nothing logged.

understand(said, state, prior) -> Turn:
  kind     search, yes, no, correction, more, sources, status, chat, other
  topic    what to look up ("" when the words name none)
  place    "Ashford", "near me" ("" when none)
  changes  for a correction: which parts of the stored search change (subject, aspect, place, detail)
  answer   for a yes or no to an offer: "yes", "save", "later", "no"
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

import notes_intent
import searchgate
from search_state import SearchState, is_aspect

_I = re.I


def _r(pattern: str) -> re.Pattern:
    return re.compile(pattern, _I)


# ---------------------------------------------------------------- the table: every word the search side listens for
# The table is built from word classes, so a new way of saying a thing is a word in a class, not another whole phrase.
_SEARCH_VERB = r"(?:search|google|look(?:ing)? for|look(?:ing)?(?: (?:it|that|this|them))? up|look(?:ing)? online|check(?:ing)? (?:online|the web)|go(?:ing)? online|search(?:ed|ing))"
_DID = r"(?:searched|searching|search|looked(?! up at)|looking(?! up at)|look(?! up at)|checked|check|finished|find|found|go(?:ne)? (?:online|through)|run|give up)"
_PAGE = r"(?:sources?|web ?sites?|sites?|pages?|links?|web address|url)"
_THAT = r"(?:that|this|it|those|these)"
_ORIGIN_VERB = r"(?:read|get|getting|got|come|find|finding|found|hear|heard)"
_GOOD = r"(?:great|good|handy|helpful|lovely|useful|nice|wonderful|brilliant|kind)"

WORDS = {
    # asked for a search in words searchgate's own list doesn't have: request + search verb
    "asked": _r(r"\btop results for\b|\bgive me a list of (?:websites|sites|pages)\b|\bgo (?:and )?(?:search|google)\b|"
                r"\b(?:search|google|find|look up)\b(?: (?:it|that|one|some))? for me\b|\bfind (?:me )?(?:one|some|it)\b|"
                r"\b(?:can|could|would|will) you (?:please )?(?:find|look for|check for)\b|\bhave a look online\b"),
    # a no in front of a search verb, in the same clause
    "negated": _r(r"\b(?:don'?t|do not|no|without|never|rather you didn'?t)\b[^.?!,;]{0,30}\b" + _SEARCH_VERB + r"|"
                  r"\b(?:don'?t|do not|never)\b[^.?!,;]{0,20}\b(?:read|continue|tell|give|show|carry on|go on)\b"),
    "near": _r(r"\b(?:near me|nearby|in my area|around here|round here|close by|locally|in town|near here)\b"),
    "find": _r(r"^\W*(?:(?:can|could|would) you (?:please )?)?(?:find|where(?:'s| is| can| could| would)|is there|are there|"
               r"any|i need|i'm looking for|i was looking for|what(?:'s| is| are| kind of)|do you know)\b"),
    "myself": _r(r"\b(?:i'?ll|i will|i can|i'm going to|let me) (?:look|google|search|check|find)\b[^.?!]{0,15}\bmyself\b|"
                 r"\bmyself\b[^.?!]{0,10}\b(?:look|google|search)"),
    "passon": _r(r"\b(?:ask|tell|have|get) (?:the )?(?:smithy|smithee|fire ?starter|academy|claude|code ?chat)\b|"
                 r"\b(?:remind me|make a note|note that|remember that)\b"),
    "no": _r(r"^\W*(?:(?:oh|well|um|uh|okay|ok|and|so|yeah|right)\W+)*(?:no|nope|nah|stop|enough|leave (?:it|that)|skip (?:it|that)|"
             r"forget (?:it|that)|drop (?:it|that)|absolutely not|not (?:for me|interested|today)|"
             r"that'?s (?:enough|plenty|all|fine|ok|okay)|that'?ll do|i'?ve heard enough|i'?m (?:good|fine|all set)|"
             r"(?:i )?don'?t (?:want|need)|(?:okay|ok)[, ]+(?:that'?s )?plenty)\b"),
    "no_more": _r(r"\bno more\b|\bnot any more\b|\b(?:that'?s|that is) (?:enough|plenty)\b|\bheard enough\b|\benough now\b|"
                  r"(?<!don't )(?<!don’t )\bstop\b|\bthat'?ll do\b"),
    # yes in other words: "that would be <good>", "I'd <like> to"
    "yes_extra": _r(r"^\W*(?:(?:oh|well|ah|um|yes|yeah|okay|ok|so|and|right|please)\W+)*(?:that(?:'d| would) (?:really )?(?:help|be (?:really )?"
                    + _GOOD + r")|i'?d (?:really )?(?:love|like|appreciate) (?:that\b|it\b|to (?:know|hear|see|find out|read|look (?!for\b)))|do,? i'?d (?:like|love) to know|"
                    r"let'?s (?:take|have|go for) (?:a )?(?:little |bit |closer |deeper )*(?:look|go)|go on then|"
                    r"hell (?:yes|yeah)|why not|by all means)\b[^?]*$"),
    # read on: a "more" word, or a keep-going verb
    "more": _r(r"\b(?:more|next(?=\s*(?:[.?!,]|$|(?:one|ones|result|results|page|item|two|three|few|lot|then|please)\b))|rest|others?|another(?! (?:time|day))|further|what else|anything else|after that(?: one)?)\b(?!\s+(?:about|on|of that shit)\b)|"
               r"\b(?:keep|carry|go|read|don'?t stop)\b(?: (?:them|it))?(?: (?:going|coming|reading|on|there))\b|\bkeep (?:going|reading)\b|"
               r"\bcontinue\b|\bdon'?t stop\b|\bcan'?t get enough\b|\band then\b"),
    # the whole turn asks for the next result
    "next": _r(r"^\W*(?:(?:okay|ok|yes|yeah|yep|so|and|right|please|no|nah|well|now)\b\W*)*(?:"
               r"(?:(?:read|give|tell|show|let(?:'s| me) hear|skip|go|move|jump|try|do|play|open)\b(?: me)?(?: (?:on|ahead))?(?: to)? *)?"
               r"(?:(?:the|a) )?(?:next|following)(?: (?:one|ones|result|results|page))?|"
               r"(?:skip|pass on) (?:this|that) one)(?: (?:then|please|now))*\W*$"),
    # where it came from: an origin question, a page asked about, or who says
    "sources": _r(r"\bwhere(?:'d| did| are| do)? (?:you|that|it|this)\b[^.?!]{0,20}\b" + _ORIGIN_VERB + r"\b|"
                  r"\bwhere(?:'s| is| was| are)? " + _THAT + r"(?: (?:one|information))? from\b|\bwhat did you get " + _THAT + r" (?:off|from)\b|"
                  r"\b(?:is|are|was) " + _THAT + r"[^.?!]{0,12} from\b|"
                  r"\bwho(?:'s)? (?:says|said|told you|wrote)\b|\bsays who\b|\bbas(?:ed|ing)(?: " + _THAT + r")? on\b|\bhow do you know " + _THAT + r"\b|"
                  r"(?:\b(?:what|which|whose)(?: " + _PAGE + r"\b(?! about)|(?:'s| is| are| was)? (?:your |the |those )?" + _PAGE + r"\b(?! about)))|"
                  r"\b(?:give me|name|read me|tell me|can i (?:have|get|see)|have you got|do you have)\b (?:the |that |your |those |a )?" + _PAGE
                  + r"\b(?! (?:about|of|on how))|\b(?:and )?the sources? for\b|\bfrom (?:a |an )?(?:reliable|official|trusted)\b|"
                  r"\b(?:sources? (?:for|of|on) " + _THAT + r")\b|\bwhere did " + _THAT + r" come from\b"),
    # what happened to the search: a question about Othos doing it, or about the search itself
    "status": _r(r"\b(?:did|have|are|were) you\b(?: (?:actually|even|ever|already))?[^.?!,]{0,12}?\b(?:" + _DID + r"|get (?:any|an) (?:results?|answer)|get on|manage)\b(?! (?:your|my|the(?! web| internet)) )|"
                 r"\b(?:have you|you(?:'ve)?) (?:got )?(?:any|an) (?:results?|answer)\b|\byou did (?:look|search|check)\b|"
                 r"\b(?:did|has|is|was) (?:the |my |that )?(?:search|lookup|anything|something|it)\b[^.?!,]{0,12}?\b(?:work(?:ed)?|run(?:ning)?|come up|came up|go through|done|finished|loading|real search|give up)\b|"
                 r"\bwhat(?:'s| is| has)? (?:happen(?:ed|ing))\b|\bwhat did you (?:find|get\b(?! " + _THAT + r")|turn up)|"
                 r"\bhow did (?:you get on|it go|the search go)\b|\bany luck\b|\bfind anything\b|\bwas there anything\b|"
                 r"\b(?:is|was) (?:something|that) (?:still )?(?:loading|a real search)\b|\bwere you able to (?:find|search)\b|\bdid that search\b"),
    "ones": _r(r"\b([a-z][a-z-]*(?: [a-z][a-z-]*)?) ones\b"),
    "lead": _r(r"^\W*(?:(?:hey|hi|okay|ok|so|and|but|well|no|nope|cool|actually|again|oh|othos|please|sorry|yes|yeah|right|maybe|just)\b\W*)*"
               r"(?:(?:can|could|would|will) you (?:please )?)?(?:(?:i want you to|i'd like you to)\s+)?"
               r"(?:(?:do a (?:quick )?(?:web )?search (?:for|on)|search(?: up| for| the web for| online for| instead)?|google(?: it for me)?|"
               r"look (?:it|that|this|them) up|search (?:it|that)|look up|look for|look that up for me|check (?:online|the web)(?: for)?|have a look online for|find(?: me| out)?|"
               r"give me a list of websites about|what are the top results for|where (?:can|could|would) i (?:buy|get|pick up)|how much (?:do|does|is|are)|"
               r"is there|are there any|any new|i need|i was looking for|what(?:'s| is| are)(?: (?:kind|sort) of)?|what (?:kind|sort) of|how (?:to|long to))\b)?"
               r"\W*(?:(?:a|an|the|any|some|good|local|the thing about)\s+)*"),
    "bare": _r(r"(?:(?:maybe|just|now|then|up|it|that|this|one|some|go|and|for me|online|okay|ok|again)\s*)*"),
    "trim": _r(r"\b(?:instead|please|for me|tonight|this morning|right now|these days|go for|doing)\b|[?.!,]"),
}

# ---- a correction, taken apart: filler, a complaint, "not X", a frame ("I meant ..."), then the new value
_FILLER_LEAD = r"(?:(?:no|nope|nah|sorry|actually|oh|well|um|and|but|yes|okay|ok|so|hmm|can you|could you|please)\b\W*)+"
_COMPLAINT = _r(r"^[^.?!,]*\b(?:wrong(?! (?:with|colou?r))|not what i asked(?: for)?)\b[^.?!,]*[.?!,]\s*")
_NOT_X = _r(r"^(?:not)\b[^,.]{1,25}[,.]\s*|,\s*not\b[^,.?!]{1,25}(?=[.?!]*$)")
_STRONG = _r(r"^(?:i (?:meant|mean|said|asked for|was asking about|am asking about|was after|'m after)|i'?m after|make (?:it|that)|try(?: it| that)?(?: again)?(?: (?:for|in))?|"
             r"do (?:it|that) again,?(?: but)?(?: (?:for|in))?|(?:and )?what about|closer to)\b(?![,.?!])\s*")
_WEAK = _r(r"^(?:i (?:wanted|want)(?: to (?:know|hear) about)?|i need|i'?m in|only)\b\s*")
_TAIL = _r(r"(?:,?\s*\b(?:instead|please|i meant|i mean|though|of (?:them|those|it))\b)+\W*$")
_NOT_A_VALUE = _r(r"^(?:to|that|it|for|of|how|why|when|where|who|if)\b|\b(?:i|i'?m|i'?ve|i'?d|i'?ll|my|me|we|you|your|what|tell|think|know|don'?t|didn'?t|is|was|are|it'?s|"
                  r"that'?s|but|thanks?|thank|enough|more|joke|riddle|go|stop|leave|read|done|fine|ok|okay|there|here|never|mind|wait|goodbye|bye|later|now|today|"
                  r"worries|problem|really|chance|way|end|no|yes|nothing|anything|something|kidding|joking|honestly|forget|whole|first|second(?!-)|third|last|same|other|one more|look up|search|google)\b")

# nothing but words for moving through the list ("Next one", "Another"): never a new value to search for
_READ_ON = _r(r"(?:(?:skip|go|move|jump|read|give|show|play|try|do|pass|open|on|to|with|me|a|an|the|this|that|one|ones|next|another|"
              r"other|others|different|previous|following|further|any|which|rest|more|result|results|page|then|now)\b\s*)+")

_PLACE_NEAR = _r(r"\b(near me|in my area|my area|close by|nearby|round here|around here|locally|near here)\b")
_PLACE_NAMED = re.compile(r"\b(?:[Ii]n|[Nn]ear|[Aa]round|[Ff]or|[Ww]ant|[Ww]anted|meant|asked for)\s+((?:[A-Z][a-z]+)(?:[ -][A-Z][a-z]+)*)\b")
_SEARCH_PLACE = re.compile(r"\b(?:in|near|around|here in)\s+((?:[A-Z][a-z]+)(?:[ -][A-Z][a-z]+)*)\b")   # a search's place: no "for"
_NOT_PLACES = {"Othos", "I", "Google", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"}


@dataclass(frozen=True)
class Turn:
    kind: str
    topic: str = ""
    place: str = ""
    changes: dict = field(default_factory=dict)     # for a correction: the parts of the stored search that change
    answer: str = ""                                # a yes or no to an offer: yes, save, later, no
    reason: str = ""                                # which rule decided, for tests and logs


def _norm(text: str) -> str:
    return (text or "").replace("’", "'").strip()


def _place(said: str, named: re.Pattern) -> tuple[str, str]:
    """(the sentence with the place taken out, the place)."""
    m = _PLACE_NEAR.search(said)
    if m:
        return said[:m.start()] + said[m.end():], m.group(1).lower()
    for m in named.finditer(said):
        if m.group(1) not in _NOT_PLACES:
            return said[:m.start()] + said[m.end():], m.group(1)
    return said, ""


def topic_place(said: str) -> tuple[str, str]:
    """(topic, place) of a search request: "Find a butcher near me." -> ("butcher", "near me")."""
    sents = searchgate.sentences(_norm(said))
    asking = [x for x in sents if searchgate.asked_in_words(x) or WORDS["asked"].search(x) or "?" in x]
    rest, place = _place((asking or sents or [_norm(said)])[-1], _SEARCH_PLACE)     # the sentence that asks
    topic = " ".join(WORDS["trim"].sub(" ", WORDS["lead"].sub("", rest)).split())
    return ("" if WORDS["bare"].fullmatch(topic) else topic), place


def _value(said: str) -> tuple[str, bool, bool]:
    """(the new value a correction names, whether the words show it IS a correction, whether it began with a no)."""
    rest = _COMPLAINT.sub("", said)
    cued = rest != said
    lead = re.match(r"^\W*" + _FILLER_LEAD, rest, _I)
    said_no = bool(lead and re.search(r"\b(?:no|nope|nah)\b", lead.group(0), _I))
    if lead:
        rest = rest[lead.end():]
    cut = _NOT_X.sub("", rest)
    cued, rest = cued or cut != rest, cut
    strong = _STRONG.match(rest)
    if strong:
        frame, rest = strong.group(0).lower(), rest[strong.end():]
        # "What about dinner?" is talk; "What about in Saltby?", "...the velvet ones?", "...sellers?" change the search
        cued = cued or "what about" not in frame or bool(
            re.search(r"\bones\b|^(?:in|near)\b", rest, _I) or is_aspect(_TAIL.sub("", rest).strip(" .?!,")))
    else:
        weak = _WEAK.match(rest)
        if weak:                                            # "I want ..." is a correction only after "sorry"/"actually"
            cued = cued or bool(lead and re.search(r"\b(?:sorry|actually)\b", lead.group(0), _I))
            rest = rest[weak.end():]
    tail = _TAIL.search(rest)
    if tail:
        cued = cued or bool(re.search(r"instead|meant|mean", tail.group(0), _I))
        rest = rest[:tail.start()]
    rest = rest.strip(" .?!,")
    if re.search(r"\bones?\b(?: (?:made )?(?:in|near)\b|$)", rest, _I):
        cued = True
    # after a bare "no," only what can hardly be anything else: "the metal ones", "breeders" (or a place, see _correction)
    if said_no and not cued:
        cued = bool(re.search(r"\bones\b", rest, _I) or is_aspect(rest))
    return rest, cued, said_no


def _correction(said: str, state: SearchState) -> Turn | None:
    """"No, I meant the ones in Portland.": which parts of what was searched (or offered) change. None if none do,
    so a bare "No." or a complaint never starts a search."""
    if not (state.request.query or state.offer):
        return None
    base = state.offer.request if state.offer else state.request
    value, cued, said_no = _value(said)
    changes: dict = {}
    if said_no and not cued:                    # "No, the times for <place>.": a place, and no word that isn't searched already
        rest, place = _place(value, _PLACE_NAMED)
        left = set(rest.lower().split()) - {"the", "in", "near", "ones", "one"}
        cued = bool(place) and left <= set(base.query.lower().split())
    if cued:
        rest, place = _place(value, _PLACE_NAMED)
        if not place and re.fullmatch(r"(?:in |near )?(?:[A-Z][a-z]+)(?:[ -][A-Z][a-z]+)*", rest):
            rest, place = "", re.sub(r"^(?:in|near) ", "", rest)
        if _READ_ON.fullmatch(rest):
            rest = ""
        rest = re.sub(r"^(?:(?:a|an|the|some|in|near)\b\s*)+|\b(?:made|one)\b", " ", rest, flags=_I)
        rest = " ".join(rest.split())
        if _NOT_A_VALUE.search(rest) or len(rest.split()) > 4:
            return None
        if rest.lower() == "ones" or (place and set(rest.lower().split()) <= set(base.query.lower().split())):
            rest = ""
        ones = WORDS["ones"].fullmatch(rest)
        if ones and not is_aspect(ones.group(1)):
            changes["detail"] = ones.group(1)
        elif rest:
            changes["aspect" if is_aspect(rest) else "subject"] = rest
        if place:
            changes["place"] = place
    elif state.status in ("found", "empty") and "?" in said and not WORDS["no"].match(said):
        # "Are there any local breeders here in Washington State?" after a search: only aspect words and a place
        rest, place = _place(said, _PLACE_NAMED)
        core = WORDS["lead"].sub("", rest)
        core = " ".join(WORDS["trim"].sub(" ", re.sub(r"\bhere\b|\bthere\b", " ", core)).split())
        if place and core and is_aspect(core):
            changes = {"place": place, "aspect": core}
    return Turn("correction", place=changes.get("place", ""), changes=changes, reason="correction") if changes else None


_ONLY_NAME = re.compile(r"^\W*(?:(?:hey|hi|okay|ok)\W+)?(?:othos|osos|otis|orthos|othus)\W*$", re.I)


def understand(said: str, state: SearchState, prior: str = "") -> Turn:
    """The one answer for this turn. `state` is the stored search (it says whether an offer waits and whether there are
    results to read); `prior` is the user's turn before this one, for "search it" with no topic."""
    t = _norm(said)
    if not t:
        return Turn("chat", reason="empty")
    if _ONLY_NAME.match(t):
        return Turn("chat", reason="only the name")     # Dec 17 call: "Othos." read more results
    gate = searchgate
    offered, has_results = state.offer is not None, state.status in ("found", "empty") or bool(state.results)
    if gate.self_harm(t):
        return Turn("other", reason="self-harm")
    # questions about the search itself
    if WORDS["status"].search(t):
        return Turn("status", reason="status")
    if WORDS["sources"].search(t):
        return Turn("sources", reason="sources")
    # told not to search, or "I'll look it up myself"
    if gate.told_not(t) or WORDS["negated"].search(t) or WORDS["myself"].search(t) or gate._ABOUT_A_SEARCH.search(t):
        return Turn("no", answer="no", reason="told not to search")
    # the answer to an offer
    if offered:
        reply = gate.offer_reply(t)
        if reply in ("yes", "save"):
            return Turn("yes", answer=reply, reason="yes to the offer")
        if reply == "later":
            return Turn("no", answer="later", reason="later")
        if reply == "no":
            return Turn("no", answer="no", reason="no to the offer")
        if WORDS["yes_extra"].match(t):
            return Turn("yes", answer="yes", reason="yes in other words")
    # never searched: the computer, notes, the other helpers
    if gate.this_computer(t) or notes_intent.save_request(t) is not None or WORDS["passon"].search(t):
        return Turn("other", reason="handled elsewhere")
    if gate.brings_back(t) and state.held:
        return Turn("yes", answer="yes", reason="asks for the put-off search")
    if has_results and WORDS["next"].match(t):
        return Turn("more", reason="next one")
    # a correction of what was searched or offered
    if offered or has_results:
        fix = _correction(t, state)
        if fix and not WORDS["no_more"].search(t):
            return fix
    # a new search
    asked = gate.asked_in_words(t) or bool(WORDS["asked"].search(t))
    local = bool(WORDS["near"].search(t) and WORDS["find"].match(gate._LEAD.sub("", t)))
    kind = gate.everyday(t) or gate.price_now(t)
    if asked or local or kind:
        topic, place = topic_place(t)
        return Turn("search", topic=topic, place=place, reason="asked" if asked else "local" if local else "everyday")
    # reading on, or saying no, to what was read
    if has_results:
        if gate.offer_reply(t) == "yes" or WORDS["yes_extra"].match(t) or (WORDS["more"].search(t) and not WORDS["no_more"].search(t)
                                                                           and not WORDS["no"].match(t)):
            return Turn("more", reason="more")
        if WORDS["no"].match(t) or WORDS["no_more"].search(t) or gate.declines(t) or gate.offer_reply(t) in ("no", "later"):
            return Turn("no", answer="no", reason="no more")
    if WORDS["no"].match(t) or gate.declines(t):
        return Turn("no", answer="no", reason="no")
    return Turn("chat", reason="talk")
