# OpenRouter staging

The router is disabled by default. Existing direct providers remain available when the
switch is off. The desktop receives a scoped Aedrova run token, never the router key.
The existing Codex runtime speaks Responses to the gateway. That runtime remains
responsible for local permissions, tools, project access and test execution. An OpenRouter
model listing does not include a coding agent or certify any model.

## Owner setup

1. In the Aedrova organization at https://openrouter.ai/settings/keys create a staging
   key with a small hard spending limit. Leave production credentials separate.
2. For local checks, save the key after the equals sign in the ignored, private
   `.env.openrouter` file beside this checkout's pyproject.toml. Keep credentials out
   of chat, version control, desktop builds, screenshots and test reports.
3. Add credits in https://openrouter.ai/settings/credits before live inference.
   The account and funding block live qualification only. They do not block offline tests.
4. Confirm that the organization's data retention and search provider terms fit the
   workspace. Aedrova requests zero data retention and rejects unsupported routes.
   Verify the actual endpoints in the activity dashboard before sending user content.

## Qualification

Run offline tests with `uv run pytest -q tests/test_openrouter.py`. Refresh the inventory
with `uv run python -m scripts.sync_router_models`. Review the diff before release.
While enabled, the first catalog request after one hour refreshes reviewed IDs per process.
Failed refreshes retain the previous snapshot. New releases are never auto-approved.

The following optional command makes two paid calls with synthetic inputs. It checks
streaming, model identity, tool arguments, a follow-up tool result, structured output and
usage. It does not run generated code, change approvals, or read customer projects.

```sh
uv run --env-file .env.openrouter python -m scripts.probe_router openai/gpt-6.2-sol --live
```

Repeat per candidate and intended effort using `--effort high` or another tested level.
Do not authorize models based on this smoke test alone. In isolated staging, check a
temporary repository with a failing test, multi-file corrections, patching and repeated
tool calls, permission denial, interrupted streaming, context retrieval, concurrent
seat reservations, source revocation, delegation, search citations and actual dashboard
charges. Compare the same tasks against direct inference. Test each model and effort
independently. The gateway accepts inline text and local functions. Remote images,
server compaction and generic hosted tools remain disabled. Research uses its own
bounded search request. The existing relay converts custom patch calls to functions.
Check live stream compatibility before enabling customer builds.

## Configuration and rollback

Set server environment variables in the staging web service and any already-authorized
worker. Configure the server-only key, set AEDROVA_OPENROUTER_APPROVED to a JSON
object mapping each qualified OpenRouter ID to a list of tested reasoning levels
(an empty list omits explicit effort), and enable AEDROVA_OPENROUTER_ENABLED only
for the pilot. Free access requires anthropic/claude-haiku-5.5. Keep existing
gateway, pilot, worker, approval and write settings intact. No production rollout is implied.

Admins can open AI usage and choose Manage workspace models. Verify a disabled model
is denied to existing runs and Buds. Check different workspace memberships independently.
Auto skips an unavailable model for 60 seconds on the next selection after a 429 or
502–504. A pinned request is never retried on another model. Missing final usage
retains the reservation for reconciliation. Never repeat uncertain tool actions.

For rollback, drain active runs, restore direct provider credentials and approved model
profiles, disable AEDROVA_OPENROUTER_ENABLED on the web and worker services and restart.
New runs are required. Router restrictions apply to the routed service only. Ensure
the direct configuration respects the same workspace requirements before resuming traffic.
