"""Every existing connector read, exposed through the registry with no per-Bud wiring.

A registered read is unbound: a Toolset binds it to the connections service and grant, after
which it is called like every other tool, ``run(client, token, resource, input, key)``.
"""

import json

from aedrova_site.bud_providers import CATALOG
from aedrova_site.bud_tools.registry import Tool, register
from aedrova_site.store import Denied

READ_SCHEMA = {"type": "object", "properties": {}, "required": []}


def _mode(connections, row, context):
    """The oauth argument BudConnections.read expects, as BudConnections.access derives it."""
    secret = connections.store.cipher.decrypt(row["secret"].encode()).decode()
    if not secret.startswith("{"):
        return False
    envelope = json.loads(secret)
    kind = envelope.get("kind")
    if kind == "openai_search":
        return {**envelope, **context}
    if kind == "managed_search" or row["provider"] == "vercel":
        return envelope
    return True


class ReadRun:
    """Unbound read; ``bind`` returns the five-argument callable every tool shares."""

    def __init__(self, provider, read):
        self.provider, self.read = provider, read

    def __call__(self, client, token, resource, input, key):
        raise Denied("This read is not connected to a Bud yet.")

    def bind(self, connections, row, context):
        def run(client, token, resource, input, key):
            oauth = _mode(connections, row, context)
            return connections.read(self.provider, token, resource, self.read, oauth=oauth)

        return run


def register_reads():
    for provider, (name, _, _, hint, reads) in CATALOG.items():
        for read, title in reads.items():
            register(
                Tool(
                    name=provider + ".read_" + read,
                    provider=provider,
                    title=title,
                    description="Read "
                    + title.lower()
                    + " from the connected "
                    + name
                    + " "
                    + hint
                    + ".",
                    schema=READ_SCHEMA,
                    effect="read",
                    risk="low",
                    scopes=frozenset(),
                    run=ReadRun(provider, read),
                    verify=None,
                    find=None,
                )
            )


register_reads()
