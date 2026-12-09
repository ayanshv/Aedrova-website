"""Vercel redeploy inside the connected project.

The project is the grant's resource and the team comes from the stored grant, never the model:
``Teamed.bind`` reads it from the connection's envelope, as the Vercel reads do. The source
deployment must belong to the project. The new deployment carries ``meta.aedrova_key``; Vercel
has no idempotency key, so ``find`` lists the project's newest 100 deployments and matches it.
"""

import json
import re
from urllib.parse import urlencode

from aedrova_site.bud_providers import validate_resource
from aedrova_site.bud_tools.http import checked_key, send
from aedrova_site.bud_tools.registry import Tool, register
from aedrova_site.store import Denied

API = "https://api.vercel.com"
WRITE = frozenset({"aedrova:write"})
DEPLOYMENT = re.compile(r"dpl_[A-Za-z0-9]{1,100}")
TEAM = re.compile(r"team_[A-Za-z0-9]{1,100}")
SCAN = 100  # Vercel's page limit for listing deployments


def _url(path, team, **params):
    if team:
        params["teamId"] = team
    return API + path + ("?" + urlencode(params) if params else "")


def _call(client, token, method, url, body=None):
    row = send(
        client,
        "Vercel",
        method,
        url,
        headers={"Authorization": "Bearer " + token},
        body=body,
        missing="Vercel could not find that deployment.",
    )
    if not isinstance(row, dict):
        raise Denied("Unsupported Vercel response.")
    return row


def _project(resource, team):
    if validate_resource("vercel", resource) != resource:
        raise Denied("Choose a supported tool and resource.")
    if team and not TEAM.fullmatch(team):
        raise Denied("Unsupported Vercel account.")


def _deployment(value):
    if not isinstance(value, str) or not DEPLOYMENT.fullmatch(value):
        raise Denied("Tool input deployment_id is not a Vercel deployment id.")
    return value


def _marked(row, key):
    meta = row.get("meta") if isinstance(row, dict) else None
    return isinstance(meta, dict) and meta.get("aedrova_key") == key


def _result(row, key, source=None):
    uid = row.get("id") or row.get("uid")
    if not isinstance(uid, str) or not DEPLOYMENT.fullmatch(uid):
        raise Denied("Unsupported Vercel response.")
    host = row.get("url")
    return {
        "id": uid,
        "url": "https://" + host if isinstance(host, str) and host else "",
        "from": source,
        "key": key,
    }


def redeploy(client, token, resource, input, key, team=""):
    _project(resource, team)
    checked_key(key)
    source_id = _deployment(input["deployment_id"])
    source = _call(client, token, "GET", _url("/v13/deployments/" + source_id, team))
    if source.get("projectId") != resource or not isinstance(source.get("name"), str):
        raise Denied("That deployment is not in the connected Vercel project.")
    body = {
        "name": source["name"],
        "deploymentId": source_id,
        "project": resource,
        "meta": {"aedrova_key": key},
    }
    if source.get("target") in {"production", "staging"}:
        body["target"] = source["target"]
    row = _call(client, token, "POST", _url("/v13/deployments", team, forceNew=1), body)
    return _result(row, key, source_id)


def verify(client, token, resource, result, team=""):
    _project(resource, team)
    row = _call(client, token, "GET", _url("/v13/deployments/" + _deployment(result["id"]), team))
    return row.get("projectId") == resource and _marked(row, result["key"])


def find(client, token, resource, key, input=None, team=""):
    _project(resource, team)
    checked_key(key)
    rows = _call(
        client, token, "GET", _url("/v6/deployments", team, projectId=resource, limit=SCAN)
    ).get("deployments")
    for row in rows if isinstance(rows, list) else ():
        if _marked(row, key):
            return _result(row, key)
    return None


class Teamed:
    """A Vercel call that takes the team from the stored grant once bound to it."""

    def __init__(self, call):
        self.call = call

    def __call__(self, *args):
        return self.call(*args)

    def bind(self, connections, row, context):
        secret = connections.store.cipher.decrypt(row["secret"].encode()).decode()
        envelope = json.loads(secret) if secret.startswith("{") else {}
        team = envelope.get("team", "") if isinstance(envelope, dict) else ""
        return lambda *args: self.call(*args, team=team)


register(
    Tool(
        name="vercel.redeploy",
        provider="vercel",
        title="Redeploy",
        description="Redeploy an existing deployment of the connected Vercel project.",
        schema={
            "type": "object",
            "properties": {
                "deployment_id": {"type": "string", "maxLength": 104, "description": "dpl_ id"}
            },
            "required": ["deployment_id"],
        },
        effect="write",
        risk="consequential",
        scopes=WRITE,
        run=Teamed(redeploy),
        verify=Teamed(verify),
        find=Teamed(find),
    )
)
