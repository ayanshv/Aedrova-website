"""A Bud task started from a channel mention: the request, the recent conversation and the
checks that keep other people's words and secrets out of it.

The server reads the message itself, with the caller's sign-in, so the database's read rules
decide what it can see. Nothing the app sends is trusted except the message's id."""

import logging
import re
from urllib.parse import urlencode

from aedrova_site.bud_tasks.store import TERMINAL
from aedrova_site.credential_patterns import credential_rules

LOG = logging.getLogger(__name__)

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


# What everyone in the conversation sees. The worker's steps, files and errors stay private.
PUBLIC_STATE = {
    "assigned": "queued",
    "planning": "working",
    "running": "working",
    "waiting_for_children": "working",
    "awaiting_approval": "needs_approval",
    "waiting_for_app": "needs_app",
    "completed": "done",
    "failed": "failed",
    "blocked": "failed",
    "cancelled": "stopped",
}
# A delegated part waiting on a person is shown on the task the person asked for.
LIFTED = {"awaiting_approval": "needs_approval", "waiting_for_app": "needs_app"}


def announce(service, task, state):
    """Publish a state for a channel task. A refusal or outage is logged by type only: the
    line may be late, but the task itself carries on."""
    try:
        service.authority.set_channel_task(task, state)
    except Exception as error:
        LOG.warning(
            "Channel task %s: its state was not published (%s)", task["id"], type(error).__name__
        )


def publisher(service):
    """A ``TaskStore.moved`` hook that mirrors channel tasks' states into their conversation.

    ``service`` is read at call time (it has ``tasks`` and ``authority``). It writes through the
    authority's own connection, so nothing it does can roll the task's move back."""

    def publish(db, task, state):
        try:
            if task["parent_id"] is not None:
                root = service.tasks._get(db, task["parent_id"])
                if root["origin"] != "channel" or root["state"] in TERMINAL:
                    return
                before, after = LIFTED.get(task["state"]), LIFTED.get(state)
                if before == after:
                    return
                shown = after or "working"
            else:
                root = task
                if task["origin"] != "channel":
                    return
                if PUBLIC_STATE[task["state"]] == PUBLIC_STATE[state]:
                    return
                shown = PUBLIC_STATE[state]
            announce(service, root, shown)
        except Exception as error:
            LOG.warning("Channel task state not published (%s)", type(error).__name__)

    return publish


CARD_FIELDS = ("app", "kind", "title", "url", "file_id")
CARD_LIMIT = 4
GOOGLE_PREFIX = "https://docs.google.com/"


def cards(steps):
    """The file cards of a task's finished steps, newest per file, at most four.

    Only the fields the conversation shows, and only Google file addresses."""
    found = {}
    for step in steps:
        card = step.get("card")
        if step.get("state") != "done" or not isinstance(card, dict):
            continue
        url = card.get("url")
        if not isinstance(url, str) or not url.startswith(GOOGLE_PREFIX):
            continue
        found.pop(card.get("file_id"), None)  # a later step moves its file to the end
        found[card.get("file_id")] = {key: card.get(key) for key in CARD_FIELDS}
    return list(found.values())[-CARD_LIMIT:]
