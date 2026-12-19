"""What the user wants done with notes, from their own words, whatever order they come in. Pure functions: nothing is read
or written here (agent.py does that). A note is the turn with the request taken out, so "I have a dentist appointment next
Tuesday. Can you make a note and save that?" and "Save that I have a dentist appointment next Tuesday" give the same note
(Nov 25 call: only a request said first was known, and the appointment wasn't saved three times running)."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta

from othos_common import sentences as _sentences

_I = re.I
# Swearing and tags that don't change what is asked ("the bloody dentist", "when the hell is", "stick that in, would you",
# "mate"): taken off first, so one pattern covers every register. A Bloody Mary stays.
_SWEAR = re.compile(
    r"\b(?:jaysus|jesus,? mary and joseph|in the name of (?:god|jaysus)(?= )|fec?k(?:ing|in'?)|shite(?=,)|feck it(?: anyway)?(?=,)|bloody (?:hell|nora)|blimey(?: o'reilly)?|(?:bollocks|bugger(?: it| me)?|sod it|arse)(?=,)|arsing|poxy|(?:god ?)?dam+n? ?it|holy (?:shit|crap|hell|cow)|jesus(?: h\.?)?(?: christ)?|son of a bitch|what the (?:hell|fuck|heck)(?=,)|"
    r"(?:mother ?)fuck\w*|(?:dumb|stupid|sorry|lame|bull)[- ]?(?:ass|shit)|for (?:fuck|christ|god|heaven|pete)'?s'? sake|(?:the|in) (?:bloody )?(?:hell|fuck|heck)(?= )|on earth(?= )|"
    r"bloody(?! mary)|bleeding|sodding|flipping|flaming|frigging|freaking|fricking|fucking|fuckin'?|effing|goddamn(?:ed)?|"
    r"god ?damn|damn(?:ed)?|darn(?:ed)?|bleedin'?|ruddy|blasted)\b,?\s*", _I)
_THING = re.compile(r"\b(that|this) (?:shit|crap|stuff|lot|bugger|thing|one)\b", _I)
_TAG = re.compile(
    r",?\s*\b(?:(?:would|will|could|can) (?:you|ya|yer)(?: (?:please|mate|love))?|please|mate|love|dear|dude|bro|bud|pal|yeah|yep|innit|"
    r"right|okay|ok|eh|ta|cheers|thanks|thank you|y'know|you know|like|so|at all(?: at all)?|so (?:it is|you will|i do|there is)|now so|"
    r"(?:(?:would|will) )?(?:you|ye)(?= so\b))\s*(?=[.?!]|$)", _I)
# "me ma", "in me notes": "me" for "my" (Irish, northern English); not "remind me to", "save me some"
_ME = re.compile(r"(?P<b>\b(?:in|on|to|is|of|at|it|and|put|log|for|with|save|that|about|after missing|i forget)\s|'s\s)me (?!(?:to|that|a|an|the|please|and|or|some|when|about|"
                 r"what|how|if|now|later|so|for|in|on|at|with|by|of|it|too|there|when|know|see|go|off|up|down|out|then|again|first|soon|today|tonight|tomorrow|right|anyway|instead|quick|quickly|real)\b)(?=[a-z])", _I)


def plain(text: str) -> str:
    """The turn without swearing and tags, for reading what is asked; a tag's question mark goes with it."""
    t = (text or "").replace("\u2019", "'")
    t = _THING.sub(r"\1", _SWEAR.sub("", t))
    t = re.sub(r"\b(?:will|would|can|could) ya\b", "will you", re.sub(r"\bgive us\b", "give me", re.sub(r"\bmake us\b", "make me", t, flags=_I),
                                                                  flags=_I), flags=_I)
    t = re.sub(r"\b(will|would|can|could) ye\b", r"\1 you", re.sub(r"\bfor us\b", "for me", t, flags=_I), flags=_I)
    t = _ME.sub(r"\g<b>my ", t)
    t = re.sub(r"\bwhat was it (?:that )?i said\b", "what did i say", re.sub(r"\bwhen is it my (.+?) is\b", r"when is my \1", t, flags=_I), flags=_I)
    t = re.sub(r"\bi'm (?:only )?after (making|booking|getting|arranging)\b",
               lambda m: {"making": "I've made", "booking": "I've booked", "getting": "I've got", "arranging": "I've booked"}[m.group(1).lower()], t, flags=_I)
    t = re.sub(r",\s*will you,\s*", " ", t, flags=_I)
    for _ in range(3):
        t = re.sub(_TAG.pattern + r"\?", ".", t, flags=_I)       # "in the notes, yeah? Vet's at four": not a question
        t = _TAG.sub("", t)
    t = re.sub(r"\b(what|when|who|where)'d i\b", r"\1 did i", t, flags=_I)
    return re.sub(r"\s{2,}", " ", re.sub(r"\s+([,.!?])", r"\1", t)).strip()


_LEAD = re.compile(
    r"^\W*(?:(?:hey|hi|hello|ok(?:ay)?|so|and|oh|um+|uh+|well|also|othos|alright|all right|now|yes|yeah|sure|please|actually|"
    r"right|oi|mate|love|dude|ugh|christ|blimey|oh crap|crap|shit|damn|y'all|by the way|before i forget|i (?:nearly|almost) forgot|one more thing|that reminds me|while (?:we're|you're|i'm) (?:at it|doing (?:that|this|it)|"
    r"on (?:it|the subject)|ah here|ah|sure look|sure|right so|well now|be a (?:good )?\w+ and))\b\W*)+", _I)
_ASK = (r"(?:(?:can|could|would|will|won't) you (?:please |just |also |mind )?|i(?:'d| would) like you to |i (?:want|need) you to |"
        r"(?:go ahead and|make sure (?:you|to)|be sure to|better|you'?d better|do me a favou?r(?: and|,)|be a (?:good )?(?:dear|love|star|pet|lad|girl|man|sport)(?: and|,)|would you (?:ever|go on and) |go on and|"
        r"(?:would you )?be so kind as to|would you mind|fancy|mind you|possibly|please|just|let's) )*")
_WHERE = r"(?: (?:down|(?:in(?:to)?|on) (?:my|the|your|there) ?(?:notes?|list|diary)?|to (?:my|the|your) notes?|as a note|for (?:me|later)|please|now|there|too|somewhere))*"
_THIS = r"(?:that|this|it|them|those|that one|this one|that down|this down|it down)"
# a request with its note after it: "make a note that ...", "remember I ...", "remind me to ...", "add to my notes that ..."
_FORWARD = re.compile(
    r"(?<![\w'])" + _ASK + r"(?:"
    r"(?:make|making|take|taking|save|saving|add|adding|write|writing|leave|keep|keeping|give|set) (?:me )?(?:a |another )(?:quick |mental )?"
    r"(?:note|reminder|nudge)(?: (?:to|for) (?:my)?self)?(?: for me)?(?: (?:of|about|saying|that says))?|"
    r"(?:make|write|take|add|put|jot|note|log|stick|pop|chuck|bung|shove|whack|stuff|throw)\w* (?:it |this |that )?"
    r"(?:down|(?:in|to|on) (?:my|the|your) (?:notes?|list|diary))(?: there)?(?: for me)?(?:,? (?:that|this))?|keep in mind(?= (?:that|my|the|i)\b)|"
    r"(?:write|writing|jot|jotting|take|taking|put|putting) (?:this|that|it) down|(?:write|writing|jot|jotting|put|putting) down|"
    r"(?:quick |mental )?note to (?:my)?self(?! (?:by|is|was|are|were|means|sounds|has|care|esteem)\b)|note(?= that\b)|note down|"
    r"remember(?:ing)?(?: now)?(?= (?:that|this)\b)|remember(?= (?:i|i'm|i've|my|we|our|he|she|they)\b)|remember(?=:)|remember for me(?=,? (?:that|i|i'm|i've|my|the)\b)|"
    r"put (?:a note|it) in(?: (?:my|the|your) notes?)?(?= that\b)|save(?= that (?:the|my|our|your|his|her|their|i|i've|i'm|i'll|we|we've|he|she|they|it's|there's)\b)|"
    r"remember(?= the\b[^.?!]*(?:'s|\b(?:is|are|was|has|have|needs?|goes|go|comes?|gets?|ends?|starts?|opens?|closes?|due|at|on|said|says|told|thinks|reckons|moved|went|changed)\b))|"
    # "Remember Dev's allergic to nuts.": a name (capital letter) or "everyone", then how things are or will be; never
    # "was", so a memory ("Remember Dallas was a mess.") isn't a note
    r"remember(?= (?:every(?:one|body)|(?-i:[A-Z])[\w-]*(?:'(?-i:[A-Z])\w*)?)(?:"
    r"(?:'s(?: \w+){0,3}?)? (?:is|are|isn't|has|hasn't|needs|can't|cannot|doesn't|will|won't|likes|loves|hates|prefers|wants|takes|gets|comes|goes|starts|lives|works)\b|"
    r"'s (?:allergic|intolerant|vegetarian|vegan|diabetic|pregnant|not|got|coming|going|picking|bringing|staying|leaving|arriving|moving|visiting|having|getting|taking|collecting)\b))|"
    # speech-to-text drops the capital and the apostrophe: "Remember devs allergic to nuts." (Dec 13 call, refused)
    r"remember(?= (?!(?:any(?:one|body)?|some(?:one|body)?|no(?:body)?|who|being)\b)[\w-]+s? (?:allergic|intolerant|vegetarian|vegan|diabetic|pregnant)\b)|"
    r"(?:save|note|log|store|record) (?:this|that)(?=\s*[:;])|"
    r"don'?t (?:let me )?forget|remind me(?= (?:to|that|about|i|i've|i'm|we|my)\b)|"
    # "Remind me Friday to post the parcel." (talk gauntlet 2, Nov 26); the day goes to the end of the note
    r"remind me(?= (?:on |this |next |first thing )?(?:(?:mon|tues|wednes|thurs|fri|satur|sun)day|tomorrow|tonight|later|"
    r"in the morning|this (?:evening|afternoon|weekend)) to\b)"
    r")\b(?P<sep>\s*[,:;.…]+\s*|\s+[-–—]+\s*|\s+)(?:(?:that|this)\b[:,]?\s+)?", _I)
# a request pointing at what was just said: "can you make a note and save that?", "jot that down", "save it"
_BACK = re.compile(
    r"(?<![\w'])" + _ASK + r"(?:"
    r"(?:(?:make|take|save|add|write) (?:me )?(?:a |another )?(?:quick )?(?:note|reminder)(?: for me)?(?: (?:of|about|for) " + _THIS + r")?"
    r"(?:,? and )?)?(?:(?:save|write|jot|note|keep|put|add|record|store|remember|log) " + _THIS + _WHERE + r")|"
    r"(?:stick|pop|chuck|bung|shove|whack|stuff|get|throw|put) " + _THIS + r" (?:down(?: there)?|(?:in|on)(?:to)? (?:my|the|your) (?:notes?|list|diary)(?: there)?|in there)(?: for me)?|"
    r"don'?t (?:be letting me |let me |you )?forget(?: (?:it|that))?|remind me|"
    r"(?:save|keep|remember|note|write|jot|make a note of) (?:something|a thing|summat)(?: down)?" + _WHERE + r"|"
    r"(?:make|take|save|add|write) (?:me )?(?:a |another )?(?:quick )?(?:note|reminder)(?: (?:of|about|for) " + _THIS + r")?" + _WHERE +
    r")\s*(?=[.?!,;]|$)", _I)
# What stands before a request when it isn't Othos who is told: "I should write that down", "He told me to save that",
# "I put that in my notes already". Not "You need to write that down".
_NOT_OTHOS = re.compile(
    r"(?:(?<!['\w])(?:to|should|could|would|might|must|may|can|will|cannot|gonna|wanna|gotta|i|you|he|she|they|we|it|who|me|him|her|them|us|"
    r"people|everyone|somebody|someone|nobody|no one|did|do|does|not|never|always|often|usually|sometimes|already|(?:i|you|he|she|they|we|it|who) \w+ly|have|has|had|be|been|is|was|"
    r"let|lets|helps?|helped)|'(?:ll|ve|d|s|re|m)|n't|\b(?:told|asked|made|make|makes|let|tell|tells|want|wants|wanted|used|trying|going|had) "
    r"(?:(?:me|him|her|us|them|everyone|you) )?[^,;]*\band)\s*$", _I)
_YOU_DO = re.compile(r"(?<!if )(?<!did )(?<!do )\byou(?:'d|'ll)? (?:need to|have to|got to|gotta|should|can|could|must|might want to|may want to)\s*$", _I)
_I_NEED = re.compile(r"\bi(?:'d| would|'ve)? (?:need to|want to|like to|have to|got to|gotta|ought to|should|better)\s*$|\bi'd\s*$|\blet me\s*$", _I)


def _told(before: str, i_need: bool = False) -> bool:
    """It is Othos who is told to save it; before: the sentence up to the request. i_need: "I need to make a note that ..." counts."""
    return not _NOT_OTHOS.search(before) or bool(_YOU_DO.search(before)) or (i_need and bool(_I_NEED.search(before)))


_WEAK = re.compile(r"^\W*(?:(?:just|please|now|go ahead and)\s+)*(?:keep|put|add|log|store) " + _THIS + r"\W*$", _I)      # "Just keep it."
_NAMED_SAVE = re.compile(r"(?<![\w'])" + _ASK + r"(?:save|keep|record|store|note|remember|log|put (?:down|in)|add|write down|stick|pop|"
                         r"make (?:a )?(?:note|reminder) (?:of|about|for)|set (?:up )?a reminder (?:of|about|for))\b"
                         r"(?: me)?(?: (?:an?|the|my|that|this|our))?", _I)
_STICK = re.compile(r"(?<![\w'])(?:stick|pop|chuck|bung|shove|whack|put|add|log|throw) (?P<mid>(?!(?:that|this|it|them)\b)[^.?!,]{4,60}?) "
                    r"(?:in|on|to|into) (?:my|the|your) notes\b", _I)
APPOINTMENT = re.compile(r"\b(?:appointments?|appt)\b", _I)
# "remember" and "save" that ask for nothing to be kept
_FIGURE = re.compile(
    r"\b(?:do|did|can't|cannot|don't|didn't|couldn't|won't|never|i|i'll|you'll|we|they) remember\b|\bremember,|"
    r"\bremember (?:when|how|what|where|who|why|if|whether|me|him|her|us|them)\b|\bremember to\b|\bforget to\b|"
    r"\b(?:did|have|has|had) (?:you|i|we) (?:\w+ )?(?:save|saved|note|noted|write|written|make|made|keep|kept|put|add|added)\b|"
    r"\b(?:i|you|we|she|he|they) (?:should|could|might|left|wrote|made|saved|keep|kept|have|had)(?: \w+)? (?:a |the |that )?notes?\b|"
    r"\b(?:can't|cannot|couldn't|won't|not) (?:be \w+ )?(?:to )?(?:write|save|note|jot|log)\b|\btake note\b|"
    r"\b(?:he|she|they)(?:'s| has| had)? (?:put|stuck|wrote|saved|kept)\b|"
    r"\bremind me (?:what|when|where|who|about (?:the|a) (?:time|day)\b|how|why)\b|\bhow (?:do|can|should) i save\b|"
    r"\b(?:going to|gonna|want to|wanna|trying to|able to|i could) save\b|"
    # sayings, not notes: "Save it, I don't want to hear it.", "Remember the Alamo...", "Can you remember that song from
    # the eighties?" (gauntlet and fresh sentences, Nov 25)
    r"\bsave it\W+(?:i|we) (?:don'?t|do not) (?:want|need|care)\b|\bsave (?:it|that),\s*(?:i|we)(?:'m| am|'re| are)? (?:not|don'?t|do not)\b|\bsave (?:it|your breath|the drama) for\b|"
    r"\bsave your breath\b|\bremember the (?:alamo|maine|titanic|fifth)\b|"
    r"\bremember\W+(?:(?:no one|no-one|nobody)(?:'s| is) perfect|life(?:'s| is) (?:too )?short|you only live once)\b|"
    r"\b(?:will|would|can|could|do) you (?:even )?remember (?:this|that|our|the) (?:conversation|chat|call|talk)s?\b|"
    r"\bremember (?:that|this|the) (?:song|tune|film|movie|show|programme|program|book|game|advert|ad|time|day|night|one|"
    r"guy|girl|bloke|lad|woman|man|place|smell|feeling)\b(?! (?:is|was|are|on|at)\b)", _I)
_NO_CONTENT = re.compile(
    r"^\W*(?:(?:it|that|this|them|those|one|and|so|for me|please|thanks?|thank you|later|now|too|never ?mind|forget (?:it|that)|"
    r"cancel(?: that)?|scratch that|save|note|notes|something|anything|a|the|my)\W*)*$", _I)
_QUESTION_START = re.compile(r"^\W*(?:what|when|where|who|which|why|how|do|does|did|is|are|am|was|were|have|has|had|should|shall)\b", _I)


def _tidy(note: str) -> str:
    note = _LEAD.sub("", note)
    note = re.sub(r"^\W*(?:that|this|and|to)\s+(?=\w)", "", note, flags=_I)
    note = re.sub(r"(?:,?\s+(?:please|thanks|thank you|for me|okay|ok|othos|mate|love))+\W*$", "", note, flags=_I)
    note = re.sub(r"^(?:gotta|i gotta)\b", "I have to", note, flags=_I)
    return note.strip(" ,;:.!?-–—…")


# A note taken back in the same turn: "Make a note of this: I'm only kidding, don't.", "Remember I've got yoga Thursday.
# No wait, forget it." (talk gauntlet 2, Nov 26). Only as a clause of its own: "Jane is only joking about the cake", "never
# mind the noise" and "don't forget" stay notes.
_TAKE_BACK = re.compile(
    r"(?:^|[.!?,;:…]\s*|\s[-–—]+\s*)(?:(?:ah|oh|actually|no|nah|wait|sorry|um|uh|well|ha|haha|lol|go on)\W+)*"
    r"(?:(?:i'm |i am |i was )?(?:only|just) (?:kidding|joking|messing|having you on|teasing)|kidding|joking(?:\W+joking)*|"
    r"scratch that|forget (?:it|that|about it)|never ?mind(?: that| then)?|don'?t(?: bother| save (?:it|that)| write (?:it|that) down|"
    r"(?: you)? dare| do that)?|ignore (?:that|me)|cancel (?:it|that)|not really)(?=\W*$|\s*[.!?,;…])", _I)
# Othos's own answer or opinion isn't a note of the user's: "Write down your answer, I'm testing you." ("your mam's number"
# and "your man from the garage" are)
_YOURS = re.compile(r"^(?:your (?:own |best |honest )?(?:answer|guess|thoughts?|opinion|view|take|favou?rite\b|idea|reply|response|"
                    r"verdict|choice|pick)|what you (?:think|reckon|make of))", _I)


def save_request(text: str, before: str = "") -> str | None:
    """The note to save, '' when a note is asked for but nothing to put in it was said, None when none is asked for.
    before: the user's turn just before, used when this one only says "save that"."""
    if asks_removal(text):
        return None                  # "Remove the note for ..." is never a note (Dec 1 call, 12:01)
    note = _save_request(text, before)
    if not note:
        return note
    if _ONLY_STOP.match(note):
        return None                  # "Put this. Stop.", "Save it. I don't want to hear it.": stop, not a note (Dec 17)
    if _YOURS.match(note):
        return None
    words = plain(text)
    at = words.lower().find(note.lower()[:12])
    if _TAKE_BACK.search(words[at:] if at >= 0 else words):
        return None
    return _DAY_FIRST.sub(r"\2 \1", note)            # "Friday to post the parcel" -> "post the parcel Friday"


# a "note" that is only a stop word, or "I don't want to hear it": never kept
_ONLY_STOP = re.compile(
    r"^\W*(?:(?:just|please|now|okay|ok|oh|no|othos)\W+)*(?:"
    r"(?:stop(?: it| that| talking| reading)?|enough|that'?s enough|hush|quiet|be quiet|shut up|never ?mind)"
    r"(?:\W+(?:please|now|othos|stop))*\W*$|i (?:don'?t|do not) (?:want|need) to hear\b[^.?!]{0,20}$)", _I)


def means_stop(text: str) -> bool:
    """A save wording whose "note" is only a stop: Othos just stops."""
    note = _save_request(text, "")
    return bool(note and _ONLY_STOP.match(note))


_DAY_FIRST = re.compile(r"^((?:on |this |next |first thing )?(?:(?:mon|tues|wednes|thurs|fri|satur|sun)day|tomorrow|tonight|later|"
                        r"in the morning|this (?:evening|afternoon|weekend))) to (.+)$", _I)


def _save_request(text: str, before: str) -> str | None:
    sents = _sentences(plain(text))
    before = plain(before)
    if not sents:
        return None
    for k, s in enumerate(sents):
        if _FIGURE.search(s):
            continue
        asked = bool(re.match(r"^\W*(?:\w+\W+){0,6}?(?:can|could|would|will) you\b", s, _I))
        m = next((x for x in _FORWARD.finditer(s) if _told(s[:x.start()], i_need=bool(re.search(r"note(?!\w)|reminder", x.group(0), _I)))), None)
        if m and not (s.endswith("?") and not asked):
            rest = s[m.end():]
            follow = sents[k + 1:] if not rest.strip(" .,:;") else []
            note = _tidy(rest or " ".join(follow))
            if note and not _NO_CONTENT.match(note) and not _QUESTION_START.match(note):
                return note
        mid = next((x for x in _STICK.finditer(s) if _told(s[:x.start()])), None)                          # "stick my eye appointment in the notes"
        if mid and not _NO_CONTENT.match(mid.group("mid")):
            return _tidy(mid.group("mid"))
        b = next((x for x in _BACK.finditer(s) if _told(s[:x.start()]) and not (len(sents) == 1 and _WEAK.match(s))), None)
        if b and not (s.endswith("?") and not asked):
            own = (s[:b.start()] + " " + s[b.end():]).strip(" ,;?")
            own = re.sub(r"(?:,?\s*(?:and|so|but|that)\s*)+$", "", own, flags=_I)
            parts = [p for p in sents[:k] + [own] + sents[k + 1:] if p and not _QUESTION_START.match(_LEAD.sub("", p) or p)]
            note = _tidy(" ".join(t for p in parts if (t := _LEAD.sub("", p).strip()) and not _NO_CONTENT.match(t)))
            if note:
                return note
            prev = _tidy(before)
            return prev if prev and not before.strip().endswith("?") and len(prev.split()) >= 3 and not _QUESTION_START.match(prev) else ""
    whole = " ".join(sents)
    if APPOINTMENT.search(whole) and not _FIGURE.search(whole) and not _QUESTION_START.match(_LEAD.sub("", whole)):
        m = next((x for x in _NAMED_SAVE.finditer(whole) if x.group(0).strip()), None)     # save and appointment, in any order
        if m:
            note = _tidy(re.sub(r"\s+(?:in|on|to|into) (?:my|the|your) notes\b", "", (whole[:m.start()] + " " + whole[m.end():]).replace("  ", " "), flags=_I))
            note = re.sub(r"\s+(?:that )?i(?:'d| would) like you to\W*$", "", note, flags=_I)
            if note and not _NO_CONTENT.match(note):
                return note
    return None


# Not an answer to "What should I save?": a question (with or without its "?"), a request to Othos, a greeting, thanks or
# small talk. "Make a note. | Tell me a joke." was saved as "Tell you a joke" (talk gauntlet 2, Nov 26). The user's own to-dos
# stay notes: "Tell Jane I'll be late.", "Show the quilt at the fair in June."
_NOT_A_NOTE = re.compile(
    r"^\W*(?:(?:oh|um|uh|well|okay|ok|so|actually|right|othos|now)\W+)*(?:"
    r"(?:what|when|where|who|which|why|how)(?:'s|'re|'d|'ll| is| are| was| do| does| did| can| about)?\b|"
    r"(?:can|could|would|will|won't|do|did|does|are|is) you\b|"
    r"(?:tell|show|give|read|sing|play) (?:me|us)\b|let'?s\b|let me\b|"
    r"play (?:some |the |a |that |something|music|radio)|speak up|turn (?:it|that|the volume) (?:up|down)|repeat that|say that again|"
    r"(?:hi|hiya|hey|hello|howdy|yo|morning|evening|afternoon|good (?:morning|afternoon|evening|night|day))\b(?:\W+(?:there|again|othos|mate|love|all|you))*\W*$|"
    r"(?:thanks?|thank you|cheers|ta)\b(?:\W+(?:a lot|a million|very much|so much|again|othos|mate|love))*\W*$|"
    r"(?:i'm|i am) (?:fine|good|grand|ok|okay|alright|all right|well|not bad|great|grand)\b(?:\W+(?:thanks?|thank you|cheers|ta|and you|you))*\W*$|"
    r"(?:not bad|fine|grand|all good)\b(?:\W+(?:thanks?|thank you|cheers|and you|you))*\W*$)", _I)


def plain_note(text: str) -> str:
    """The answer to "What should I save?" as a note; '' for a question, a request to Othos, a greeting or small talk,
    or a turn with nothing in it."""
    t = text.replace("\u2019", "'")
    note = _tidy(t)
    return "" if t.strip().endswith("?") or _ONLY_STOP.match(note) or _NOT_A_NOTE.match(t) or _NO_CONTENT.match(note) or len(note) < 3 else note


# ---------------------------------------------------------------- is a day or a time in it?
_DAYS = r"(?:mon|tues|wednes|thurs|fri|satur|sun)day"
_MONTHS = r"(?:january|february|march|april|may|june|july|august|september|october|november|december)"
_NUM = r"(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)"
_ORD = (r"(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|eleventh|twelfth|thirteenth|fourteenth|fifteenth|"
        r"sixteenth|seventeenth|eighteenth|nineteenth|twentieth|thirtieth|(?:twenty|thirty)[- ](?:first|second|third|fourth|fifth|"
        r"sixth|seventh|eighth|ninth)|\d{1,2}(?:st|nd|rd|th))")
_WHEN = re.compile(
    r"\b(?:" + _DAYS + r"s?|" + _MONTHS + r" (?:the )?(?:\d{1,2}|" + _ORD + r")|the " + _ORD + r"\b(?! (?:floor|time|one|thing|street|avenue|row))|"
    r"tomorrow|tonight|today|this (?:morning|afternoon|evening|week|weekend|month)|next (?:week|month|year)|"
    r"(?:a |" + _NUM + r" )?fortnight|(?:a )?week on|this day (?:week|fortnight)|the (?:week|month) after|"
    r"in (?:a|an|\d+|" + _NUM + r"|a couple(?: of)?|a few) (?:days?|weeks?|months?|hours?)|\d{1,2}/\d{1,2}|"
    r"\d{1,2}:\d\d|\d{1,2} ?(?:a\.?m|p\.?m)\b|(?:at|by|around|for|until|til) (?:\d{1,2}|" + _NUM + r")\b(?! (?:street|avenue|main|people|of))|"
    + _NUM + r" ?(?:a\.?m\b|p\.?m\b|o'?clock|thirty|fifteen|forty[- ]five)|(?:half|quarter|five|ten|twenty) (?:past|to) \w+|half " + _NUM + r"|noon|midnight)\b", _I)


def has_when(text: str) -> bool:
    """A day, a date or a time was said."""
    return bool(_WHEN.search((text or "").replace("’", "'")))


# the user has an appointment (said as news, not asked to be kept): not "I missed my appointment", "I hate appointments"
_HAVE_ONE = re.compile(
    r"\b(?:i|we)(?:'ve| have)? (?:just |also |got |do )*(?:have|got|made|booked|scheduled|set up)\b[^.?!]{0,40}\bappointment\b|"
    r"\b(?:i|we)'ve (?:an?|my)\b[^.?!]{0,30}\bappointment\b|\b(?:i|we)'ve (?:just |also )?(?:got|made|booked|scheduled)\b[^.?!]{0,40}\bappointment\b|\bthere'?s (?:an?|my)\b[^.?!]{0,30}\bappointment\b", _I)
_NOT_ONE = re.compile(r"\b(?:miss(?:ed)?|cancel\w*|hate|went|had an|didn't|don't|wish|need to|have to|should|going to|want to|if i) ?\b[^.?!]{0,25}\bappointments?\b|"
                      r"\bappointments? (?:was|were|went|got|is cancel|that was)|\bused to\b|\blast (?:week|month|year|time)\b|\byesterday\b", _I)


# something booked that has a day and time, said without the word "appointment": "I've an eye test booked", "I've got
# the doctor coming up" (talk gauntlet 2, Nov 26). Not "the doctor said I'm fine", "my GP is Dr Byrne".
_BOOKABLE = (r"(?:eye test|sight test|doctors?|doctor's|gp|dentists?|dentist's|vets?|vet's|optician|opticians|optician's|physio|"
             r"hairdressers?|hairdresser's|hair|barbers?|barber's|smear(?: test)?|scan|x-?ray|blood test|check-?up|meeting|interview|"
             r"mot|service|hospital|clinic|consultant|nurse|counsell?or|therapist|chiropodist|podiatrist)")
_BOOKED = re.compile(
    r"\b" + _BOOKABLE + r"\b[^.?!]{0,30}\b(?:booked|coming up|scheduled|arranged|due|soon)\b|"
    r"\b(?:booked|scheduled|arranged)\b[^.?!]{0,30}\b" + _BOOKABLE + r"\b|"
    r"\b(?:i|we)(?:'ve| have| got|'ve got| have got)(?: (?:an?|the|my|our))?(?: \w+)? " + _BOOKABLE + r"\b(?=\s*(?:[.,!?;]|$|(?:on|at|with|for|in|this|next|tomorrow|later|soon|coming|booked|appointment)\b))|"
    r"\bmeeting with\b", _I)


def needs_when(note: str) -> bool:
    """A saved note that is an appointment or a booking with no day or time in it: Othos asks "What day and time is it?"."""
    return bool(APPOINTMENT.search(note) or _BOOKED.search(note)) and not has_when(note)


def new_appointment(text: str) -> str | None:
    """The sentence saying the user has an appointment, or None."""
    for s in _sentences(plain(text)):
        if not s.endswith("?") and _HAVE_ONE.search(s) and not _NOT_ONE.search(s):
            return _tidy(s)
    return None


_NO_TIME = re.compile(r"^\W*(?:(?:oh|um|uh|well|othos|actually|sorry)\W+)*(?:no|nope|nah|never ?mind|not (?:yet|sure|now)|nothing|skip it|leave it|"
                      r"(?:i )?(?:don't|do not|can't|cannot) (?:know|remember|recall|have)|dunno|no idea|not a clue|(?:i )?haven't a (?:notion|clue|breeze|baldy)|ah leave it|(?:hell|fuck|buggered|damned) if i know|bugger|"
                      r"i'm not sure|forget (?:it|that)|that's (?:okay|fine|all right|alright))\b", _I)


# Every word of an answer is one of these ("Um, I think it's the third at half four"), so a turn with a day in it isn't taken for
# one ("It's cold today", "Bye, talk to you tomorrow": put into the note, with a wrong date, before Nov 25 8 AM)
_ANSWER_WORDS = frozenset(
    "a an the of in on at by for from till til until around about approximately roughly this next coming following that's its it's it is "
    "will be it'll i i'm i'd think believe guess reckon suppose say maybe probably perhaps possibly hopefully sometime some time like or and to "
    "oh um uh umm er ah well so yeah yes yep yup aye okay ok sure please hmm sorry actually no wait mean my mine appointment appt one they said "
    "scheduled set booked supposed should exactly sharp ish past half quarter noon midnight midday morning afternoon arvo evening night tonight today "
    "tomorrow day days date week weeks weekend month months year years hour hours minutes fortnight couple few first thing early mid late "
    "am pm a.m p.m o'clock oclock am. either hell shit damn thirty fifteen forty-five forty five ten twenty fifty twenty-five after before between".split())
_ANSWER_WORD = re.compile(r"(?:" + _DAYS + r"s?|" + _MONTHS + r"|" + _NUM + r"|" + _ORD + r"|\d{1,4}(?:am|pm)?|jan|feb|mar|apr|jun|jul|aug|sept?|oct|"
                          r"nov|dec|mon|tues?|weds?|thurs?|fri|sat|sun)$", _I)
_UNSURE = re.compile(r"\b(?:i'm not (?:really |totally |quite )?sure,?|not sure,?|i don't (?:quite |really )?(?:know|remember)(?: for sure| exactly| yet)?,?|let me (?:see|think),?)", _I)
_IN_MONTH = re.compile(r"\b(?:in|early|late|mid|sometime in|end of|start of)[- ](?:early |late |mid[- ]?)?" + _MONTHS + r"\b", _I)
_LATE_NOW = re.compile(r"\bit(?:'s| is)(?: \w+)? (?:late|early|night|morning|evening|half|time|one|first)\W+(?:today|tonight|this)\b", _I)
# after the time: where, or with whom ("Tuesday at ten with Dr. Patel"), never a new thing said ("Today I ate cake")
_PLACE = re.compile(r"[\s,]+(?:with|at|over at|down at) (?:the |my |dr\.? |doctor )?(?:\w+'?\w*\.?\s?){1,5}$", _I)
_SAYS = re.compile(r"\b(?:i|i'm|i'll|i've|you|we|he|she|it|it'll|they|is|was|will|and|any|work|home|all|least|last)\b", _I)


def _only_when(t: str) -> bool:
    words = re.findall(r"[a-z0-9'.:/-]+", t.lower())
    return all(w == "" or w in _ANSWER_WORDS or _ANSWER_WORD.match(w) or re.fullmatch(r"\d{1,2}[:/]\d{1,2}(?:/\d+)?(?:am|pm)?", w)
               or all(p in _ANSWER_WORDS or _ANSWER_WORD.match(p) for p in w.split("-")) for w in (x.strip(".'-:") for x in words))


def _when_only(text: str) -> bool:
    t = _LEAD.sub("", _UNSURE.sub("", plain(text))).strip(" .,!")
    if _LATE_NOW.search(t) or not (has_when(t) or _IN_MONTH.search(t)):
        return False
    if _only_when(t):
        return True
    m = _PLACE.search(t)
    return bool(m and not _SAYS.search(m.group(0)) and has_when(t[:m.start()]) and _only_when(t[:m.start()]))


def when_answer(text: str) -> str:
    """The reply to "What day and time is it?": 'when' (a day or time was said), 'no' (there isn't one, or they said no) or ''."""
    t = (text or "").replace("’", "'").strip()
    if _NO_TIME.match(t) and not has_when(t):
        return "no"
    if "?" not in t and len(t.split()) <= 14 and _when_only(t):
        return "when"
    return ""


def add_when(note: str, answer: str) -> str:
    """"I have a vet appointment" + "It's on Monday at two." -> "I have a vet appointment on Monday at two"."""
    a = _LEAD.sub("", _UNSURE.sub("", plain(answer))).strip(" .!,")
    a = re.sub(r"^(?:(?:i think|i believe|maybe|probably)\s+)?(?:(?:it|that)(?:'s| is| will be)|it'll be)\s+", "", a, flags=_I)
    a = re.sub(r"^(?:i think|i believe|maybe|probably)\s+", "", a, flags=_I)
    if re.match(r"(?:" + _MONTHS + r"|" + _DAYS + r"|the " + _ORD + r")\b", a, _I):
        a = "on " + a
    elif re.match(r"(?:\d|" + _NUM + r"\b|noon|midnight|half|quarter)", a, _I):
        a = "at " + a
    return f"{note.rstrip(' .')}{' ' if a else ''}{a}"


# ---------------------------------------------------------------- questions about notes
_Q_TOLD = re.compile(
    r"\bwhat (?:did|have) i (?:tell|told|say|said|mention|mentioned)(?: to)?(?: you)? about (?P<a>.+)|"
    r"\bdid i (?:tell you|mention|say) (?P<b>(?:how|when|what|where|which)\b.+)|"
    r"\bwhen did i (?:say|tell you) (?P<c>.+)|\bdo (?:you|i) have (?:a|any) notes? (?:about|on|for|of) (?P<d>.+)", _I)
_Q_WHEN = re.compile(
    r"\b(?:when(?:'s| is| was)|what (?:time|day|date)(?:'s| is| was)) (?P<a>(?:my|our)\b.+)|"
    r"\b(?:remind me|any idea|do you know) (?:when|what time|what day) (?P<b>(?:my|our|the)\b.+)|"
    r"\b(?:when|what time|what day)(?:'s| is| was) (?P<c>the \w+(?: \w+)?) (?:coming|supposed to come|due|here|arriving)\b|"
    # "What time's the dentist?", "Who's got my drill?" (talk gauntlet 2, Nov 26); not "What time's the match on?"
    r"\bwhat time(?:'s| is| was) (?P<d>the \w+)(?: again)?(?=\W*$)|\bwho(?:'s| has| have)(?: got)? (?P<e>my \w+(?: \w+)?)", _I)
_Q_THAT = re.compile(r"\b(?:how about|what about|and) (?:that|the|my) (?P<a>[^?.!]+)[?.!]", _I)
_Q_IT_WHEN = re.compile(r"\b(?:when(?:'s| is| was)|what (?:time|day|date)(?:'s| is| was)) (?:that|it)\b", _I)
_GENERIC = set("a an the my our that this it is was are be coming supposed to come due here arriving again on at for of in with about any some "
               "appointment appointments appt visit meeting thing date time day note notes when what how i you say said tell told take takes "
               "gets get do does did have has and or me".split())


def question(text: str) -> str | None:
    """What is asked about the user's own notes ("dentist appointment"), else None."""
    t = plain(text)
    if m := _Q_TOLD.search(t) or _Q_WHEN.search(t):
        q = next(g for g in m.groups() if g)
        q = re.sub(r"^(?:my|our|the)\s+", "", q.strip(" ?.!"), flags=_I)
        q = re.sub(r"\s+(?:is|again)\W*$", "", re.sub(r"\s+again\W*$", "", q, flags=_I), flags=_I)
        return q or None
    if (m := _Q_THAT.search(t)) and _Q_IT_WHEN.search(t[m.end():]):      # "How about that dentist appointment? When is that again?"
        return m.group("a").strip() or None
    return None


def asks_when(text: str) -> bool:
    """They ask when something is, not what they said about it."""
    t = plain(text)
    return not _Q_TOLD.search(t) and bool(_Q_WHEN.search(t) or _Q_IT_WHEN.search(t))


def own(text: str) -> bool:
    """The question is about the user's own things ("my vet visit", "that appointment"), not "When's the bus coming?"."""
    return bool(re.search(r"\b(?:my|our|i)\b", plain(text), _I) or APPOINTMENT.search(text or ""))


def key_words(q: str) -> list[str]:
    """The words that say which one is asked about: "dentist appointment" -> ["dentist"]; "appointment" -> []."""
    return [w for w in (re.sub(r"'s$", "", x) for x in re.findall(r"[a-z0-9']+", q.lower())) if w not in _GENERIC and (len(w) > 2 or w in ("gp", "er", "dr", "tv"))]


# ---------------------------------------------------------------- removing a note (Proposal 1, step 1)
# Dec 1 call, 12:01: "Remove the note for next Tuesday's dentist appointment." was saved as a new note ("note" read as a
# save word), and nothing could take a note away. A removal is a remove word that Othos is told to do, with a notes word
# ("Remove the thread from my list" and "I'll remove the tomatoes" are not about notes). Code finds the note and asks
# first; this only reads the words.
_REMOVE = re.compile(
    r"(?<![\w'])" + _ASK + r"(?P<verb>remove|delete|erase|get rid of|cross off|cross out|scrap|scratch|bin|forget|wipe|cancel|clear|"
    r"take (?:out|off|away))\b(?P<what>[^.?!;,]*)", _I)
# "Take the dentist one out of my notes.", "Strike the vet off my notes."
_OUT_OF = re.compile(r"(?<![\w'])" + _ASK + r"(?:take|get|cross|strike|knock|scratch) (?P<what>[^.?!;,]{2,50}?) "
                     r"(?P<from>(?:out of|off|from) (?:my|the|your) (?:notes?|reminders?))\b", _I)
_MADE = re.compile(r"\b(?:that |which )?(?:i|you)(?:'ve| have)? (?:just )?(?:made|saved|wrote|took|left|put in|added|asked for)\b", _I)
_ANY_NOTE = re.compile(r"^\W*(?:a|any|an old|old|some) (?:notes?|reminders?)\b", _I)      # "Can you remove a note once ...?"
_NOTE_WORD = re.compile(r"\b(?:notes?|reminders?)\b", _I)
_ALL = re.compile(r"\b(?:all|every|each|everything|the (?:whole )?lot)\b|\bnotes\b(?! about| for| on| of)", _I)
# "that note", "the last one", "it": the note just saved, not a search
_LAST = re.compile(r"^\W*(?:(?:that|this|it|the|my|your|last|latest|newest|most recent|one|just|made|saved|you|i|"
                   r"made|took|wrote|note|reminder|again|please|now|for me|from (?:my|the|your) notes?)\W*)*$", _I)
_FROM_NOTES = re.compile(r"\s*\b(?:from|off|out of|in) (?:my|the|your) (?:notes?|list of notes|reminders?)\b", _I)
_BARE = re.compile(r"^\W*(?:(?:no|oh|okay|ok|actually|wait|sorry|um|uh|please)\W+)*(?:(?:can|could|would) you\s+)?"
                   r"(?:remove|delete|erase|scrap|bin|cancel|undo|get rid of|take (?:out|off|away)) (?:that|this|it)"
                   r"(?: one)?(?: (?:please|for me|then|now))*\W*$", _I)


# "Remove that save." (Dec 17 call: the model answered and claimed nothing was saved): the note saved last
_REMOVE_SAVE = re.compile(
    r"(?<![\w'])" + _ASK + r"(?:remove|delete|erase|undo|cancel|scrap|bin|get rid of) "
    r"(?:that|the|this|my)(?: last)? (?:save|saved (?:one|note|thing))"
    r"(?=(?:\W+(?:please|for me|now|then|othos))*\W*(?:[.?!]|$))", _I)


def _removes_save(t: str) -> bool:
    return any(_told(s[:m.start()]) and not re.search(r"\b(?:don'?t|do not|never|not|did)\b", s[:m.start()], _I)
               for s in _sentences(t) for m in _REMOVE_SAVE.finditer(s))


def remove_request(text: str, just_saved: bool = False) -> str | None:
    """Which note to remove: '' for the one just saved, the words that name it ("dentist appointment next tuesday"),
    or None when no single note is asked to be removed. just_saved: Othos's last reply saved a note, so a bare
    "Remove that." means it. "Remove all my notes" is removes_all's, not this."""
    t = plain(text)
    if just_saved and _BARE.match(t) or _removes_save(t):
        return ""
    for s in _sentences(t):
        m = next((x for x in (*_REMOVE.finditer(s), *_OUT_OF.finditer(s)) if _told(s[:x.start()])
                  and _NOTE_WORD.search(x.group(0)[x.start("what") - x.start():])), None)
        if not m:
            continue
        what = m.group("what")
        if _ANY_NOTE.match(what):
            return None              # "Can you remove a note once it's saved?": about notes in general
        if _means_all(what):
            return None              # "Delete all my notes.", "Clear my notes.": start clean (removes_all)
        if s.endswith("?") and not re.match(r"^\W*(?:can|could|would|will) you\b", s, _I):
            return None              # "Did I delete that note?"
        what = _NOTE_WORD.sub(" ", _FROM_NOTES.sub(" ", _MADE.sub(" ", what)))
        if _LAST.match(what):
            return ""
        what = re.sub(r"^\W*(?:(?:the|my|your|that|this|a|one|about|for|on|of|saying|that says|with)\W+)+", "", what, flags=_I)
        return re.sub(r"\s{2,}", " ", what).strip(" ,.'") or ""
    return None


def asks_removal(text: str) -> bool:
    """A remove word Othos is told to do, about notes, in any form (one note, the last one, all of them): never saved
    as a note itself."""
    t = plain(text)
    return _removes_save(t) or any(_NOTE_WORD.search(m.group(0)[m.start("what") - m.start():]) for s in _sentences(t)
               for m in (*_REMOVE.finditer(s), *_OUT_OF.finditer(s)) if _told(s[:m.start()]))


def _means_all(what: str) -> bool:
    """The words after a remove word name every note: "all my notes", "my notes", "everything from my notes"."""
    return bool(_ALL.search(_FROM_NOTES.sub("", what))) and not re.search(r"\b(?:note|reminder) (?:about|for|on|of|saying)\b", what, _I)


# Proposal 1, step 1b (start clean). "Don't you dare delete all my notes." (fresh sentences, Dec 3: _told let it by)
_NOT_BEFORE = re.compile(r"\b(?:don'?t|do not|never|not)\b", _I)
# notes that aren't Othos's: "Remove all the notes from the piano.", "Remove all the reminders on my phone."
_ELSEWHERE = re.compile(r"\b(?:notes?|reminders?)\b[^.?!]*?\b(?:from|off|on|in|out of|inside) (?:the|my|your|his|her|our|that|this) "
                        r"(?!(?:notes?|reminders?|list of notes)\b)\w+|"
                        # "Delete all the voice notes on WhatsApp." (fresh sentences, Dec 3)
                        r"\b(?:voice|sticky|post-?it|music|sheet|bank|lecture|class|meeting|speaker|phone|whatsapp|apple|google|keep) "
                        r"(?:notes?|reminders?)\b", _I)
# With a notes word after it: "Start clean with my notes."
_START_CLEAN = re.compile(r"(?<![\w'])" + _ASK + r"(?:start (?:clean|fresh|over|again)|wipe the slate(?: clean)?|"
                          r"clean the slate|(?:a |with a )?clean slate)\b", _I)
# With no notes word, only right after notes talk (notes_talk): "Remove all.", "Delete them all.", "Start clean."
_ALL_BARE = re.compile(
    r"^\W*(?:(?:okay|ok|right|actually|so|then|yes|yeah|well|please|just|othos)\W+)*" + _ASK +
    r"(?:(?:remove|delete|erase|clear|wipe|scrap|bin|get rid of) (?:them all|all of them|it all|all|everything|the lot|the whole lot)"
    r"(?: of them)?(?: and start (?:clean|fresh|over|again))?|start (?:clean|fresh|over|again)|(?:wipe|clear) the slate(?: clean)?)"
    r"(?:\W+(?:please|then|now|othos|for me))*\W*$", _I)


def removes_all(text: str, notes_talk: bool = False) -> bool:
    """ "Delete all my notes.", "Clear my notes.", "Start clean with my notes.": every note (Othos says the count and
    asks first). notes_talk: Othos's last reply was about notes, so "Remove all." / "Start clean." mean them too.
    A question counts only as a request ("Could you clear my notes?"), never "Can I delete all my notes?"."""
    t = plain(text)
    if "?" in t and not re.match(r"^\W*(?:(?:okay|ok|so|othos|please)\W+)*(?:can|could|would|will) you\b", t, _I):
        return False
    for s in _sentences(t):
        for m in (*_REMOVE.finditer(s), *_OUT_OF.finditer(s)):
            what = m.group(0)[m.start("what") - m.start():]
            if (_told(s[:m.start()]) and not _NOT_BEFORE.search(s[:m.start()]) and _NOTE_WORD.search(what)
                    and not _ANY_NOTE.match(m.group("what")) and _means_all(m.group("what")) and not _ELSEWHERE.search(what)):
                return True
        m = _START_CLEAN.search(s)
        # the notes word after it ("... with my notes"): "Note to self: start fresh with the quilt." is a note to save
        if (m and _told(s[:m.start()], i_need=True) and re.match(r"\W*(?:with|on|in|for) (?:my|the|your|all my|all the) (?:notes|reminders)\b", s[m.end():], _I)
                and not _NOT_BEFORE.search(s[:m.start()])):
            return True
    return notes_talk and bool(_ALL_BARE.match(t))


# the yes to "Remove all of them and start clean?": a plain yes (remove_answer), or "Yes, all of them." / "Start clean."
_ALL_YES = re.compile(
    r"^\W*(?:(?:oh|ah|um|uh|well|okay|ok|right|yes|yeah|yep|sure|go ahead|do it)\W+)*(?:all of them|the lot|everything|"
    r"go on(?: so)?|go ahead|do it|"
    r"(?:remove|delete|clear|bin|scrap|wipe|get rid of) (?:them|them all|all of them|it all|the lot|everything|all)|"
    r"start (?:clean|fresh|over))(?:\W+(?:please|thanks|thank you|othos|yes|go ahead|do it))*\W*$", _I)


def remove_all_answer(text: str) -> str:
    """The reply to "Remove all of them and start clean?": 'yes', 'no', or '' (the question lapses, nothing removed)."""
    answer = remove_answer(text)
    if answer:
        return answer
    t = (text or "").replace("’", "'").strip()
    return "yes" if _ALL_YES.match(t) and "not" not in t.lower().split() else ""


# "Put my notes back.", "Restore all my notes.", "Undo that." (right after a clean-out)
_PLURAL = re.compile(r"\b(?:notes|reminders|all|everything|the lot)\b", _I)


def puts_all_back(text: str, just_cleared: bool = False) -> bool:
    """They ask for the last clean-out back: a plural notes word ("Put my notes back") any time; "Put them back" /
    "Undo that" only right after a clean-out (just_cleared). "Put that note back" is put_back's (one note)."""
    return any((_NOTE_WORD.search(w) and _PLURAL.search(w)) or (just_cleared and re.fullmatch(
        r"\W*(?:that|it|this|them|them all|all of them|all|everything|the lot|the notes|my notes)\W*", w, _I))
        for w in _put_back_whats(text))


# the yes to "Remove it?" / "Put it back?": a plain yes, nothing else ("Yes, and tell me a joke" isn't one)
_REMOVE_YES = re.compile(
    r"^\W*(?:(?:oh|ah|um|uh|well|okay|ok|right|grand|lovely)\W+)*(?:yes|yeah|yep|yup|aye|sure|ok(?:ay)?|please(?: do)?|go ahead|"
    r"go on(?: so)?|do it|"
    r"of course|definitely|absolutely|that one|that's (?:it|the one|right)|correct|(?:remove|delete|bin|scrap|lose) (?:it|that)|"
    r"get rid of (?:it|that))(?:\W+(?:yes|yeah|please|thanks|thank you|othos|do it|go ahead|that one|that's (?:it|the one|right)|correct|"
    r"(?:remove|delete|bin|scrap) (?:it|that)|get rid of (?:it|that)))*\W*$", _I)
_REMOVE_NO = re.compile(
    r"^\W*(?:(?:oh|ah|um|uh|well|okay|ok|actually|wait)\W+)*(?:no|nope|nah|don't|do not|not that one|wrong one|keep it|"
    r"leave it|never ?mind|cancel|stop|hold on|wait)\b", _I)


def remove_answer(text: str) -> str:
    """The reply to "Remove it?": 'yes', 'no', or '' (something else: the question lapses and nothing is removed)."""
    t = (text or "").replace("’", "'").strip()
    if _REMOVE_NO.match(t):
        return "no"
    return "yes" if _REMOVE_YES.match(t) and "not" not in t.lower().split() else ""


# "Put that note back.", "Undo that." (after a removal), "Restore my note."
_PUT_BACK = re.compile(
    r"(?<![\w'])" + _ASK + r"(?:put (?P<a>[^.?!]{0,30}?) back|bring (?P<b>[^.?!]{0,30}?) back|restore (?P<c>[^.?!]{0,30})|"
    r"undelete (?P<d>[^.?!]{0,30})|undo (?P<e>that|it|the removal|that removal)|un-?remove (?P<f>[^.?!]{0,30})|"
    r"(?:put|bring) back (?P<g>[^.?!]{0,30}))", _I)
# "Bring the notes back to the shop.", "Put my note back in the drawer.": a place, not the notes folder
# a bare "in" at the end is not a place ("Put all my notes back in." heard Dec 13 was refused for it)
_TO_PLACE = re.compile(r"^\s+(?:to|into|in|on|onto|at|under|inside)\b(?! (?:my|the|your) notes)(?!\W*$)", _I)


def _put_back_whats(text: str):
    """What each put-back request Othos is told names ("my note", "that"); not a question, not to a place."""
    for s in _sentences(plain(text)):
        for m in _PUT_BACK.finditer(s):
            if (_told(s[:m.start()]) and not _TO_PLACE.match(s[m.end():])
                    and not (s.endswith("?") and not re.match(r"^\W*(?:can|could|would|will) you\b", s, _I))):
                yield next(g for g in m.groups() if g is not None)


def put_back(text: str, just_removed: bool = False) -> bool:
    """They ask for the note just removed back. "Put that back" / "Undo that" count only right after a removal
    (just_removed); with a notes word ("Put my note back") any time."""
    return any(_NOTE_WORD.search(w) or (just_removed and re.fullmatch(r"\W*(?:that|it|this|that one|the removal|that removal)\W*", w, _I))
               for w in _put_back_whats(text))


_BRIT = re.compile(r"\b(?:(a )?week on (?P<d1>" + _DAYS + r")|(?P<d2>" + _DAYS + r")(?P<how> week| fortnight))\b(?!\s*\()", _I)
_DAY_LIST = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def british_days(text: str, base: datetime) -> str:
    """"Tuesday week" / "a week on Tuesday" is the Tuesday after next Tuesday; "Friday fortnight" two weeks on. The date goes
    right after the day, so the ordinary weekday rule doesn't read it as the coming one."""
    def sub(m: re.Match) -> str:
        day = (m.group("d1") or m.group("d2")).lower()
        ahead = (_DAY_LIST.index(day) - base.weekday()) % 7 or 7
        d = base + timedelta(days=ahead + (14 if (m.group("how") or "").strip().lower() == "fortnight" else 7))
        tag = f" ({d:%B} {d.day})"
        return m.group(0) + tag if m.group("d1") else m.group("d2") + tag + m.group("how")
    return _BRIT.sub(sub, text)


_DATE_IN = re.compile(r"\b(" + _MONTHS + r") (\d{1,2})\b", _I)


def note_date(text: str, saved: datetime) -> date | None:
    """The latest date a note names ("next Tuesday (December 1)"), in the year it was saved or the next; None if it names none."""
    found = []
    for name, num in _DATE_IN.findall(text or ""):
        try:
            d = datetime.strptime(f"{name[:3].title()} {num} {saved.year}", "%b %d %Y").date()
        except ValueError:
            continue
        if d < saved.date() - timedelta(days=180):
            d = d.replace(year=d.year + 1)
        found.append(d)
    return max(found) if found else None
