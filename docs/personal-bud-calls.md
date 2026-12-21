# Calling a personal Bud into a channel

Slice 1 (backend) of the personal-Bud-only design. Every workspace member has one personal Bud.
Only its owner can call it into a channel, for example to write a report. There are no
team-created Buds, and nothing here changes `workspace_dots`.

Status: built and tested locally. Not applied to any hosted Supabase project and not pushed.
Off by default behind `AEDROVA_PERSONAL_BUD_CALLS` (config `personal_bud_calls`).

## The owner-only rule

The rule is enforced in the database, not in the app. Every function runs as the signed-in person
(the website passes the caller's own token, never a service key). `create_bud_call` looks up the
personal Bud by id and refuses unless `personal_buds.user_id` is the caller:

> Only Ada Lovelace can call this Bud

It also requires the caller to be an owner, admin or member of the workspace (guests are refused)
and able to read the channel (private channels need channel membership). A modified app gets the
same refusal. A call is readable, draftable, postable and discardable only by its owner; anyone
else sees "not found", so the call's existence is not revealed.

## States

`drafting` → `ready` → `posted`. A call can also end `discarded` or `failed`.

| From | Action | To |
| --- | --- | --- |
| (new) | create | `drafting` |
| `drafting` | save draft | `ready` |
| `drafting` | save error | `failed` |
| `ready` | post | `posted` |
| `drafting`, `ready`, `failed` | discard | `discarded` (draft erased) |

Create, post and discard are idempotent: a retry returns the same call. Posting a call that is not
`ready`, or discarding a `posted` one, is refused (409).

## Privacy of the draft

The draft lives in `aedrova_private.bud_calls`, readable through the functions only by the owner,
with row-level security restricting direct reads to `owner_id = auth.uid()`. Channel members see
nothing until the owner presses Post. The draft is written by the owner's own app, which runs the
personal Bud with the owner's connected apps and memory (the same private reply path as the owner's
Bud conversation: assistant text is client-supplied and checked for credentials). Calling a Bud
into a channel grants the channel nothing.

Post writes one shared Bud reply to the channel, named "<Name>'s Bud" (the owner's display name),
authored by the owner, using the existing `agent_reply_history` post mechanism, and wakes channel
peers. Reposting returns the same reply.

## API

All routes need sign-in (bearer or session; changes need CSRF for sessions) and return 404 when the
flag is off. Errors are `{"error": "<plain sentence>"}`.

| Route | Purpose |
| --- | --- |
| `POST /api/buds/calls` | `{id, workspace, channel, bud, prompt}` → `{call}`. `id` is chosen by the app. 403 with the rule if not the owner, a guest or not in the channel. |
| `GET /api/buds/calls/{id}` | The owner's call. 404 for anyone else. |
| `POST /api/buds/calls/{id}/draft` | `{draft}` or `{error}` (exactly one) → `ready` or `failed`. |
| `POST /api/buds/calls/{id}/post` | `ready` → `posted`. |
| `POST /api/buds/calls/{id}/discard` | → `discarded`. |
| `POST /api/buds/calls/mention` | `{workspace, bud}` → `{mention: {bud, allowed, owner_name?, notice?}}`. |

Status codes: 403 refused, 404 not found, 409 wrong state or reused id, 422 invalid or credentials,
429 too many calls (30 an hour), 502/503 database trouble.

`call` is `{id, workspace, channel, owner, bud, prompt, state, draft, error, reply, created_at,
updated_at}`.

## Mentions

When a mention token resolves to a personal Bud, the app asks `POST /api/buds/calls/mention`. If
the writer is not the owner, `allowed` is false and `notice` is the plain line to show:
"Only Ada Lovelace can call this Bud." No call or job is created. Workspace Bud mentions
(`/api/buds/tasks/channel`) are unchanged.

## Migration

`supabase/migrations/202612200001_personal_bud_calls.sql`. Needs `202612160003_personal_buds.sql`
and the `agent_reply_history` migrations first. It creates `aedrova_private.bud_calls`,
`public.bud_call_posts`, six functions and rebuilds the `agent_reply_history_read` policy so channel
members can read a posted call; clauses for Bud introductions and monitor reports are kept when
those migrations exist. Safe to rerun. If a later migration rebuilds that policy, rerun this file
afterwards. Copy it to the desktop repo's `supabase/migrations/` if that is where you keep them.

## Tests

- `tests/test_bud_calls_sql.py`: the migration against a throwaway Postgres (pgserver, a dev
  dependency; skipped if absent): owner rule, guests, channels, privacy, RLS, post idempotence,
  rerunning.
- `tests/test_bud_calls_api.py`: the API on top of those real functions.

Run: `uv run pytest tests/test_bud_calls_sql.py tests/test_bud_calls_api.py`.

Not covered: hosted Supabase, PostgREST error shapes beyond a mocked response, real sign-ins, and
the stub schema in `tests/fixtures/sql/bud_calls_stub.sql` standing in for the real tables.
