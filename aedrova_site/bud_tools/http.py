"""Bounded provider requests and idempotency markers shared by write tools.

Hosts are fixed by each tool module; the model never supplies a URL. A 401 or 403 means the
grant cannot act, so the user is told to reconnect; a rate limit is reported as such. When a
change request was sent but no clear answer came back (a dropped connection, a timeout or a 5xx),
the change may have been made: that raises ``Uncertain`` so it is never reported as a plain
failure that invites a retry. A request that never left (no connection) stays an ordinary
``Denied``.
"""

import json
import re

import httpx

from aedrova_site.store import Denied

LIMIT = 512 * 1024
KEY = re.compile(r"[A-Za-z0-9_:.-]{1,120}")
MARKER = re.compile(r"aedrova:[A-Za-z0-9_:.-]")
READS = frozenset({"GET", "HEAD", "OPTIONS"})
# Raised before any byte of the request reached the provider.
NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.UnsupportedProtocol)


class Uncertain(Denied):
    """A change request was sent but its outcome is unknown; it may have been made."""


class VendorError(Denied):
    """A vendor's refusal. ``str()`` is Aedrova's fixed copy, so vendor text never steers what
    Aedrova does; ``detail`` is the vendor's own text, shown to the model only as untrusted
    data."""

    def __init__(self, message, detail=""):
        super().__init__(message)
        self.detail = detail


def checked_key(key):
    """The worker's idempotency key, restricted so it cannot break out of a marker."""
    if not isinstance(key, str) or not KEY.fullmatch(key):
        raise Denied("Unsupported idempotency key.")
    return key


def no_marker(*texts):
    """Refuse model text that imitates a marker, so a resume can never match a forgery."""
    if any(MARKER.search(text or "") for text in texts):
        raise Denied("Tool input cannot contain an Aedrova marker.")


def _message(response):
    """The provider's ``message`` field from a bounded error body, or an empty string."""
    payload = bytearray()
    for block in response.iter_bytes():
        payload.extend(block)
        if len(payload) > LIMIT:
            return ""
    try:
        message = json.loads(payload).get("message")
    except (ValueError, AttributeError):
        return ""
    return " ".join(message.split()) if isinstance(message, str) else ""


def send(client, name, method, url, *, headers, body=None, form=None, missing=None, refused=None):
    """One provider request; returns the decoded JSON body or raises Denied.

    ``body`` is sent as JSON, ``form`` as a URL-encoded form (Stripe). ``refused`` maps a
    status the provider uses for a clear refusal to a function of its error message that
    returns what the user is told (text, or a ``Denied`` to raise); that answer means nothing
    changed."""
    try:
        with client.stream(method, url, headers=headers, json=body, data=form) as response:
            status = response.status_code
            if refused and status in refused:
                answer = refused[status](_message(response))
                raise answer if isinstance(answer, Denied) else Denied(answer)
            if status == 429 or (
                status == 403
                and (
                    response.headers.get("x-ratelimit-remaining") == "0"
                    or "retry-after" in response.headers
                )
            ):
                raise Denied(name + " rate limit reached. Try again later.")
            if status in {401, 403}:
                raise Denied("Reconnect " + name + " to allow actions.")
            if status in {404, 410}:
                raise Denied(missing or name + " could not find that item.")
            if status in {400, 409, 422}:
                raise Denied(name + " rejected the change. Check the values and try again.")
            if status >= 500 and method.upper() not in READS:
                raise Uncertain(name + " did not answer clearly, so the result is unknown.")
            response.raise_for_status()
            payload = bytearray()
            for block in response.iter_bytes():
                payload.extend(block)
                if len(payload) > LIMIT:
                    raise Denied(name + " returned too much data.")
            result = json.loads(payload)
            if not isinstance(result, (dict, list)):
                raise Denied("Unsupported " + name + " response.")
            return result
    except Denied:
        raise
    except NOT_SENT:
        raise Denied(name + " is temporarily unavailable. Retry shortly.") from None
    except (httpx.HTTPError, ValueError):
        if method.upper() not in READS:
            raise Uncertain(name + " did not answer clearly, so the result is unknown.") from None
        raise Denied(name + " is temporarily unavailable. Retry shortly.") from None
