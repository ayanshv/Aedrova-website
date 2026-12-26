"""The size of a build's next request, from the provider's own count of the one before it.

A build sends its whole history again at every step. The provider already counted that history,
and the service recorded the count when the reply was settled. Only the new part needs estimating.

Nothing new is stored and nothing from the client is trusted. A request is recorded under a hash
of its run and its exact body, so the service works out which hash each shorter version of this
request would have had and looks those up. A match proves the same run, model, instructions,
tools and earlier history, byte for byte. Any difference finds nothing, and the normal estimate
is used.
"""

import hashlib
import json
import math

from aedrova_site import request_size

MARGIN = 1.1  # over the recorded count and the new part together
LOOKBACK = 64  # history items; one step adds a few, or a dozen with many calls at once
# The normal estimate has been at most 3.5 times a real count. A count further below it than this
# is not believed: some providers leave cached tokens out.
MOST_OVER = 4


def _dump(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def earlier(body):
    """(number of history items, fingerprint) for each shorter version, longest first."""
    items = body.get("input")
    if not isinstance(items, list) or len(items) < 2:
        return []
    before = "".join(f"{_dump(key)}:{_dump(body[key])}," for key in sorted(body) if key < "input")
    after = "".join(f",{_dump(key)}:{_dump(body[key])}" for key in sorted(body) if key > "input")
    tail = ("]" + after + "}").encode()
    running = hashlib.sha256(b"response:{" + before.encode() + b'"input":[')
    found = []
    for index, item in enumerate(items[:-1]):
        running.update((("," if index else "") + _dump(item)).encode())
        if index + 1 >= len(items) - LOOKBACK:
            whole = running.copy()
            whole.update(tail)
            found.append((index + 1, whole.hexdigest()))
    return found[::-1]


def _count(value):
    return value if type(value) is int and value > 0 else 0


def _details(usage, key):
    value = usage.get(key)
    return value if isinstance(value, dict) else {}


def tokens(store, run, model, body):
    """The request's size, or None when no earlier count is proven to belong to it."""
    versions = earlier(body)
    if not versions:
        return None
    recorded = store.counted_input(run, model, [value for _, value in versions])
    for size, value in versions:
        usage = recorded.get(value)
        if usage is None:
            continue
        known = _count(usage.get("input_tokens"))
        details = _details(usage, "input_tokens_details")
        cached = _count(details.get("cached_tokens")) + _count(details.get("cache_write_tokens"))
        history = {**body, "input": body["input"][:size]}
        if cached > known or known * MOST_OVER < request_size.estimate(history):
            return None
        new = body["input"][size:]
        thought = _count(_details(usage, "output_tokens_details").get("reasoning_tokens"))
        missing = max(0, thought - sum(map(request_size.sealed, new)))
        return math.ceil((known + request_size.added(new) + missing) * MARGIN)
    return None
