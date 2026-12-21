-- Minimal stand-ins for the Supabase tables and helpers that migration 202612200001 needs.
-- Shapes are copied from the desktop migrations (identity, messages, agent_reply_history,
-- personal_buds). Only used by tests/test_bud_calls_sql.py against a throwaway Postgres.
do $$ begin
 if not exists(select 1 from pg_roles where rolname='anon') then create role anon nologin; end if;
 if not exists(select 1 from pg_roles where rolname='authenticated') then create role authenticated nologin; end if;
end $$;
create schema auth;
create schema aedrova_private;
grant usage on schema auth, aedrova_private, public to authenticated;
create table auth.users(id uuid primary key, email text, email_confirmed_at timestamptz default now(),
 raw_user_meta_data jsonb not null default '{}');
create function auth.uid() returns uuid language sql stable as
 $$ select nullif(current_setting('request.jwt.claim.sub', true),'')::uuid $$;
create table public.workspaces(id uuid primary key default gen_random_uuid(), name text not null);
create table public.workspace_members(
 workspace_id uuid not null references public.workspaces on delete cascade,
 user_id uuid not null references auth.users on delete cascade,
 role text not null check (role in ('owner','admin','member','guest')),
 primary key (workspace_id, user_id));
create table public.channels(
 id uuid primary key default gen_random_uuid(),
 workspace_id uuid not null references public.workspaces on delete cascade,
 name text not null, private boolean not null default false,
 unique (workspace_id,id), unique (workspace_id,name));
create table public.channel_members(
 workspace_id uuid not null, channel_id uuid not null, user_id uuid not null,
 primary key(channel_id,user_id),
 foreign key(workspace_id,channel_id) references public.channels(workspace_id,id) on delete cascade,
 foreign key(workspace_id,user_id) references public.workspace_members(workspace_id,user_id) on delete cascade);
create table public.messages(id uuid primary key, channel_id uuid not null, unsent_at timestamptz);
create table aedrova_private.personal_buds(
 workspace_id uuid not null, user_id uuid not null, id uuid unique not null default gen_random_uuid(),
 primary key(workspace_id,user_id),
 foreign key(workspace_id,user_id) references public.workspace_members(workspace_id,user_id) on delete cascade);
create table public.agent_reply_history(
 id uuid primary key,
 workspace_id uuid not null references public.workspaces(id) on delete cascade,
 channel_id uuid not null references public.channels(id) on delete cascade,
 author_id uuid not null references auth.users(id) on delete cascade,
 parent_id uuid references public.messages(id) on delete cascade,
 prompt_id uuid references public.messages(id) on delete set null,
 agent_name text not null check (length(btrim(agent_name)) between 1 and 80),
 body text not null check (length(btrim(body)) between 1 and 20000),
 bud_avatar jsonb not null check (jsonb_typeof(bud_avatar) = 'object'),
 source_channels uuid[] not null,
 shared boolean not null default false,
 created_at timestamptz not null default clock_timestamp());
create function aedrova_private.member_role(w uuid) returns text
language sql stable security definer set search_path='' as $$
 select role from public.workspace_members where workspace_id=w and user_id=(select auth.uid()) $$;
create function aedrova_private.can_read_channel(c uuid) returns boolean
language sql stable security definer set search_path='' as $$
 select exists(select 1 from public.channels ch
 join public.workspace_members m on m.workspace_id=ch.workspace_id and m.user_id=(select auth.uid())
 where ch.id=c and ((not ch.private and m.role <> 'guest') or exists(
 select 1 from public.channel_members cm where cm.channel_id=ch.id and cm.user_id=m.user_id))) $$;
create function aedrova_private.require_user() returns uuid
language plpgsql stable security definer set search_path='' as $$
declare u uuid := auth.uid();
begin
 if u is null or not exists(select 1 from auth.users where id=u and email_confirmed_at is not null)
 then raise exception 'A confirmed account is required' using errcode='42501'; end if;
 return u;
end $$;
create table aedrova_private.wakes(channel_id uuid, sender uuid);
create function aedrova_private.wake_channel_peers(c uuid, s uuid) returns void
language sql security definer set search_path='' as $$ insert into aedrova_private.wakes values(c,s) $$;
alter table public.agent_reply_history enable row level security;
revoke all on public.agent_reply_history from public, anon, authenticated;
grant select on public.agent_reply_history to authenticated;
create policy agent_reply_history_read on public.agent_reply_history for select to authenticated using (
 author_id = (select auth.uid())
 and aedrova_private.member_role(workspace_id) in ('owner','admin','member')
 and aedrova_private.can_read_channel(channel_id));
grant select on public.messages to authenticated;
