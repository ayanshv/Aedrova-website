"""Buffer, Stripe, Figma and Vercel actions, and publishing that waits on provider review."""

import json
from urllib.parse import parse_qs

import httpx
import pytest
from cryptography.fernet import Fernet
from test_bud_account_oauth import configured
from test_bud_oauth import system as oauth_system  # noqa: F401
from test_bud_write_tools import KEY, FakeConnections, Recorder, body, tool
from test_dots import system as dot_system  # noqa: F401

from aedrova_site.bud_oauth import WRITE_SCOPE, grantable_scopes
from aedrova_site.bud_tools import tools, validate
from aedrova_site.bud_tools.registry import actions, toolset
from aedrova_site.config import Config
from aedrova_site.store import Denied

ACCOUNT = "acct_Aedrova123"
FILE = "fileKey123"
ORG = "org_1"
PROJECT = "prj_123abc"
TEAM = "team_123abc"


def lines(count):
    return {"data": [{"id": "il_" + str(i)} for i in range(count)], "has_more": False}


def form(request):
    return {k: v[0] for k, v in parse_qs(request.content.decode()).items()}


# ---------------------------------------------------------------- Stripe


def coupon(**extra):
    return {
        "id": "co_1",
        "object": "coupon",
        "percent_off": 20.0,
        "amount_off": None,
        "currency": None,
        "duration": "once",
        "valid": True,
        "metadata": {"aedrova_key": KEY},
        **extra,
    }


def test_stripe_sends_idempotency_key_and_metadata():
    create = tool("stripe.create_coupon")
    recorder = Recorder(
        {
            ("POST", "/v1/coupons"): coupon(),
            ("GET", "/v1/coupons/co_1"): coupon(),
            ("GET", "/v1/coupons?limit=100"): {
                "data": [coupon(id="co_0", metadata={}), coupon()],
                "has_more": False,
            },
        }
    )
    clean = validate(create, {"percent_off": 20, "duration": "once"})
    with recorder.client() as client:
        result = create.run(client, "stripe-token", ACCOUNT, clean, KEY)
        assert create.verify(client, "stripe-token", ACCOUNT, result) is True
        assert create.find(client, "stripe-token", ACCOUNT, KEY)["id"] == "co_1"
    post = recorder.seen[0]
    assert post.url.host == "api.stripe.com"
    assert post.headers["Authorization"] == "Bearer stripe-token"
    assert post.headers["Idempotency-Key"] == KEY
    assert form(post) == {
        "percent_off": "20",
        "duration": "once",
        "metadata[aedrova_key]": KEY,
    }
    assert result["id"] == "co_1" and result["key"] == KEY
    assert "stripe-token" not in json.dumps(result)

    invoice = {
        "id": "in_1",
        "object": "invoice",
        "status": "draft",
        "customer": "cus_123",
        "currency": "usd",
        "subtotal": 3500,
        "metadata": {"aedrova_key": KEY, "aedrova_total": "3500", "aedrova_items": "2"},
    }
    draft = tool("stripe.create_invoice_draft")
    recorder = Recorder(
        {
            ("POST", "/v1/invoices"): invoice,
            ("POST", "/v1/invoiceitems"): {"id": "ii_1", "invoice": "in_1"},
            ("GET", "/v1/invoices/in_1"): invoice,
            ("GET", "/v1/invoices/in_1/lines?limit=100"): lines(2),
            ("GET", "/v1/invoices?customer=cus_123&limit=100"): {
                "data": [invoice],
                "has_more": False,
            },
        }
    )
    clean = validate(
        draft,
        {
            "customer": "cus_123",
            "currency": "usd",
            "items": [
                {"description": "Design", "amount": 3000},
                {"description": "Hosting", "amount": 500},
            ],
        },
    )
    with recorder.client() as client:
        result = draft.run(client, "stripe-token", ACCOUNT, clean, KEY)
        assert draft.verify(client, "stripe-token", ACCOUNT, result) is True
        assert draft.find(client, "stripe-token", ACCOUNT, KEY, clean)["id"] == "in_1"
    posts = [r for r in recorder.seen if r.method == "POST"]
    assert [p.headers["Idempotency-Key"] for p in posts] == [KEY, KEY + ":item:0", KEY + ":item:1"]
    assert form(posts[0]) == {
        "customer": "cus_123",
        "currency": "usd",
        "auto_advance": "false",
        "pending_invoice_items_behavior": "exclude",
        "metadata[aedrova_key]": KEY,
        "metadata[aedrova_total]": "3500",
        "metadata[aedrova_items]": "2",
    }
    assert form(posts[1]) == {
        "customer": "cus_123",
        "invoice": "in_1",
        "currency": "usd",
        "amount": "3000",
        "description": "Design",
        "metadata[aedrova_key]": KEY,
    }
    assert result["total"] == 3500

    refund = {
        "id": "re_1",
        "object": "refund",
        "payment_intent": "pi_123",
        "amount": 1000,
        "currency": "usd",
        "status": "succeeded",
        "metadata": {"aedrova_key": KEY},
    }
    back = tool("stripe.refund")
    recorder = Recorder(
        {
            ("POST", "/v1/refunds"): refund,
            ("GET", "/v1/refunds/re_1"): refund,
            ("GET", "/v1/refunds?payment_intent=pi_123&limit=100"): {
                "data": [refund],
                "has_more": False,
            },
        }
    )
    with recorder.client() as client:
        clean = validate(back, {"payment_intent": "pi_123"})
        result = back.run(client, "t", ACCOUNT, clean, KEY)
        assert back.verify(client, "t", ACCOUNT, result) is True
        assert back.find(client, "t", ACCOUNT, KEY, clean)["id"] == "re_1"
    assert recorder.seen[0].headers["Idempotency-Key"] == KEY
    assert form(recorder.seen[0]) == {"payment_intent": "pi_123", "metadata[aedrova_key]": KEY}

    other = {**refund, "metadata": {"aedrova_key": "task-9:1"}}
    recorder = Recorder({("GET", "/v1/refunds/re_1"): other})
    with recorder.client() as client:
        assert back.verify(client, "t", ACCOUNT, result) is False


def test_stripe_actions_are_consequential():
    names = {"stripe.create_coupon", "stripe.create_invoice_draft", "stripe.refund"}
    writes = {t.name: t for t in tools() if t.provider == "stripe" and t.effect == "write"}
    assert set(writes) == names
    assert all(t.risk == "consequential" for t in writes.values())
    assert all(t.scopes == frozenset({WRITE_SCOPE}) for t in writes.values())
    create = writes["stripe.create_coupon"]
    for bad in (
        {"duration": "once"},
        {"percent_off": 10, "amount_off": 100, "currency": "usd", "duration": "once"},
        {"amount_off": 100, "duration": "once"},
        {"amount_off": 0, "currency": "usd", "duration": "once"},
        {"percent_off": 101, "duration": "once"},
        {"percent_off": 10, "duration": "repeating"},
        {"amount_off": 100, "currency": "US Dollars", "duration": "once"},
    ):
        with pytest.raises(Denied):
            create.run(httpx.Client(), "t", ACCOUNT, validate(create, bad), KEY)
    with pytest.raises(Denied):
        validate(writes["stripe.refund"], {"payment_intent": "pi_1", "amount": 0})
    with pytest.raises(Denied):
        writes["stripe.refund"].run(
            httpx.Client(), "t", ACCOUNT, {"payment_intent": "ch_1/../x"}, KEY
        )
    with pytest.raises(Denied):
        validate(
            writes["stripe.create_invoice_draft"],
            {"customer": "cus_1", "currency": "usd", "items": [{"description": "x", "amount": 0}]},
        )
    with pytest.raises(Denied):
        writes["stripe.create_invoice_draft"].run(
            httpx.Client(),
            "t",
            "https://evil.example",
            {"customer": "cus_1", "currency": "usd", "items": [{"description": "x", "amount": 1}]},
            KEY,
        )


def test_stripe_403_asks_to_reconnect():
    denied = Recorder({("POST", "/v1/refunds"): httpx.Response(403, json={})})
    with denied.client() as client:
        with pytest.raises(Denied, match="Reconnect Stripe to allow actions"):
            tool("stripe.refund").run(client, "t", ACCOUNT, {"payment_intent": "pi_1"}, KEY)


# ---------------------------------------------------------------- Buffer


class BufferAPI:
    """Answers Buffer GraphQL by the first matching operation word."""

    def __init__(self, answers):
        self.answers, self.seen = answers, []

    def __call__(self, request):
        assert request.url.host == "api.buffer.com"
        payload = json.loads(request.content)
        self.seen.append(payload)
        for word, answer in self.answers:
            if word in payload["query"]:
                if isinstance(answer, httpx.Response):
                    return answer
                return httpx.Response(200, json={"data": answer})
        raise AssertionError("Unexpected query " + payload["query"])

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self))


CHANNELS = (
    "channels(",
    {
        "channels": [
            {
                "id": "ch_1",
                "name": "Launch",
                "service": "linkedin",
                "organizationId": ORG,
                "allowedActions": ["scheduleUpdates"],
                "isDisconnected": False,
                "isLocked": False,
                "isQueuePaused": False,
            }
        ]
    },
)


def post(status):
    return ("post(input", {"post": {"id": "p_1", "channelId": "ch_1", "status": status}})


def test_buffer_publish_consequential_draft_low():
    draft, publish = tool("buffer.create_draft"), tool("buffer.publish")
    assert draft.effect == publish.effect == "write"
    assert draft.risk == "low" and publish.risk == "consequential"
    assert draft.scopes == publish.scopes == frozenset({"posts:write"})

    created = (
        "createPost",
        {"createPost": {"post": {"id": "p_1", "channelId": "ch_1", "status": "draft"}}},
    )
    api = BufferAPI([created, CHANNELS, post("draft")])
    clean = validate(draft, {"channel": "ch_1", "text": "Shipping today"})
    with api.client() as client:
        result = draft.run(client, "buf-token", ORG, clean, KEY)
        assert draft.verify(client, "buf-token", ORG, result) is True
    sent = next(p for p in api.seen if "createPost" in p["query"])["variables"]["input"]
    assert sent["channelId"] == "ch_1" and sent["text"] == "Shipping today"
    assert sent["saveToDraft"] is True and sent["needsApproval"] is False
    assert result == {"id": "p_1", "channel": "ch_1", "status": "draft"}

    with BufferAPI([CHANNELS]).client() as client:
        with pytest.raises(Denied, match="channel"):
            draft.run(client, "t", ORG, {"channel": "ch_other", "text": "x"}, KEY)

    published = (
        "publishPostNow",
        {"publishPostNow": {"post": {"id": "p_1", "channelId": "ch_1", "status": "sending"}}},
    )
    api = BufferAPI([published, CHANNELS, post("draft")])
    with api.client() as client:
        result = publish.run(client, "buf-token", ORG, {"draft_id": "p_1"}, KEY)
    assert any("publishPostNow" in p["query"] for p in api.seen)
    assert next(p for p in api.seen if "publishPostNow" in p["query"])["variables"] == {
        "input": {"id": "p_1"}
    }
    with BufferAPI([CHANNELS, post("sending")]).client() as client:
        assert publish.verify(client, "buf-token", ORG, result) is True
    with BufferAPI([CHANNELS, post("draft")]).client() as client:
        assert publish.verify(client, "buf-token", ORG, result) is False
    with BufferAPI([CHANNELS, post("scheduled")]).client() as client:
        with pytest.raises(Denied, match="draft"):
            publish.run(client, "t", ORG, {"draft_id": "p_1"}, KEY)

    unauthorized = BufferAPI([("", httpx.Response(401, json={}))])
    with unauthorized.client() as client:
        with pytest.raises(Denied, match="Reconnect Buffer to allow actions"):
            draft.run(client, "t", ORG, {"channel": "ch_1", "text": "x"}, KEY)


# ---------------------------------------------------------------- Figma


def test_figma_comment_marker_and_verify():
    comment = tool("figma.comment")
    assert comment.effect == "write" and comment.risk == "low"
    assert comment.scopes == frozenset({"file_comments:read", "file_comments:write"})
    message = "Spacing looks off on the hero.\n\naedrova:" + KEY
    row = {"id": "c_1", "file_key": FILE, "message": message}
    recorder = Recorder(
        {
            ("POST", "/v1/files/" + FILE + "/comments"): row,
            ("GET", "/v1/files/" + FILE + "/comments"): {
                "comments": [{"id": "c_0", "message": "Hi"}, row]
            },
        }
    )
    clean = validate(comment, {"message": "Spacing looks off on the hero.  "})
    with recorder.client() as client:
        result = comment.run(client, "figma-token", FILE, clean, KEY)
        assert comment.verify(client, "figma-token", FILE, result) is True
        assert comment.find(client, "figma-token", FILE, KEY)["id"] == "c_1"
        assert comment.find(client, "figma-token", FILE, "task-9:1") is None
    post = recorder.seen[0]
    assert post.url.host == "api.figma.com"
    assert post.headers["Authorization"] == "Bearer figma-token"
    assert body(post) == {"message": message}
    assert result == {
        "id": "c_1",
        "url": "https://www.figma.com/design/" + FILE,
        "key": KEY,
    }
    assert "file_key" not in comment.schema["properties"]
    with pytest.raises(Denied, match="marker"):
        comment.run(httpx.Client(), "t", FILE, {"message": "aedrova:x:1"}, KEY)
    with pytest.raises(Denied):
        comment.run(httpx.Client(), "t", "../files", {"message": "x"}, KEY)


# ---------------------------------------------------------------- Vercel


def deployment(uid, project=PROJECT, **extra):
    return {"id": uid, "uid": uid, "name": "website", "projectId": project, **extra}


def vercel_grant(scopes, config):
    """A Vercel grant whose encrypted envelope holds the team, as a real connection does."""
    cipher = Fernet(Fernet.generate_key())
    connections = FakeConnections("vercel", PROJECT, scopes, config)
    connections.store = type("Store", (), {"cipher": cipher})()
    connections.row["secret"] = cipher.encrypt(
        json.dumps({"kind": "oauth", "access": "v-token", "team": TEAM}).encode()
    ).decode()
    return connections


def grant(provider, resource, scopes, config):
    if provider == "vercel":
        return vercel_grant(scopes, config)
    return FakeConnections(provider, resource, scopes, config)


def test_vercel_redeploy_stays_in_the_project_and_team():
    redeploy = tool("vercel.redeploy")
    assert redeploy.effect == "write" and redeploy.risk == "consequential"
    assert redeploy.scopes == frozenset({WRITE_SCOPE})
    new = deployment("dpl_new", url="website-new.vercel.app", meta={"aedrova_key": KEY})
    recorder = Recorder(
        {
            ("GET", "/v13/deployments/dpl_old?teamId=" + TEAM): deployment(
                "dpl_old", target="production"
            ),
            ("POST", "/v13/deployments?forceNew=1&teamId=" + TEAM): new,
            ("GET", "/v13/deployments/dpl_new?teamId=" + TEAM): new,
            ("GET", "/v6/deployments?projectId=" + PROJECT + "&limit=100&teamId=" + TEAM): {
                "deployments": [deployment("dpl_x", meta={}), new]
            },
        }
    )
    connections = vercel_grant(WRITE_SCOPE, Config(vercel_bud_writes=True))
    result = toolset(connections, {"version": 1}, "u")
    bound, _ = result.resolve("vercel__redeploy", {})
    with recorder.client() as client:
        done = bound.run(client, "v-token", PROJECT, {"deployment_id": "dpl_old"}, KEY)
        assert bound.verify(client, "v-token", PROJECT, done) is True
        assert bound.find(client, "v-token", PROJECT, KEY)["id"] == "dpl_new"
    sent = next(r for r in recorder.seen if r.method == "POST")
    assert sent.headers["Authorization"] == "Bearer v-token"
    assert body(sent) == {
        "name": "website",
        "deploymentId": "dpl_old",
        "project": PROJECT,
        "target": "production",
        "meta": {"aedrova_key": KEY},
    }
    assert done == {
        "id": "dpl_new",
        "url": "https://website-new.vercel.app",
        "from": "dpl_old",
        "key": KEY,
    }
    elsewhere = Recorder(
        {("GET", "/v13/deployments/dpl_old"): deployment("dpl_old", project="prj_other1")}
    )
    with elsewhere.client() as client:
        with pytest.raises(Denied, match="project"):
            redeploy.run(client, "t", PROJECT, {"deployment_id": "dpl_old"}, KEY)
    assert [r.method for r in elsewhere.seen] == ["GET"]


# ---------------------------------------------------------------- flags, review, scopes


@pytest.mark.parametrize("provider,resource", [("stripe", ACCOUNT), ("vercel", PROJECT)])
def test_stripe_and_vercel_writes_follow_their_flags(provider, resource):
    dot = {"version": 1}
    writes = {t.name for t in tools() if t.provider == provider and t.effect == "write"}
    assert writes
    off = grant(provider, resource, WRITE_SCOPE, Config())
    listed = {t.name for t, _ in toolset(off, dot, "u").available}
    assert not writes & listed and actions(off.row, off.dots.config) == "none"
    on = grant(
        provider, resource, "", Config(**{provider + "_bud_writes": True}, bud_tasks_enabled=True)
    )
    assert actions(on.row, on.dots.config) == "reconnect"
    on.row["scopes"] = WRITE_SCOPE
    assert writes <= {t.name for t, _ in toolset(on, dot, "u").available}
    assert actions(on.row, on.dots.config) == "ready"


@pytest.mark.parametrize(
    "provider,resource,name,scope",
    [
        ("instagram", "123456789", "Instagram", "instagram_business_content_publish"),
        ("tiktok", "open-id-1", "TikTok", "video.publish"),
    ],
)
def test_instagram_publish_blocked_pending_review(provider, resource, name, scope):
    publish = tool(provider + ".publish")
    assert publish.effect == "write" and publish.risk == "consequential"
    for scopes in ("", scope):  # not even a grant that somehow holds the scope can use it
        connections = FakeConnections(provider, resource, scopes, Config())
        result = toolset(connections, {"version": 1}, "u")
        assert publish.name not in {t.name for t, _ in result.available}
        blocked = {b["name"]: b for b in result.blocked}
        assert blocked[publish.name] == {
            "name": publish.name,
            "provider": provider,
            "reason": "pending review",
            "fix": "Publishing needs " + name + " app review (in progress)",
        }
        assert actions(connections.row, connections.dots.config) == "none"
    unconnected = toolset(FakeConnections("figma", FILE, "", Config()), {"version": 1}, "u")
    assert {b["name"]: b for b in unconnected.blocked}[publish.name]["reason"] == "pending review"
    with pytest.raises(Denied, match="app review"):
        publish.run(httpx.Client(), "t", resource, {}, KEY)


def test_every_new_write_scope_is_bounded_and_grantable():
    enabled = Config(stripe_bud_writes=True, vercel_bud_writes=True, figma_bud_writes=True)
    for write in (t for t in tools() if t.provider in {"buffer", "figma", "stripe", "vercel"}):
        if write.effect == "write":
            assert write.scopes <= grantable_scopes(enabled, write.provider), write.name
    for provider in ("instagram", "tiktok"):
        assert not tool(provider + ".publish").scopes <= grantable_scopes(enabled, provider)
    assert WRITE_SCOPE not in grantable_scopes(Config(), "stripe")
    assert WRITE_SCOPE not in grantable_scopes(Config(), "vercel")

    def bounded(schema, path):
        kind = schema.get("type")
        if kind == "string":
            assert "maxLength" in schema or "enum" in schema, path
        if kind in {"integer", "number"}:
            assert "maximum" in schema and "minimum" in schema, path
        if kind == "array":
            assert "maxItems" in schema, path
            bounded(schema["items"], path + "[]")
        if kind == "object":
            for key, item in schema.get("properties", {}).items():
                bounded(item, path + "." + key)
            assert "additionalProperties" not in schema, path

    names = {"buffer", "figma", "stripe", "vercel", "instagram", "tiktok"}
    for write in (t for t in tools() if t.effect == "write" and t.provider in names):
        bounded({"type": "object", **write.schema}, write.name)
        assert "resource" not in write.schema.get("properties", {})


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("provider", ["stripe", "vercel"])
def test_stripe_and_vercel_connect_store_write_scope_with_flag(oauth_system, provider, enabled):  # noqa: F811
    def handler(request):
        if provider == "stripe":
            return httpx.Response(
                200,
                json={
                    "access_token": "private-access-token",
                    "refresh_token": "private-refresh-token",
                    "stripe_user_id": ACCOUNT,
                    "scope": "stripe_apps",
                },
            )
        return httpx.Response(200, json={"access_token": "private-vercel-token", "team_id": TEAM})

    oauth, _, _ = configured(oauth_system, provider, handler)
    setattr(oauth.config, provider + "_bud_writes", enabled)
    token = oauth.token(provider, code="code")
    assert (WRITE_SCOPE in token["scopes"]) is enabled


def test_buffer_connect_stores_post_write_scope(oauth_system):  # noqa: F811
    def handler(request):
        return httpx.Response(
            200,
            json={
                "access_token": "private-access-token",
                "refresh_token": "private-refresh-token",
                "token_type": "bearer",
                "expires_in": 3600,
                "scope": "posts:read posts:write account:read offline_access",
            },
        )

    oauth, _, _ = configured(oauth_system, "buffer", handler)
    token = oauth.token("buffer", code="code", verifier="v" * 43)
    assert "posts:write" in token["scopes"]
    assert set(tool("buffer.publish").scopes) <= set(token["scopes"])


@pytest.mark.parametrize(
    "returned,stored",
    [
        (None, {"file_content:read", "file_comments:read", "file_comments:write"}),
        ("file_content:read", {"file_content:read"}),
        (
            "file_content:read,file_comments:read,file_comments:write",
            {"file_content:read", "file_comments:read", "file_comments:write"},
        ),
    ],
)
def test_figma_connect_stores_comment_scopes(oauth_system, returned, stored):  # noqa: F811
    def handler(request):
        answer = {
            "access_token": "oauth-access-private",
            "refresh_token": "oauth-refresh-private",
            "token_type": "bearer",
            "expires_in": 3600,
        }
        if returned:
            answer["scope"] = returned
        return httpx.Response(200, json=answer)

    oauth, _, _ = configured(oauth_system, "figma", handler)
    oauth.config.figma_bud_writes = True
    assert set(oauth.token("figma", code="code", verifier="v" * 43)["scopes"]) == stored
    oauth.config.figma_bud_writes = False
    if returned is None:
        assert oauth.token("figma", code="code", verifier="v" * 43)["scopes"] == [
            "file_content:read"
        ]


def test_figma_still_refuses_scopes_beyond_comments(oauth_system):  # noqa: F811
    def handler(request):
        return httpx.Response(
            200,
            json={
                "access_token": "oauth-access-private",
                "refresh_token": "oauth-refresh-private",
                "token_type": "bearer",
                "expires_in": 3600,
                "scope": "file_content:read,file_content:write",
            },
        )

    oauth, _, _ = configured(oauth_system, "figma", handler)
    with pytest.raises(Denied, match="excessive"):
        oauth.token("figma", code="code", verifier="v" * 43)


def test_stripe_app_manifest_requests_write_permissions():
    from pathlib import Path

    manifest = json.loads(
        (Path(__file__).parents[1] / "integrations/stripe-buds/stripe-app.json").read_text()
    )
    permissions = {p["permission"]: p["purpose"] for p in manifest["permissions"]}
    assert not {"refund_write", "charge_write"} & set(permissions)
    assert {"coupon_write", "invoice_write"} <= set(permissions)
    assert all(permissions[p] for p in ("coupon_write", "invoice_write"))


# ---------------------------------------------------------------- review fixes


@pytest.mark.parametrize("enabled", [True, False])
def test_figma_comments_follow_the_write_flag(oauth_system, enabled):  # noqa: F811
    from urllib.parse import urlparse

    from test_bud_oauth import started

    oauth, _, _, _ = oauth_system
    oauth.config.figma_bud_writes = enabled
    _, _, target = started(oauth_system, "figma", FILE)
    requested = "file_content:read,file_comments:read,file_comments:write"
    assert parse_qs(urlparse(target).query)["scope"] == [
        requested if enabled else "file_content:read"
    ]
    assert WRITE_SCOPE not in grantable_scopes(Config(figma_bud_writes=True), "figma")

    config = Config(figma_bud_writes=enabled, bud_tasks_enabled=True)
    existing = FakeConnections("figma", FILE, "file_content:read", config)
    result = toolset(existing, {"version": 1}, "u")
    listed = {t.name for t, _ in result.available} | {b["name"] for b in result.blocked}
    assert ("figma.comment" in listed) is enabled
    assert actions(existing.row, config) == ("reconnect" if enabled else "none")
    if enabled:
        granted = FakeConnections("figma", FILE, requested.replace(",", " "), config)
        assert "figma.comment" in {
            t.name for t, _ in toolset(granted, {"version": 1}, "u").available
        }
        assert actions(granted.row, config) == "ready"


def test_invoice_with_missing_items_is_not_reported_done():
    draft = tool("stripe.create_invoice_draft")
    invoice = {
        "id": "in_1",
        "status": "draft",
        "customer": "cus_123",
        "currency": "usd",
        "subtotal": 3000,
        "metadata": {"aedrova_key": KEY, "aedrova_total": "3500", "aedrova_items": "2"},
    }
    clean = {
        "customer": "cus_123",
        "currency": "usd",
        "items": [
            {"description": "Design", "amount": 3000},
            {"description": "Hosting", "amount": 500},
        ],
    }
    calls = []

    def items(request):
        calls.append(request)
        if len(calls) == 2:
            return httpx.Response(500, json={})
        return httpx.Response(200, json={"id": "ii_1", "invoice": "in_1"})

    class Crash(Recorder):
        def __call__(self, request):
            if request.url.path == "/v1/invoiceitems":
                self.seen.append(request)
                return items(request)
            return super().__call__(request)

    crash = Crash(
        {
            ("POST", "/v1/invoices"): invoice,
            ("GET", "/v1/invoices?customer=cus_123&limit=100"): {
                "data": [invoice],
                "has_more": False,
            },
            ("GET", "/v1/invoices/in_1"): invoice,
            ("GET", "/v1/invoices/in_1/lines?limit=100"): lines(1),
        }
    )
    with crash.client() as client:
        with pytest.raises(Denied):
            draft.run(client, "t", ACCOUNT, clean, KEY)
        found = draft.find(client, "t", ACCOUNT, KEY, clean)
        assert found["total"] == 3500 and found["items"] == 2
        assert draft.verify(client, "t", ACCOUNT, found) is False


def test_refund_find_is_scoped_to_the_payment_and_pages():
    back = tool("stripe.refund")
    mine = {
        "id": "re_2",
        "payment_intent": "pi_123",
        "amount": 500,
        "currency": "usd",
        "status": "succeeded",
        "metadata": {"aedrova_key": KEY},
    }
    recorder = Recorder(
        {
            ("GET", "/v1/refunds?payment_intent=pi_123&limit=100"): {
                "data": [{**mine, "id": "re_1", "metadata": {}}],
                "has_more": True,
            },
            ("GET", "/v1/refunds?payment_intent=pi_123&limit=100&starting_after=re_1"): {
                "data": [mine],
                "has_more": False,
            },
        }
    )
    with recorder.client() as client:
        assert back.find(client, "t", ACCOUNT, KEY, {"payment_intent": "pi_123"})["id"] == "re_2"
        with pytest.raises(Denied):
            back.find(client, "t", ACCOUNT, KEY)


def test_stripe_branches_and_find_misses():
    back = tool("stripe.refund")
    partial = {
        "id": "re_1",
        "payment_intent": "pi_123",
        "amount": 500,
        "currency": "usd",
        "status": "pending",
        "metadata": {"aedrova_key": KEY},
    }
    recorder = Recorder(
        {
            ("POST", "/v1/refunds"): partial,
            ("GET", "/v1/refunds/re_1"): partial,
            ("GET", "/v1/refunds?payment_intent=pi_9&limit=100"): {
                "data": [{**partial, "metadata": {}}],
                "has_more": False,
            },
        }
    )
    clean = validate(back, {"payment_intent": "pi_123", "amount": 500})
    with recorder.client() as client:
        result = back.run(client, "t", ACCOUNT, clean, KEY)
        assert back.verify(client, "t", ACCOUNT, result) is True
        assert back.find(client, "t", ACCOUNT, KEY, {"payment_intent": "pi_9"}) is None
    assert form(recorder.seen[0]) == {
        "payment_intent": "pi_123",
        "amount": "500",
        "metadata[aedrova_key]": KEY,
    }

    create = tool("stripe.create_coupon")
    fixed = coupon(percent_off=None, amount_off=500, currency="usd", duration="repeating")
    recorder = Recorder(
        {
            ("POST", "/v1/coupons"): fixed,
            ("GET", "/v1/coupons/co_1"): fixed,
            ("GET", "/v1/coupons?limit=100"): {"data": [coupon(metadata={})], "has_more": False},
        }
    )
    clean = validate(
        create,
        {"amount_off": 500, "currency": "USD", "duration": "repeating", "duration_in_months": 3},
    )
    with recorder.client() as client:
        result = create.run(client, "t", ACCOUNT, clean, KEY)
        assert create.verify(client, "t", ACCOUNT, result) is True
        assert create.find(client, "t", ACCOUNT, KEY, clean) is None
    assert form(recorder.seen[0]) == {
        "duration": "repeating",
        "duration_in_months": "3",
        "amount_off": "500",
        "currency": "usd",
        "metadata[aedrova_key]": KEY,
    }


def test_vercel_find_miss_returns_none():
    redeploy = tool("vercel.redeploy")
    recorder = Recorder(
        {
            ("GET", "/v6/deployments?projectId=" + PROJECT + "&limit=100"): {
                "deployments": [deployment("dpl_x", meta={"aedrova_key": "task-9:1"})]
            }
        }
    )
    with recorder.client() as client:
        assert redeploy.find(client, "t", PROJECT, KEY, {"deployment_id": "dpl_old"}) is None


def test_buffer_writes_follow_their_flag_and_tasks_flag():
    dot = {"version": 1}
    writes = {t.name for t in tools() if t.provider == "buffer" and t.effect == "write"}
    assert writes
    scopes = " ".join(sorted(set().union(*(tool(w).scopes for w in writes))))
    # An existing Buffer connection holding every write scope, with every flag off.
    off = FakeConnections("buffer", "org-1", scopes, Config())
    result = toolset(off, dot, "u")
    assert not writes & (
        {t.name for t, _ in result.available} | {b["name"] for b in result.blocked}
    )
    assert actions(off.row, off.dots.config) == "none"
    # Buffer writes on but tasks off: still nothing to reconnect for.
    writes_only = FakeConnections("buffer", "org-1", "", Config(buffer_bud_writes=True))
    assert actions(writes_only.row, writes_only.dots.config) == "none"
    on = FakeConnections(
        "buffer", "org-1", "", Config(buffer_bud_writes=True, bud_tasks_enabled=True)
    )
    assert actions(on.row, on.dots.config) == "reconnect"
    on.row["scopes"] = scopes
    assert writes <= {t.name for t, _ in toolset(on, dot, "u").available}
    assert actions(on.row, on.dots.config) == "ready"


def test_buffer_write_flag_loads_from_the_environment(monkeypatch):
    monkeypatch.setenv("AEDROVA_BUFFER_BUD_WRITES", "true")
    assert Config.load().buffer_bud_writes is True
    monkeypatch.delenv("AEDROVA_BUFFER_BUD_WRITES")
    assert Config.load().buffer_bud_writes is False


@pytest.mark.parametrize("provider,resource", [("stripe", ACCOUNT), ("figma", FILE)])
def test_actions_are_none_while_tasks_are_off(provider, resource):
    scopes = " ".join(
        sorted(
            set().union(
                *(t.scopes for t in tools() if t.provider == provider and t.effect == "write")
            )
        )
    )
    flag = {provider + "_bud_writes": True}
    off = grant(provider, resource, scopes, Config(**flag))
    assert actions(off.row, off.dots.config) == "none"
    on = grant(provider, resource, scopes, Config(**flag, bud_tasks_enabled=True))
    assert actions(on.row, on.dots.config) == "ready"
