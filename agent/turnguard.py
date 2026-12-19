"""What stops what: one table for the guards code checks before it acts (guard streamlining, Nov 26 2026).

The wordings stay in searchgate.py (self-harm, private, this computer); passwords and numbers stay in agent._secret_in.
This file only says which of those stops which action, so every code path asks the same table instead of its own mix of
checks. An action not in the table is stopped on a self-harm turn by default, so a new path can't forget it. Pure
functions: nothing is saved, searched or said.

    blocks("web_search", query, user_text)          -> True when any of the words is a kind that stops a web search
    blocks("note_follow", text, guest=bool(guest))  -> someone else in the room stops it too
"""
import searchgate

# what each kind is, by the words (searchgate.py holds the wordings); checked in this order
KINDS = {
    "self_harm": searchgate.self_harm,
    "this_computer": searchgate.this_computer,  # answered from this PC, never searched
    "private": searchgate.private,              # the user's own health, money, people
}

# action -> the kinds that stop it ("guest": someone else is in the room). Each row is what stops that action today.
STOPS = {
    # notes
    "save": {"self_harm"},                         # a note asked for in the user's words (_save_ask)
    "save_by_voice": {"guest"},                    # code saving it (_save_by_code; self-harm was stopped at "save")
    "save_tool": {"self_harm", "guest"},           # save_note itself, on its words and the user's
    "note_follow": {"self_harm", "guest"},         # the answer to "What should I save?" / "What day and time is it?"
    "ask_when": {"self_harm", "guest"},            # "I've got a dentist appointment coming up." -> asked when
    "notes_tools": {"guest"},                      # the gate allowing the notes at all
    "notes_read": {"guest"},                       # the notes read out (search_notes, code's own answer)
    "notes_found_reply": {"self_harm"},            # the saved-claim check after a notes search
    "remove_note": {"self_harm", "guest"},         # a note removed or put back by voice (asked first, moved to deleted\)
    # replies
    "reply_filters": {"self_harm"},                # quick replies and rewording: a grave turn is left whole
    # web
    "web_search": {"self_harm"},                   # the web_search tool, on its query and the user's words
    "offer_search": {"self_harm"},                 # searching what was offered or asked earlier, after a yes
    "follow_up": {"self_harm", "private"},         # a follow-up search on one news story
    "search_earlier": {"self_harm", "this_computer", "private"},   # an earlier question searched after "look it up"
    "search_from_recent": {"this_computer", "private"},            # the web tool offered while recent turns were private
    "ai_browser": {"self_harm", "private", "guest"},   # opening a page in the AI-only Opera (owner only)
    "search_context": {"private"},                 # earlier turns used to fill in a search's topic
}
DEFAULT_STOPS = frozenset({"self_harm"})


def why(action: str, *texts: str, guest: bool = False, skip: frozenset = frozenset()) -> str:
    """The kind that stops this action for these words ('' when nothing does). skip: kinds the user has already
    consented to for this action ("private" after a yes to that very search)."""
    stops = STOPS.get(action, DEFAULT_STOPS) - skip
    if guest and "guest" in stops:
        return "guest"
    for t in texts:
        if not (t or "").strip():
            continue
        for k, is_kind in KINDS.items():
            if k in stops and is_kind(t):
                return k
    return ""


def blocks(action: str, *texts: str, guest: bool = False, skip: frozenset = frozenset()) -> bool:
    """True when the action must not run for these words."""
    return bool(why(action, *texts, guest=guest, skip=skip))
