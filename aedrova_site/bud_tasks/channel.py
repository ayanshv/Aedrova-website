"""A Bud task started from a channel mention: the request, the recent conversation and the
checks that keep other people's words and secrets out of it.

The server reads the message itself, with the caller's sign-in, so the database's read rules
decide what it can see. Nothing the app sends is trusted except the message's id."""

import re
from urllib.parse import urlencode

from aedrova_site.credential_patterns import credential_rules

REQUEST_LIMIT = 4000
BACKGROUND_MESSAGES = 20
BACKGROUND_CHARS = 8000
FETCH_MESSAGES = 40  # more than kept, so messages dropped for a credential leave a full set
STILL_SENDING = "That message is still being sent."
FIELDS = "id,channel_id,sender_id,parent_id,body,created_at,unsent_at"


def _rows(identity, token, params):
    rows = identity.request("/rest/v1/messages?" + urlencode(params), token)
    return [row for row in rows or () if isinstance(row, dict) and row.get("id")]


def mention(identity, token, message):
    """The mention as the caller may read it, or None."""
    rows = _rows(identity, token, {"id": "eq." + message, "select": FIELDS})
    return rows[0] if rows else None


def request_text(body, bud_name):
    """The message without the Bud's @name."""
    text = re.sub(re.escape("@" + str(bud_name)), "", str(body), count=1, flags=re.IGNORECASE)
    return text.strip()


def background(identity, token, row, asker):
    """Up to 20 earlier messages of the mention's channel (or thread), oldest first, at most
    8,000 characters, as ``[{"author": "You" | "Teammate", "body"}]``."""
    params = {
        "channel_id": "eq." + row["channel_id"],
        "unsent_at": "is.null",
        "created_at": "lt." + row["created_at"],
        "id": "neq." + row["id"],
        "order": "created_at.desc",
        "limit": str(FETCH_MESSAGES),
        "select": "id,sender_id,body,created_at",
    }
    thread = row.get("parent_id")
    if thread:
        params["or"] = f"(id.eq.{thread},parent_id.eq.{thread})"
    else:
        params["parent_id"] = "is.null"
    kept, used = [], 0
    for earlier in _rows(identity, token, params):
        body = str(earlier.get("body") or "").strip()
        if not body or credential_rules(body.encode()) or earlier.get("unsent_at"):
            continue
        if len(kept) == BACKGROUND_MESSAGES or used + len(body) > BACKGROUND_CHARS:
            break
        kept.append(
            {"author": "You" if earlier.get("sender_id") == asker else "Teammate", "body": body}
        )
        used += len(body)
    return kept[::-1]
