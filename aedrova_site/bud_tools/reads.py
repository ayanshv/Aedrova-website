"""Every existing connector read, exposed through the registry with no per-Bud wiring."""

from aedrova_site.bud_providers import CATALOG
from aedrova_site.bud_tools.registry import Tool, register

READ_SCHEMA = {"type": "object", "properties": {}, "required": []}


def _reader(provider, read):
    def run(client, token, resource, input, key, *, connections, oauth=False):
        """Reads go through BudConnections.read, which owns each provider's HTTP client."""
        return connections.read(provider, token, resource, read, oauth=oauth)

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
                    run=_reader(provider, read),
                    verify=None,
                    find=None,
                )
            )


register_reads()
