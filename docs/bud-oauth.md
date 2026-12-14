# Bud account connections — local implementation and owner setup

Browser-based OAuth is implemented for GitHub Apps, Figma, Notion, Supabase
Management API. The native connector card opens the browser after
saving any changed Bud settings, then quietly checks completion. It never
activates another desktop window. Connected requires real successful reads of
all advertised tools for the chosen resource, not just a completed login.

Tokens, refresh tokens, desktop session, PKCE verifier and browser proof are
server-only and encrypted in the private database. Authorization state is hashed,
expires after ten minutes, and is single-use. Browser and desktop accounts must
match. Grants are scoped to one user, workspace, Bud version and resource.
Automatic refresh is serialized across workers; it never extends the user's
selected grant lifetime or recreates a disconnected grant. Revoking access at a
provider requires reauthorization. Aedrova's Disconnect removes its stored grant;
revoke the app in the provider too if you want to remove provider-side consent.

## Current acceptance status

Code and deterministic HTTP/security tests pass locally. Private PostgreSQL DDL
and role isolation are validated in embedded PostgreSQL. Actual provider consent,
refresh and successful reads with owner accounts still require app registration
and real credentials. GitHub is now configured and the owner confirmed live Bud replies.
Supabase completed hosted OAuth and a real project health/region read for Pebble.
Figma is privately published to the owner’s team; its credentials are deployed
and Pebble passed a real file structure/label read.
Notion’s read-only OAuth app and credential deployment are complete; Pebble
passed a real read of the dedicated validation page. Linear was removed at the owner’s request.
Networked PostgreSQL concurrency and live provider acceptance remain gates.
This task does not deploy or change aedrova.com's waitlist mode.

Stripe balance, Instagram professional account data, TikTok Display API, Vercel
and Brave Search continue using verified scoped token connections. Their native
OAuth/installation flows are not part of this phase. No publishing, database
writes, financial transfers or third-party write access are implemented.
Research uses the existing workspace AI provider plus connected search/notes;
there is no invented separate LLM connector.

## Required setup, one provider at a time

These app credentials are registered once by the Aedrova owner. Customers will
click Connect account and consent with their own provider account; they do not
need to create their own developer app.

1. Create a **GitHub App**, not an OAuth App, at
   https://github.com/settings/apps/new. Use a unique name such as
   `Aedrova Buds Development`, homepage `https://aedrova.com`, and callback
   `http://127.0.0.1:8090/buds/oauth/github/callback`. Keep expiring user tokens
   enabled. Disable webhooks during local testing. Repository permissions:
   **Contents, Issues, Pull requests, Deployments: Read-only**; Metadata is
   automatically read-only. Leave account/organization permissions and events
   off. Select **Only on this account** for initial private testing. Create it.
2. On the app's General page, copy its **Client ID** (not numeric App ID),
   generate a client secret and save both locally in the ignored file
   `/Users/ayanshvarma/Documents/Aedrova_site/.env.dots` as
   `AEDROVA_GITHUB_DOT_CLIENT_ID` and `AEDROVA_GITHUB_DOT_CLIENT_SECRET`.
   Never paste secrets into chat, frontend code or Git. This file is mode 0600.
3. Install the GitHub App on **only the repository being tested** using Install
   App. User authorization alone does not grant uninstalled repository access.
4. Restart the local service using `uv run python scripts/run_local_meetings.py
   --with-openai`. Check without exposing credentials:
   `uv run --env-file .env.dots python scripts/check_bud_oauth_setup.py`.
5. Reopen `Aedrova/dist/Aedrova.app`, choose a Bud's GitHub card, enter
   `owner/repository`, choose grant lifetime, click **Connect account**. Sign in
   to the service with the same Google account as the desktop if requested,
   then authorize GitHub. Confirm Connected and request repository evidence.
   Verify refresh, disconnect and second-account isolation before public release.

No new Supabase SQL is introduced by OAuth. The existing connector migration
`/Users/ayanshvarma/Documents/Aedrova/supabase/migrations/202610070004_bud_connectors.sql`
remains necessary to save Buds using the expanded primary providers. The private
OAuth table is created automatically by the service in its restricted schema.

## Additional app registrations

Use the callback whose host matches the service where you are testing. The local
callbacks below work only while the service runs on this Mac. If a provider
requires HTTPS, use an approved shared HTTPS staging service, set its exact
`AEDROVA_ORIGIN`, register that callback and add the same service's Google auth
redirect in Supabase. Do not silently tunnel or enable production release gates.

| Provider | App registration and minimal access | Server fields | Local callback |
|---|---|---|---|
| Figma | https://www.figma.com/developers/apps — file_content:read only; private app for initial team testing, public apps require review | AEDROVA_FIGMA_BUD_CLIENT_ID / CLIENT_SECRET | http://127.0.0.1:8090/buds/oauth/figma/callback |
| Notion | https://www.notion.so/profile/integrations — public integration, Read content only; authorize only the intended page | AEDROVA_NOTION_BUD_CLIENT_ID / CLIENT_SECRET | http://127.0.0.1:8090/buds/oauth/notion/callback |
| Supabase | None: signs in through the hosted MCP server (https://mcp.supabase.com/mcp) with dynamic registration, pinned to one project | none; AEDROVA_SUPABASE_BUD_CLIENT_ID and CLIENT_SECRET are no longer used | https://<approved-service>/buds/oauth/supabase/callback |

The full variable names end in `_BUD_CLIENT_ID` and `_BUD_CLIENT_SECRET`; the
example file `deploy/dots.env.example` contains every exact key. Fill complete
pairs only. Figma files use file keys, Notion uses a page UUID, Supabase uses a
project ref. API readers use fixed hosts and do not follow
redirects. Provider errors never expose returned token payloads.

Production callbacks use `https://<approved-service>/buds/oauth/<provider>/callback`.
Register those separately after the shared service is deployed and authorized.
Keep the legacy GitHub `/dots/github/callback` callback only if its older connection
flow is still used. Public app approval, least-privilege review and live acceptance
are required before offering these integrations to all customers.

## Primary implementation references

- GitHub App user tokens: https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-a-user-access-token-for-a-github-app
- Figma OAuth: https://developers.figma.com/docs/rest-api/oauth-apps/
- Figma refresh endpoint update: https://developers.figma.com/docs/rest-api/changelog/
- Notion authorization: https://developers.notion.com/guides/get-started/authorization
- Supabase Management OAuth: https://supabase.com/docs/guides/integrations/build-a-supabase-oauth-integration
- Supabase scopes: https://supabase.com/docs/guides/integrations/build-a-supabase-oauth-integration/oauth-scopes

## October 8 confirmation and role-gallery pass

All ten current read adapters remain implemented. New OAuth and legacy GitHub
callbacks share the Bud confirmation template, with provider-specific capability
copy. Scoped-token connections show the same Bud/checkmark hierarchy inline in
the native app. Success appears only after real verification. The gallery defaults
to the selected Bud’s specialty; All tools remains an explicit override.

Supabase OAuth registration is the next owner gate. The app’s existing Supabase
auth/database settings do not authorize a Bud to read a customer’s project.
Remaining provider registrations and the remaining scoped provider tokens
still require owner setup and live acceptance. No new deployment or SQL is required
for this presentation change.

## Supabase HTTPS requirement — corrected October 8

Owner credentials are now present locally. Live authorization failed because
Supabase rejected the HTTP loopback callback. Supabase OAuth remains blocked
until an HTTPS service origin and matching registered callback are configured.
The service now reports that requirement and blocks invalid starts before
creating state. Do not change the callback alone: the service, native client,
Google sign-in redirect, and cookies must all use the same approved HTTPS origin.
Do not expose the local service through a tunnel silently. An isolated Render
connection service is the next setup task; aedrova.com stays waitlist-only.
Scoped-token verification remains available independently of OAuth.

The isolated HTTPS service is now deployed and readiness verified at
https://aedrova-connectors.onrender.com. The Supabase Auth, Supabase Management and GitHub callbacks are registered.
The native preview uses the isolated HTTPS connector origin and Google handoff
is verified. Supabase Projects Read passed a real health/region read for Pebble.
Figma activation and live read verification are complete. Other provider reads
are tracked separately in docs/render-connectors.md.

Resource help now appears beside every connector’s resource input. For Supabase:
open the intended project → Project Settings → General → Reference ID, or copy
the value after /project/ in its dashboard URL. This is a project reference,
not a database password, publishable key, or service-role key.

## Notion setup preparation — October 8

Existing public OAuth and page reader implementation remains in place.
Use connection name Aedrova Buds, support contact@aedrova.com, homepage
https://aedrova.com, and redirect
https://aedrova-connectors.onrender.com/buds/oauth/notion/callback.
Read content only; no insert/update/comment/user-information capabilities.
Select only the intended page in Notion’s page picker, avoiding parent pages
that would also grant access to descendants. Aedrova’s reader uses the explicit
page UUID and at most 20 immediate blocks.

Provider credentials must be stored in ignored .env.dots (0600) and, with
specific approval, the isolated Render service’s secret environment fields:
AEDROVA_NOTION_BUD_CLIENT_ID and AEDROVA_NOTION_BUD_CLIENT_SECRET.
The owner approved Developer Terms acceptance, connection creation, credential
transfer to Render, and a read-only test of a dedicated empty validation page.
Aedrova Buds was created with the exact hosted callback and Any workspace
installation scope; Marketplace listing remains unpublished. Read content is
enabled; insert/update content, comments and user information are disabled.
Credentials are saved in ignored .env.dots (0600) and only the isolated Render
service. Deployment dep-db47d4h42hec73ac6nh0 succeeded using existing code 5c93b32.
The empty private page Aedrova connector validation was created. Native OAuth
handoff opened Notion in Safari. After a transient Google sign-in 502, the owner
signed in and completed page consent. A fresh native OAuth attempt succeeded;
Pebble passed the actual page metadata and immediate-block read for the dedicated
validation page. Browser and native app displayed verified read-only connection.
No existing personal page content was read. Live refresh-token renewal is a
separate acceptance gate and was not exercised by this initial connection test.

Official OAuth reference:
https://developers.notion.com/guides/get-started/authorization

## October 10 sign-in-first update

Native OAuth can now start without a resource ID. After consent, authorized
repository/project/page names are offered for selection. Only the selection
creates a grant, after the existing complete read verification. Figma still
requires a file link after consent. TikTok remains automatic for its signed-in
account. No broader permissions are requested. The advanced token option is
collapsed by default. Unsupported login providers are identified honestly.

Discovery uses fixed GitHub/Supabase/Notion API hosts and bounded names/IDs,
not resource contents. Temporary tokens and session context remain encrypted
in the existing ten-minute OAuth state. Selection validates the same account,
workspace membership, Bud version, allowed choice and single-use state before
verifying access; success or failure removes temporary credentials. Desktop
status returns names/IDs only, never tokens. No schema migration is needed.

Local HTTP/security and native UI tests cover the new flow. Fresh real consent,
provider discovery and selection reads remain separate acceptance checks.
Existing installations and private app publication restrictions still apply.
Stripe/Instagram/Vercel/Search are not newly OAuth-enabled by this change.

Deployment d37628c completed on the existing isolated Render connector service
(dep-db4uqnlckfvc738ba3ig). HTTPS readiness returned 200; the selection endpoint
rejects unauthenticated access with 403; unrelated plans remain unavailable (404).
The waitlist website was not redeployed. No credential or provider-scope changes.
398 service/website tests passed. Fresh customer consent remains untested.

## Remaining account flows — October 10

Stripe Apps, Instagram Login and Vercel integration OAuth now have server adapters.
Stripe and Instagram bind the verified returned account automatically; Vercel lists
named projects with installation team scoping. Search has a separate authenticated
Enable web search flow backed by an owner-funded Brave key and durable daily request
caps (100 global, 10/workspace default). No fake Search OAuth. Tokens stay encrypted;
managed Search grants store a pointer, not a copy of the shared key. Read verification
is still required before Connected. Partial/missing registrations remain unavailable.

See docs/account-connector-setup.md for exact registration and acceptance steps.
Prior statement that these adapters are unsupported is superseded for code support,
not account readiness. Stripe passkey/2FA, Meta developer registration, Vercel app
registration/terms and Brave subscription/key remain real setup gates.
