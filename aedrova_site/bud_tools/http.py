"""Bounded provider requests and idempotency markers shared by write tools.

Hosts are fixed by each tool module; the model never supplies a URL. A 401 or 403 means the
grant cannot act, so the user is told to reconnect; a rate limit is reported as such.
"""

import json
import re

import httpx

from aedrova_site.store import Denied

LIMIT = 512 * 1024
KEY = re.compile(r"[A-Za-z0-9_:.-]{1,120}")
MARKER = re.compile(r"aedrova:[A-Za-z0-9_:.-]")


def checked_key(key):
    """The worker's idempotency key, restricted so it cannot break out of a marker."""
    if not isinstance(key, str) or not KEY.fullmatch(key):
        raise Denied("Unsupported idempotency key.")
    return key


def no_marker(*texts):
    """Refuse model text that imitates a marker, so a resume can never match a forgery."""
    if any(MARKER.search(text or "") for text in texts):
        raise Denied("Tool input cannot contain an Aedrova marker.")


def send(client, name, method, url, *, headers, body=None, form=None, missing=None):
    """One provider request; returns the decoded JSON body or raises Denied.

    ``body`` is sent as JSON, ``form`` as a URL-encoded form (Stripe)."""
    try:
        with client.stream(method, url, headers=headers, json=body, data=form) as response:
            status = response.status_code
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
    except (httpx.HTTPError, ValueError):
        raise Denied(name + " is temporarily unavailable. Retry shortly.") from None
