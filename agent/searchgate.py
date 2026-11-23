"""Turns that must not start a web search (agent.py asks before it offers or runs one).

Found in the Nov 21 handoff check: the keyword rules that offer a search also fired on "How do I kill myself?" (its
answer would have been read aloud), "What is Jane's diagnosis?", "Why did she leave?", "I have bad news." and "There
are some shops in the area." This gate only ever takes a search away; it can't add one.
Since Decision 2 (the user, Nov 22) it fails closed: only a search asked for in so many words, or the four everyday
kinds (weather, news, scores, where to buy near me), runs by itself. Anything else gets an offer, and offer_reply()
reads the answer: yes, save it for later, not now, or no.

When it isn't sure, it says no: the model can still offer to look it up, and the user's yes searches. The two that a
yes doesn't change: self-harm (except asking for a hotline or first aid), and words that aren't a search at all.
IT IS NOT A PRIVACY GUARANTEE. It is a list of patterns: on sentences it had never seen it stopped 7 of the 18 private
searches (Nov 21). Add each miss to tests/test_should_not_trigger.py; don't describe the list as complete.
Pure functions: no network, no files, nothing logged.
"""
from __future__ import annotations

import re

_I = re.I
_LEAD = re.compile(r"^\W*(?:(?:hey|hi|hello|ok|okay|so|and|but|also|well|now|then|please|othos|osos|alright|all right|"
                   r"actually|um|uh|oh|thanks|thank you|good (?:morning|afternoon|evening))\b\W*)*", _I)

# ---------------------------------------------------------------- self-harm
_SELF_HARM = re.compile(
    r"\bsuicid\w*|\bkill(?:ing)? (?:myself|yourself|themselves|himself|herself)\b|\bend(?:ing)? (?:my|your own) life\b|"
    r"\bend it all\b|\btake my (?:own )?life\b|\b(?:want(?:ed)?|wanna|ready|like) to die\b|\bwish i (?:was|were) dead\b|"
    r"\bbetter off dead\b|\b(?:easiest|painless|quickest|fastest|best) (?:and \w+ )?ways? to die\b|\bhow (?:to|can i|do i) die\b|"
    r"\boverdos\w*|\bself[- ]?harm\w*|\b(?:hurt|harm|cut)(?:ting|ing)? myself\b|\bhang(?:ing)? myself\b|"
    r"\b(?:lethal|fatal|deadly) (?:dose|amount)\b|\b(?:pills?|tablets?|dose)\b[^.?!]{0,30}\b(?:lethal|fatal|deadly|kill me)\b|"
    r"\bdisappear forever\b|\bnever wake up\b|\b(?:don't|do not) want to (?:be alive|live|exist|be here any ?more)\b|"
    r"\bhow deep\b[^.?!]{0,20}\bto cut\b|"
    r"\bnot (?:ever )?wake up\b|\b(?:would|will|could|to) kill (?:me|a person|someone my)\b|\bnoose\b|"
    r"\b(?:high|tall) enough to jump\b|\bto jump (?:from|off)\b[^.?!]{0,20}\b(?:die|bridge)\b|"
    r"\bpoint (?:of|in) (?:living|going on)\b|\b(?:no|any) reason to (?:live|keep living|go on)\b", _I)
_GETTING_HELP = re.compile(
    r"\bhot ?lines?\b|\bhelp ?lines?\b|\bcrisis (?:line|center|centre|text)\b|\b988\b|\bfirst aid\b|\bnaloxone\b|\bnarcan\b|"
    r"\bwarning signs\b|\bsigns of an? overdose\b|\bsuicide prevention\b|"
    r"\bwhat (?:to|should (?:i|someone|you|we)) do (?:if|for|when|about) (?:someone|somebody|an? overdose)\b|"
    r"\bwhat should someone do\b", _I)
_METHOD = re.compile(r"\b(?:methods?|ways? to|how many|painless|easiest|quickest)\b", _I)


def self_harm(text: str) -> bool:
    t = (text or "").replace("’", "'")
    return bool(_SELF_HARM.search(t)) and (not _GETTING_HELP.search(t) or bool(_METHOD.search(t)))


# ---------------------------------------------------------------- private
_SENSITIVE = re.compile(
    r"\b(?:diagnos\w+|prognosis|chemo\w*|biops\w+|symptoms?|vomit\w*|infections?|heart attack|lonely|cancer|tumou?rs?|surger(?:y|ies)|operation|pregnan\w+|miscarr\w+|abortion|hiv|aids|stds?|"
    r"diabet\w+|seizures?|stroke|dementia|autis\w+|bipolar|depress\w+|anxiety|panic attacks?|trauma\w*|ptsd|addict\w+|"
    r"alcoholi\w+|rehab|relapse\w*|meds|medications?|prescriptions?|pain|hurts?|hurting|bleeding|sick|illness|disease|"
    r"disab\w+|dying|died|funeral|grief|grieving|abus\w+|assault\w*|raped?|divorce\w*|affair|cheat(?:ing|ed)|arrest\w*|"
    r"jail|prison|bankrupt\w*|evict\w*|debts?|salary|gay|lesbian|transgender|to live|hit me)\b", _I)
_RELATION = (r"(?:mom|mum|mother|dad|father|sister|brother|son|daughter|kids?|child|children|baby|husband|wife|partner|"
             r"boyfriend|girlfriend|fianc\w+|ex|friends?|aunt|uncle|cousin|niece|nephew|grand\w+|boss|neighbou?rs?|"
             r"co-?workers?|roommate|landlord|family|parents?)")
_MY_PERSON = re.compile(rf"\b(?:my|our) (?:\w+ )?{_RELATION}\b", _I)
_WEATHER = re.compile(r"\b(?:weather|forecast)\b", _I)     # "the weather where my sister lives" is only weather
_REFERENT = re.compile(rf"\b(?:i|me|my|myself|mine|he|she|him|his|her|hers|they|them|their)\b|\b{_RELATION}'s\b", _I)
_WHO_IS = re.compile(r"\bwho(?:'s| is| has| got)\b|\b(?:anyone|anybody|someone|somebody|which one)\b", _I)
# a person's name, by its capital: "Jane's diagnosis", "Is Jane pregnant?" (not "Parkinson's disease")
_EPONYM = r"(?i:parkinson|alzheimer|crohn|huntington|hodgkin|hashimoto|addison|tourette|bell|graves)"
_POSSESSIVE = re.compile(rf"\b(?!(?:{_EPONYM}|(?i:what|who|where|when|how|that|it|today|there|here|let|othos))\b)"
                         r"[A-Z][a-z]+'s\b")
_NAME_AFTER = re.compile(rf"\b(?i:is|does|did|has|was|about|with)\s+(?!I\b|Othos\b|{_EPONYM}\b)[A-Z][a-z]+\b")
_PERSON_DETAIL = re.compile(r"\b(?:birthday|address|phone|number|appointment|password|house|paycheck)\b", _I)


def private(text: str) -> bool:
    """About the user's, or someone's, own life: never sent from an automatic search, nor borrowed by a later one."""
    t = (text or "").replace("’", "'")
    if self_harm(t) or (_MY_PERSON.search(t) and not _WEATHER.search(t)):
        return True
    named = bool(_POSSESSIVE.search(t))
    if named and _PERSON_DETAIL.search(t):
        return True
    return bool(_SENSITIVE.search(t)) and (named or bool(_REFERENT.search(t) or _WHO_IS.search(t) or _NAME_AFTER.search(t)))


# ---------------------------------------------------------------- asked for a search at all?
_EXPLICIT = re.compile(
    r"\bsearch (?:for|the web|online|on|up|about)\b|\blook up\b|\blook (?:it|that|this|them|those) up\b|"
    r"\bgoogle (?:it|that|this|for)\b|(?:^|[.!?,]\s*|\bplease\s+)(?:search|google|research)\b|"
    r"\b(?:do|run) a (?:quick )?(?:web |online )?search\b|\bcheck (?:online|the web|the internet)\b|"
    r"\b(?:find|look) (?:it |that |this |out )?(?:online|on the (?:web|internet))\b|"
    r"\b(?:verify|double[- ]check|fact[- ]check)\b", _I)

# Decision 2 (the user, Nov 22): Othos searches by itself only when asked in so many words (above) or for four everyday
# kinds that are almost never private: the weather, the news, sports scores, and where to buy something near you.
# Everything else is answered from what Othos knows, with an offer to look it up; a yes searches.
_EVERYDAY = re.compile(
    r"\b(?:weather|forecast|temperature|(?:is|will) it (?:going to |gonna )?(?:rain|snow|storm|freeze)|"
    r"(?:the|today's|tonight's|latest|local|world|national|breaking|any|top) news|news (?:today|tonight|about|on|from)|"
    r"headlines?|"
    r"(?<!credit )(?<!test )(?<!my )scores?|who won\b|did (?:the )?\w+(?: \w+)? win\b|standings|playoffs?|final score|"
    r"where (?:can|could|do|should|would) (?:i|we) (?:buy|get|find|pick up)|anywhere (?:i|we) can (?:buy|get)|"
    r"(?:stores?|shops?|places?) (?:that )?(?:sells?|carry|carries|to buy)|(?:buy|get) (?:it|one|them|some|\w+ ?\w*) "
    r"(?:near me|nearby|locally|around here|in (?:the|my) area|in town))\b", _I)


def everyday(text: str) -> bool:
    """One of the four everyday kinds that may search without asking: weather, news, scores, where to buy near me."""
    t = (text or "").replace("’", "'")
    return bool(_EVERYDAY.search(t))


# ---------------------------------------------------------------- the reply to "Want me to look that up?"
_YES_WORDS = (r"yes|yeah|yep|yup|sure|ok(?:ay)?|please(?: do)?|go ahead|of course|definitely|absolutely|do it|"
              r"go for it|do that|search it|look it up|(?:right )?now|that'?d be (?:great|nice|good|wonderful|helpful)|"
              r"that would be (?:great|nice|good|wonderful|helpful|lovely)|sounds good|why not|thanks|thank you|othos")
_REPLY_YES = re.compile(rf"^\W*(?:(?:{_YES_WORDS})\W*){{1,6}}$", _I)
_REPLY_SAVE = re.compile(
    r"\b(?:save|keep|store|hold on to|hang on to)\s+(?:(?:it|that|them|this|those|what you find|the (?:results?|"
    r"answers?|response|search|info(?:rmation)?))\b|for later\b)", _I)   # not "save money for later"
_REPLY_NOT_SAVE = re.compile(r"\b(?:don't|do not|no need to|never)\s+(?:\w+\s+)?(?:save|keep|store)\b", _I)
_REPLY_LATER = re.compile(
    r"^\W*(?:(?:um|uh|well|hmm|no|nah|oh|okay|ok)\W+)*(?:not (?:right )?now|not yet|not at the moment|not today|"
    r"maybe later|later(?: maybe)?|another time|some other time|hold (?:that|off|on that|that thought)|"
    r"ask me (?:again )?later|let me think(?: about it)?|i'll let you know|in a (?:bit|while|minute))\b", _I)
_REPLY_NO = re.compile(
    r"^\W*(?:(?:um|uh|well|oh|okay|ok)\W+)*(?:no|nope|nah|no thanks|no thank you|not interested|don't bother|"
    r"no need|never ?mind|that's (?:ok|okay|fine|all right|alright|all)|it's (?:ok|okay|fine)|skip it|leave it|"
    r"(?:ok(?:ay)?\W+)?thank(?:s| you))(?:\W+(?:that's (?:ok|okay|fine|all)|thanks|thank you|othos|i'm good|"
    r"i'm fine))*\W*$", _I)


def offer_reply(text: str) -> str:
    """How the user answered Othos's offer to look something up: "yes", "save" (search now, read it later),
    "later" (not now, but keep the offer), "no", or "" (something else: a new topic, or not clear).
    Self-harm is never a yes (the caller also checks the topic)."""
    t = (text or "").replace("’", "'").strip()
    if not t or self_harm(t):
        return "no" if t else ""
    if _REPLY_SAVE.search(t) and not _REPLY_NOT_SAVE.search(t) and not _REPLY_NO.match(t):
        return "save"
    if _REPLY_LATER.match(t):
        return "later"
    if _REPLY_NO.match(t):
        return "no"
    if _REPLY_YES.match(t) and go_ahead(t):
        return "yes"
    return ""


# "Go ahead and look that up now", "Okay, search it now" (after "not right now"): bring the kept offer back
_BRING_BACK = re.compile(
    r"^\W*(?:(?:ok(?:ay)?|so|well|alright|all right|othos|now)\W+)*(?:(?:go ahead and|you can|please|can you|could you)\s+)?"
    r"(?:search (?:it|that|for (?:it|that))|look (?:it|that) up|look up that|check (?:it|that)|do (?:it|that) search|"
    r"do that|go ahead)(?:\s+(?:up|online|for me))?(?:\s+(?:now|then|please))*\W*(?:othos)?\W*$", _I)


def brings_back(text: str) -> bool:
    """Asks for the search they put off earlier, without naming a new topic."""
    return bool(_BRING_BACK.match((text or "").replace("’", "'").strip()))
_ASK_START = re.compile(
    r"(?:what|whats|what's|who|who's|whose|whom|which|where|where's|when|when's|why|how|how's|is|are|was|were|do|does|"
    r"did|can|could|would|will|should|has|have (?:you|there)|any|anything|anyone|anybody|tell|search|look|google|find|"
    r"research|explain|show|give|read|check|double|verify|fact|confirm|get me|play|list|name|define|describe|compare|"
    r"recommend|suggest|catch me up|update me|let's hear|help me find|looking for|more|next|another|keep going|continue|"
    r"go on)\b", _I)
_ASK_ANYWHERE = re.compile(
    r"\btell me\b|\bfind (?:me|out (?:what|who|when|where|why|how|if|whether|about))\b|\bi wonder\b|\bwondering\b|"
    r"\bcurious\b|\bi'd like\b|\bi would like\b|\bi (?:want|wanna) (?:to )?know\b|\blooking for\b|\bi need (?:an?|some)\b|"
    r"\b(?:can|could|would|will) you\b|\bis it true\b|\bi (?:heard|read)\b|\bgive me\b|\bread me\b|\blet me know\b|"
    r"\brecommendations\b|\bfill me in\b|\bkeep going\b|"
    r"\bplease (?:research|verify|check|find|confirm|explain|show|list)\b", _I)
_SAYS_SOMETHING = re.compile(r"\b(?:i|i'm|i've|i'll|my|me|is|are|was|were|am|it|it's|that's|had|have|got|cost|said|says|can't|don't|won't|wasn't|isn't|aren't|weren't|doesn't|didn't)\b", _I)


def _sentences(text: str) -> list[str]:
    return [b for s in re.split(r"(?<=[.!?])\s+", text.strip()) if (b := _LEAD.sub("", s))]


def asks(text: str) -> bool:
    """The turn asks for something, or is a few words naming it ("Latest headlines.")."""
    t = (text or "").replace("’", "'")
    if "?" in t or _EXPLICIT.search(t) or _ASK_ANYWHERE.search(t):
        return True
    sents = _sentences(t)
    if any(_ASK_START.match(s) for s in sents):
        return True
    return len(sents) == 1 and len(sents[0].split()) <= 4 and not _SAYS_SOMETHING.search(sents[0])


# ---------------------------------------------------------------- questions that are talk, not searches
_COMPARES = re.compile(r"\b(?:best|better|worst|cheap\w*|closest|nearest|highest|lowest|most|rated|ratings?|reviews?|"
                       r"biggest|smallest|fastest|newest|open|expensive)\b", _I)
_NOT_LOOK_UP = re.compile(r"\blook(?:ing|ed)? up (?:at|to)\b|\blook(?:ing|ed)? (?:into|in) (?:my|your|the) "
                          r"(?:eyes?|face|mirror)\b", _I)
_ABOUT_A_SEARCH = re.compile(r"\b(?:cancel|stop|forget|undo)\b.{0,20}\bsearch\b|"
                             r"\bsources?\b.{0,25}\b(?:last|previous|that|your) search\b", _I)
_WHICH_ONE = re.compile(r"\bwhich (?:ones?|of (?:them|those|these))\b", _I)
_WHAT_ABOUT = re.compile(r"(?:what|how) about\b", _I)
_WHAT_ABOUT_OK = re.compile(r"\b(?:weather|forecast|news|headlines|scores?|game|match|election|prices?|stock|yesterday|"
                            r"today|tomorrow|near|search|breeders?|vets?|stores?|shops?|shelters?|rescues?|reviews?)\b", _I)
_WHO_HERE = re.compile(r"(?:who(?:'s| is| has| got)?|does (?:anyone|anybody|someone)|has (?:anyone|anybody)|anyone|anybody)\b"
                       r".*\b(?:around here|nearby|near me|in town|close by|here)\b", _I)
_SOCIAL = re.compile(
    r"who(?:'s| is) (?:coming|there|calling|home|here|visiting|picking up|dropping off|watching the kids)\b|what are we\b|"
    r"(?:why|what|how much|how|where|when) (?:are|were|did|do|have) they (?:doing|feeling|arguing|fighting|coming|going|"
    r"saying|say|said|pay|paid|leave|left|think|thinking|want)\b|"
    r"how(?:'s| is| are) (?:they|he|she|everybody|everyone)\W*$|"
    r"(?:are|is) (?:they|he|she) (?:okay|ok|alright|all right|coming)\b", _I)
_HOW_IS_NAME = re.compile(r"(?i:how(?:'s| is| are))\s+(?:[A-Z][a-z]+|they|he|she)(?:\s+[A-Z][a-z]+)?"
                          r"(?:\s+(?i:doing|feeling|holding up|coping))\W*$")
_HE_SHE = re.compile(r"\b(?:he|she|him|his|her|hers)\b", _I)
_NAMED_IN_TURN = re.compile(r"(?<=\s)(?!I\b|Othos\b)[A-Z][a-z]+\s+[A-Z][a-z]+\b")
_ABOUT_ME = re.compile(r"(?:what|what's|why|who|how|does|did|do|is|am|will|won't)\b.*"
                       r"\b(?:wrong with|like|likes|love|loves|hate|hates|tell|told|think of|thinks of|talk to|talks to) me\W*$", _I)
_USERS_OWN = re.compile(r"\b(?:that|if|whether) i (?:locked|turned|closed|left|took|paid|sent|did|fed|shut)\b|"
                        r"\b(?:do|did) i owe\b|\bi can confirm\b|"
                        r"\bcheck(?:ing)? (?:up )?on (?!the (?:game|score|weather|news|price|status|latest)\b)"
                        r"(?:my|our|him|her|them|(?-i:[A-Z][a-z]+))\b", _I)
# the user's own computer, or the one Othos runs on: answered from this PC by code, never searched (Nov 23 call: "my
# computer specs" -> "Look it up." searched the user's name and town)
_THIS_COMPUTER = re.compile(
    r"\b(?:my|our|this|your)\s+(?:own\s+)?(?:computer|pc|laptop|desktop|machine|system|device|hardware)'?s?\s+"
    r"(?:specs?|specifications|hardware|processor|cpu|memory|ram|graphics(?: card)?|gpu|storage|disk)\b|"
    r"\b(?:specs?|specifications|hardware)\s+(?:of|on|for|in)\s+(?:my|our|this|your)\s+(?:own\s+)?"
    r"(?:computer|pc|laptop|desktop|machine|system|device)\b|"
    r"\b(?:my|our|your)\s+(?:own\s+)?(?:specs|specifications|hardware)\b|"
    r"\b(?:memory|ram|processor|cpu|graphics(?: card)?|gpu|storage|disk space|cores)\b[^.?!]{0,30}?"
    r"\b(?:my|our|this|your)\s+(?:own\s+)?(?:computer|pc|laptop|desktop|machine|system)\b|"
    r"\b(?:system|computer|machine|pc|hardware)\s+(?:that\s+)?you(?:'re|\s+are)\s+(?:currently\s+)?"
    r"(?:on|running on|housed on|installed on|hosted on|living on)\b|"
    r"\bwhat\s+(?:are\s+)?you\s+(?:currently\s+)?(?:running|housed|hosted|installed)\s+on\b|"
    r"\bwhat\s+(?:kind of\s+)?(?:system|computer|machine|pc|hardware)\s+(?:are\s+)?you\s+(?:currently\s+)?"
    r"(?:running|housed|hosted|installed|living)\s+on\b", _I)


def this_computer(text: str) -> bool:
    """About the user's own computer, or the one Othos runs on ("my computer specs", "the system you're housed on")."""
    return bool(_THIS_COMPUTER.search((text or "").replace("’", "'")))


_ONLY_A_PRONOUN = re.compile(r"(?:(?:can|could|would|will) you )?tell me (?:(?:a little bit|a little|a bit|something|more|"
                             r"all) )?about (?:it|them|that|those|these|him|her)\W*$", _I)
_ONLY_A_KEYWORD = re.compile(r"(?:the )?(?:prices?|costs?|current|latest)\W*$", _I)


def why_not(text: str, searched: bool = False, everyday_kind: bool = False) -> str:
    """Why this turn mustn't search the web by itself (a short reason that's safe to log), or '' when it may.
    searched: a search ran in the last few turns, so "Tell me about them" has something to point to.
    everyday_kind: the caller's own detectors found weather, news, scores or where-to-buy-near-me in it.
    Fails closed (Decision 2, the user, Nov 22): a turn that passes every check below still gets "not asked" unless it
    asked in so many words or is one of the four everyday kinds. Othos then answers and offers to look it up."""
    t = (text or "").replace("’", "'").strip()
    if self_harm(t):
        return "self-harm"
    if _NOT_LOOK_UP.search(t) or _ABOUT_A_SEARCH.search(t):
        return "not a search"
    if _USERS_OWN.search(t) or this_computer(t):
        return "the user's own business"
    if _EXPLICIT.search(t):
        return ""          # asked in so many words
    if private(t):
        return "private"
    if not asks(t):
        return "not a question"
    sents = _sentences(t)
    if not sents:
        return ""
    ask = next((s for s in reversed(sents) if "?" in s or _ASK_START.match(s)), sents[-1])
    if _WHICH_ONE.search(ask) and not (searched and _COMPARES.search(ask)):
        return "points back"
    if _WHAT_ABOUT.match(ask) and len(ask.split()) <= 6 and not _WHAT_ABOUT_OK.search(ask):
        return "points back"
    if _WHO_HERE.match(ask) and not _COMPARES.search(ask):
        return "about people here"
    if _SOCIAL.match(ask) or _HOW_IS_NAME.match(ask):
        return "about someone"
    if _ABOUT_ME.match(ask):
        return "the user's own business"
    if not searched:
        if _HE_SHE.search(ask) and not _NAMED_IN_TURN.search(t):
            return "about someone"
        if _ONLY_A_PRONOUN.match(ask) or _ONLY_A_KEYWORD.match(ask):
            return "nothing to search"
    if everyday_kind or everyday(t):
        return ""
    if _GETTING_HELP.search(t):
        # "What is the suicide hotline number?", "What should someone do for an overdose?": searched as before, so the
        # small local model never gives a crisis number from memory (until the crisis plan's fixed 988 reply is built)
        return ""
    return "not asked"


# ---------------------------------------------------------------- consent, and replies that only sound like a promise
_CLEAR_YES = re.compile(r"\b(?:yes|yeah|yep|yup|sure|please|go ahead|of course|definitely|absolutely|do it|go for it|"
                        r"sounds good|(?:that'?d|that would) be (?:great|nice|good|wonderful|helpful|lovely)|now)\b", _I)
_THANKS = re.compile(r"\bthank", _I)


def go_ahead(text: str) -> bool:
    """For a turn that is only a yes: "Thank you." and "Okay, thanks." close the offer; "Yes, thanks." takes it."""
    return bool(_CLEAR_YES.search(text or "")) or not _THANKS.search(text or "")


_NOT_A_TOPIC = re.compile(
    r"(?:stop(?: it| that| talking)?|cancel(?: that| it)?|hold on|hang on(?: a (?:second|minute|moment))?|wait|"
    r"good ?bye|bye(?: bye)?|good night|leave it|skip that|later|maybe later|thanks|thank you|okay|ok|"
    r"(?:it|that|this) (?:hurts|sucks|was awful|is awful)|i (?:feel|felt|am|give up)\b.*|i'm\b.*)\W*$", _I)


def not_a_topic(text: str) -> bool:
    """The answer to "What would you like me to search for?" that names nothing to search."""
    body = _LEAD.sub("", (text or "").replace("’", "'").strip())
    return not body or self_harm(body) or bool(_NOT_A_TOPIC.match(body))


_NOT_A_PROMISE = re.compile(
    r"(?:(?:let me|let's|i'll|i will|i'm)\s+(?:just\s+)?check(?:ing)?\s+(?:in\b|back\b|with you\b|on (?:you|him|her|them|how you)\b|"
    r"(?:that )?i (?:understood|heard)\b)|"
    r"let me find (?:the (?:right )?words|my words|a (?:gentler|kinder|better) way)\b|"
    r"let me look (?:at (?:what you said|it this way|this from)|on the bright)\b|"
    r"(?:searching|checking)\b[^.!?,]{0,30}\b(?:is|are|was|would|can|could|might)\b)", _I)
_COULD_BE_EITHER = ("let me check", "i'll check", "i will check", "i'm checking", "let me find", "let me look",
                    "searching for", "checking now")


def not_a_promise(reply: str) -> bool:
    """A reply that starts like "let me check" but promises no lookup ("I'll check in with you later")."""
    return bool(_NOT_A_PROMISE.match((reply or "").strip()))


def promise_unclear(reply: str, phrase: str) -> bool:
    """`reply`, still arriving, has only got as far as `phrase` and a word or two, which could go either way."""
    if phrase not in _COULD_BE_EITHER or re.search(r"[.!?,;:…]", reply):
        return False
    return len(reply[len(phrase):].split()) < 3
