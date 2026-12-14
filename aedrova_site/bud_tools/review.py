"""Publishing that waits on provider app review.

A provider listed in PENDING publishes only after it approves Aedrova's app. Its tools are
registered with the scopes that approval adds (no connection can hold them yet) and
``review=True``: the registry always lists them as blocked with the fix below, never offers
them, and never asks the owner to reconnect for them. No provider is waiting today.
"""

from aedrova_site.bud_tools.registry import Tool, register
from aedrova_site.store import Denied

PENDING: dict[str, tuple[str, str]] = {}


def _pending(name):
    def run(client, token, resource, input, key):
        raise Denied("Publishing needs " + name + " app review (in progress).")

    return run


for provider, (name, scope) in PENDING.items():
    register(
        Tool(
            name=provider + ".publish",
            provider=provider,
            title="Publish post",
            description="Publish to " + name + ". Waiting on " + name + " app review.",
            schema={"type": "object", "properties": {}, "required": []},
            effect="write",
            risk="consequential",
            scopes=frozenset({scope}),
            run=_pending(name),
            verify=None,
            find=None,
            review=True,
        )
    )
