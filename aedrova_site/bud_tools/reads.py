"""Every existing connector read, exposed through the registry with no per-Bud wiring.

A registered read is unbound: a Toolset binds it to the connections service and grant, after
which it is called like every other tool, ``run(client, token, resource, input, key)``, plus
``mode=`` (what ``access`` returned) so the grant is never decrypted a second time.
"""

from aedrova_site.bud_providers import CATALOG
from aedrova_site.bud_tools.registry import Tool, register
from aedrova_site.store import Denied

READ_SCHEMA = {"type": "object", "properties": {}, "required": []}


def _mode(access_mode, context):
    """The oauth argument BudConnections.read expects, from what BudConnections.access returned.

    Live app research also needs the caller's session and run token."""
    if isinstance(access_mode, dict) and access_mode.get("kind") == "openai_search":
        return {**access_mode, **context}
    return access_mode


class ReadRun:
    """Unbound read; ``bind`` returns the five-argument callable every tool shares."""

    def __init__(self, provider, read):
        self.provider, self.read = provider, read

    def __call__(self, client, token, resource, input, key):
        raise Denied("This read is not connected to a Bud yet.")

    def bind(self, connections, row, context):
        def run(client, token, resource, input, key, *, mode=None):
            """``mode`` is the third value of ``connections.access(row)``; callers that hold
            only the token leave it out and access is asked again."""
            if mode is None:
                _, _, mode = connections.access(row)
            oauth = _mode(mode, context)
            return connections.read(self.provider, token, resource, self.read, oauth=oauth)

        run.takes_mode = True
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
