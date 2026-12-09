"""Publishing that waits on provider app review.

Instagram and TikTok publish only after the provider approves Aedrova's app, so these tools
are registered with the scopes that approval adds (no connection can hold them today) and
``review=True``: the registry always lists them as blocked with the fix below, never offers
them, and never asks the owner to reconnect for them.
"""

from aedrova_site.bud_tools.registry import Tool, register
from aedrova_site.store import Denied

PENDING = {
    "instagram": ("Instagram", "instagram_business_content_publish"),
    "tiktok": ("TikTok", "video.publish"),
}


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
