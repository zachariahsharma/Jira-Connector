"""Which tickets AutoCAM has finished, and who in Jira should get them.

AutoCAM records each cut sheet that someone deletes (GET /api/deleted-plates):
its parts, how many of each it made, its tickets, and who deleted it. A
restored sheet's parts are back to make, so its row doesn't count.
"""

import difflib


def done_tickets(deletions, live_tickets, quantities):
    """{ticket: who deleted its last sheet} for tickets with nothing left to make.

    deletions: AutoCAM's deleted plates, oldest first.
    live_tickets: tickets that still have a part or box tube in AutoCAM.
    quantities: {ticket: quantity the Jira ticket asks for}.

    A ticket is done when its deleted sheets made at least its quantity (old
    copies of a renamed part left on a plate don't hold it back), or when a
    deletion found nothing left for it and nothing has been added since.
    """
    made = {}
    marked = set()
    deleted_by = {}
    for row in deletions:
        if row.get("restored_at"):
            continue
        for part in row.get("parts") or []:
            ticket = part.get("ticket")
            if ticket:
                made[ticket] = made.get(ticket, 0) + (part.get("made") or 0)
                deleted_by[ticket] = row.get("deleted_by_name")
        for entry in row.get("tickets") or []:
            ticket = entry.get("ticket")
            if not ticket:
                continue
            deleted_by[ticket] = row.get("deleted_by_name")
            if entry.get("done"):
                marked.add(ticket)
    done = {}
    for ticket, who in deleted_by.items():
        quantity = quantities.get(ticket)
        enough = quantity is not None and made.get(ticket, 0) >= quantity
        if enough or (ticket in marked and ticket not in live_tickets):
            done[ticket] = who
    return done


def _norm(text):
    return " ".join((text or "").lower().split())


def name_score(name, candidate):
    """How alike two people's names are, 0 to 1; word order doesn't matter."""
    a, b = _norm(name), _norm(candidate)
    if not a or not b:
        return 0.0
    whole = difflib.SequenceMatcher(None, a, b).ratio()
    ordered = difflib.SequenceMatcher(None, " ".join(sorted(a.split())), " ".join(sorted(b.split()))).ratio()
    # "Zach Sharma" for "Zachariah Sharma": each word of the shorter name starts a word of the other.
    words_a, words_b = a.split(), b.split()
    short, long_ = (words_a, words_b) if len(words_a) <= len(words_b) else (words_b, words_a)
    prefixed = all(any(w2.startswith(w1) or w1.startswith(w2) for w2 in long_) for w1 in short)
    return max(whole, ordered, 0.9 if prefixed else 0.0)


def closest_user(name, users, threshold=0.6):
    """The user (with a .displayName) whose name is most like `name`, or None if none is close."""
    best, best_score = None, threshold
    for user in users:
        score = max(name_score(name, getattr(user, "displayName", "")), name_score(name, getattr(user, "name", "")))
        if score > best_score:
            best, best_score = user, score
    return best
