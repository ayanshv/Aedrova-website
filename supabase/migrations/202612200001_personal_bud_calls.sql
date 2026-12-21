begin;

-- Calling a personal Bud into a workspace channel.
--
-- Only the Bud's owner may call it. The call keeps the owner's prompt and a private draft.
-- The draft is readable only by the owner. Nothing reaches the channel until the owner posts
-- it; the post is a shared Bud reply named "<Name>'s Bud".
--
-- Needs, in version order: 202612160003_personal_buds.sql (aedrova_private.personal_buds) and
-- 202611070001/202611140003 (public.agent_reply_history with its shared column). The
-- introduction and monitor-report migrations are optional; their policy clauses are kept when
-- their helper functions exist. Applying either of them AFTER this file rebuilds
-- agent_reply_history_read without the call-post clause, so rerun this file after them.
--
-- Safe to rerun: tables use IF NOT EXISTS, functions use CREATE OR REPLACE, and the policy
-- is rebuilt in place. Staging first. Not applied by a Git push.

create table if not exists aedrova_private.bud_calls (
 id uuid primary key,
 workspace_id uuid not null,
 channel_id uuid not null,
 owner_id uuid not null,
 bud_id uuid not null,
 prompt text not null check (length(btrim(prompt)) between 1 and 4000),
 state text not null default 'drafting'
  check (state in ('drafting','ready','posted','discarded','failed')),
 draft text check (draft is null or length(btrim(draft)) between 1 and 8000),
 error text check (error is null or length(error) <= 300),
 reply_id uuid,
 created_at timestamptz not null default clock_timestamp(),
 updated_at timestamptz not null default clock_timestamp(),
 check (state not in ('ready','posted') or draft is not null),
 foreign key (workspace_id, owner_id)
  references aedrova_private.personal_buds(workspace_id, user_id) on delete cascade,
 foreign key (workspace_id, channel_id)
  references public.channels(workspace_id, id) on delete cascade
);
create index if not exists bud_calls_owner on aedrova_private.bud_calls(owner_id, created_at desc);
alter table aedrova_private.bud_calls enable row level security;
revoke all on aedrova_private.bud_calls from public, anon, authenticated;
grant select on aedrova_private.bud_calls to authenticated;
drop policy if exists bud_calls_owner_read on aedrova_private.bud_calls;
create policy bud_calls_owner_read on aedrova_private.bud_calls for select to authenticated
 using (owner_id = (select auth.uid()));

-- Which shared Bud replies are posted calls. Used only to let channel members read the post.
create table if not exists public.bud_call_posts (
 reply_id uuid primary key references public.agent_reply_history(id) on delete cascade,
 call_id uuid not null unique,
 created_at timestamptz not null default clock_timestamp()
);
alter table public.bud_call_posts enable row level security;
revoke all on public.bud_call_posts from public, anon, authenticated;

create or replace function aedrova_private.is_bud_call_post(p_reply uuid) returns boolean
language sql stable security definer set search_path='' as $$
 select exists(select 1 from public.bud_call_posts p where p.reply_id=p_reply)
$$;
revoke all on function aedrova_private.is_bud_call_post(uuid) from public, anon;
grant execute on function aedrova_private.is_bud_call_post(uuid) to authenticated;

-- A posted call has no prompt message. Every other condition is unchanged.
do $$
declare extra text := ''; begin
 if to_regprocedure('aedrova_private.is_bud_introduction(uuid)') is not null then
  extra := extra || ' or aedrova_private.is_bud_introduction(agent_reply_history.id)';
 end if;
 if to_regprocedure('aedrova_private.is_bud_monitor_report(uuid)') is not null then
  extra := extra || ' or aedrova_private.is_bud_monitor_report(agent_reply_history.id)';
 end if;
 execute format($policy$alter policy agent_reply_history_read on public.agent_reply_history using (
 (author_id=(select auth.uid()) or (shared and (exists (
   select 1 from public.messages p where p.id=agent_reply_history.prompt_id and p.unsent_at is null
 ) or (agent_reply_history.prompt_id is null and (
   aedrova_private.is_bud_call_post(agent_reply_history.id)%s)))))
 and aedrova_private.member_role(workspace_id) in ('owner','admin','member')
 and aedrova_private.can_read_channel(channel_id)
 and not exists(select 1 from unnest(source_channels) s(id) where not aedrova_private.can_read_channel(s.id))
 and (parent_id is null or exists(select 1 from public.messages m
    where m.id=agent_reply_history.parent_id and m.unsent_at is null))
)$policy$, extra);
end $$;

-- Refusals (SQLSTATE): BC403 the caller is not the Bud's owner; 42501 not allowed (not a
-- member, a guest, or cannot read the channel); P0002 not found (also what a non-owner sees
-- for a call that is not theirs); 55000 the call is not in a state that allows this; 22023
-- invalid input; 23505 the id was already used for a different call.

create or replace function aedrova_private.bud_owner_name(p_user uuid) returns text
language sql stable security definer set search_path='' as $$
 select left(coalesce(nullif(btrim(u.raw_user_meta_data->>'full_name'),''),
   nullif(btrim(u.raw_user_meta_data->>'name'),''),
   nullif(split_part(u.email,'@',1),''),'its owner'),60)
 from auth.users u where u.id=p_user
$$;
revoke all on function aedrova_private.bud_owner_name(uuid) from public, anon, authenticated;

create or replace function aedrova_private.bud_call_view(c aedrova_private.bud_calls) returns jsonb
language sql stable set search_path='' as $$
 select jsonb_build_object('id',c.id,'workspace',c.workspace_id,'channel',c.channel_id,
  'owner',c.owner_id,'bud',c.bud_id,'prompt',c.prompt,'state',c.state,'draft',c.draft,
  'error',c.error,'reply',c.reply_id,'created_at',c.created_at,'updated_at',c.updated_at)
$$;
revoke all on function aedrova_private.bud_call_view(aedrova_private.bud_calls) from public, anon;
grant execute on function aedrova_private.bud_call_view(aedrova_private.bud_calls) to authenticated;

-- The owner's own call, locked. Anyone else gets "not found", never a hint it exists.
create or replace function aedrova_private.bud_call_for_owner(p_id uuid, p_actor uuid)
returns aedrova_private.bud_calls
language plpgsql security definer set search_path='' as $$
declare c aedrova_private.bud_calls;
begin
 select * into c from aedrova_private.bud_calls where id=p_id and owner_id=p_actor for update;
 if not found then raise exception 'This Bud call is not available' using errcode='P0002'; end if;
 return c;
end $$;
revoke all on function aedrova_private.bud_call_for_owner(uuid,uuid) from public, anon, authenticated;

create or replace function aedrova_private.can_bud_post(p_workspace uuid, p_channel uuid, p_user uuid)
returns boolean language sql stable security definer set search_path='' as $$
 select exists(
  select 1 from public.channels ch
  join public.workspace_members m on m.workspace_id=ch.workspace_id and m.user_id=p_user
  where ch.id=p_channel and ch.workspace_id=p_workspace and m.role in ('owner','admin','member')
  and ((not ch.private) or exists(select 1 from public.channel_members cm
        where cm.channel_id=ch.id and cm.user_id=p_user)))
$$;
revoke all on function aedrova_private.can_bud_post(uuid,uuid,uuid) from public, anon, authenticated;

create or replace function public.create_bud_call(p_id uuid, p_workspace uuid, p_channel uuid,
 p_bud uuid, p_prompt text) returns jsonb
language plpgsql security definer set search_path='' as $$
declare actor uuid:=aedrova_private.require_user(); bud aedrova_private.personal_buds;
 c aedrova_private.bud_calls; clean text:=btrim(coalesce(p_prompt,''));
begin
 if p_id is null or p_workspace is null or p_channel is null or p_bud is null
  or length(clean) not between 1 and 4000 then
  raise exception 'Say what you want your Bud to do (up to 4,000 characters)' using errcode='22023';
 end if;
 if clean ~ '(sb_secret_|sk-(proj-|ant-)|[sr]k_(live|test)_|whsec_|gh[pousr]_)[A-Za-z0-9_-]{20,}|-----BEGIN .*PRIVATE KEY-----' then
  raise exception 'Remove credentials before calling your Bud' using errcode='22023';
 end if;
 -- The Bud first, so a non-owner is refused by the ownership rule whatever else is true.
 select * into bud from aedrova_private.personal_buds where id=p_bud and workspace_id=p_workspace;
 if not found then
  raise exception 'This Bud is not available in this workspace' using errcode='P0002';
 end if;
 if bud.user_id<>actor then
  raise exception 'Only % can call this Bud', aedrova_private.bud_owner_name(bud.user_id)
   using errcode='BC403';
 end if;
 if not aedrova_private.can_bud_post(p_workspace,p_channel,actor) then
  raise exception 'You need to be a member of this channel to call your Bud there'
   using errcode='42501';
 end if;
 perform pg_advisory_xact_lock(hashtextextended('bud-call:'||p_id::text,0));
 select * into c from aedrova_private.bud_calls where id=p_id;
 if found then
  if c.owner_id<>actor or c.channel_id<>p_channel or c.bud_id<>p_bud or c.prompt<>clean then
   raise exception 'This call id was already used' using errcode='23505';
  end if;
  return aedrova_private.bud_call_view(c);
 end if;
 if (select count(*) from aedrova_private.bud_calls
  where owner_id=actor and created_at>now()-interval '1 hour')>=30 then
  raise exception 'Try again in a little while' using errcode='54000';
 end if;
 insert into aedrova_private.bud_calls(id,workspace_id,channel_id,owner_id,bud_id,prompt)
  values(p_id,p_workspace,p_channel,actor,p_bud,clean) returning * into c;
 return aedrova_private.bud_call_view(c);
end $$;

create or replace function public.bud_call(p_id uuid) returns jsonb
language plpgsql security definer set search_path='' as $$
declare actor uuid:=aedrova_private.require_user(); c aedrova_private.bud_calls;
begin
 c := aedrova_private.bud_call_for_owner(p_id, actor);
 return aedrova_private.bud_call_view(c);
end $$;

-- The owner's app writes the draft its Bud produced (with the owner's connected apps and
-- memory) here, or marks the call failed. The draft stays private to the owner.
create or replace function public.set_bud_call_draft(p_id uuid, p_draft text, p_error text default null)
returns jsonb
language plpgsql security definer set search_path='' as $$
declare actor uuid:=aedrova_private.require_user(); c aedrova_private.bud_calls;
 clean text:=nullif(btrim(coalesce(p_draft,'')),'');
begin
 c := aedrova_private.bud_call_for_owner(p_id, actor);
 if clean is null then
  if p_error is null then
   raise exception 'A draft or an error is needed' using errcode='22023';
  end if;
  if c.state='failed' then return aedrova_private.bud_call_view(c); end if;
  if c.state<>'drafting' then
   raise exception 'This call is already %', c.state using errcode='55000';
  end if;
  update aedrova_private.bud_calls set state='failed',error=left(btrim(p_error),300),
   updated_at=clock_timestamp() where id=c.id returning * into c;
  return aedrova_private.bud_call_view(c);
 end if;
 if length(clean)>8000 or clean ~ '(sb_secret_|sk-(proj-|ant-)|[sr]k_(live|test)_|whsec_|gh[pousr]_)[A-Za-z0-9_-]{20,}|-----BEGIN .*PRIVATE KEY-----' then
  raise exception 'The draft is too long or contains credentials' using errcode='22023';
 end if;
 if c.state='ready' and c.draft=clean then return aedrova_private.bud_call_view(c); end if;
 if c.state<>'drafting' then
  raise exception 'This call is already %', c.state using errcode='55000';
 end if;
 update aedrova_private.bud_calls set state='ready',draft=clean,error=null,
  updated_at=clock_timestamp() where id=c.id returning * into c;
 return aedrova_private.bud_call_view(c);
end $$;

create or replace function public.post_bud_call(p_id uuid) returns jsonb
language plpgsql security definer set search_path='' as $$
declare actor uuid:=aedrova_private.require_user(); c aedrova_private.bud_calls;
 reply uuid; label text;
begin
 c := aedrova_private.bud_call_for_owner(p_id, actor);
 if c.state='posted' then return aedrova_private.bud_call_view(c); end if;
 if c.state<>'ready' then
  raise exception 'Only a ready draft can be posted (this call is %)', c.state using errcode='55000';
 end if;
 -- Rechecked now: the owner may have left the channel or become a guest since the call began.
 if not aedrova_private.can_bud_post(c.workspace_id,c.channel_id,actor) then
  raise exception 'You can no longer post in this channel' using errcode='42501';
 end if;
 perform pg_advisory_xact_lock(hashtextextended('bud-call-post:'||c.id::text,0));
 reply := md5('aedrova:bud-call-post:'||c.id::text)::uuid;
 label := aedrova_private.bud_owner_name(actor)||'''s Bud';
 insert into public.agent_reply_history(id,workspace_id,channel_id,author_id,parent_id,prompt_id,
  agent_name,body,bud_avatar,source_channels,shared)
 values(reply,c.workspace_id,c.channel_id,actor,null,null,label,btrim(c.draft),'{}'::jsonb,
  array[c.channel_id],true)
 on conflict (id) do nothing;
 insert into public.bud_call_posts(reply_id,call_id) values(reply,c.id) on conflict do nothing;
 update aedrova_private.bud_calls set state='posted',reply_id=reply,updated_at=clock_timestamp()
  where id=c.id returning * into c;
 perform aedrova_private.wake_channel_peers(c.channel_id,actor);
 return aedrova_private.bud_call_view(c);
end $$;

create or replace function public.discard_bud_call(p_id uuid) returns jsonb
language plpgsql security definer set search_path='' as $$
declare actor uuid:=aedrova_private.require_user(); c aedrova_private.bud_calls;
begin
 c := aedrova_private.bud_call_for_owner(p_id, actor);
 if c.state='discarded' then return aedrova_private.bud_call_view(c); end if;
 if c.state='posted' then
  raise exception 'This reply was already posted' using errcode='55000';
 end if;
 update aedrova_private.bud_calls set state='discarded',draft=null,updated_at=clock_timestamp()
  where id=c.id returning * into c;
 return aedrova_private.bud_call_view(c);
end $$;

-- What a mention of a personal Bud means for the person who wrote it. A mention by anyone
-- but the owner never starts work; the caller shows the notice instead.
create or replace function public.bud_mention_check(p_workspace uuid, p_bud uuid) returns jsonb
language plpgsql security definer set search_path='' as $$
declare actor uuid:=aedrova_private.require_user(); bud aedrova_private.personal_buds;
 owner_name text;
begin
 if coalesce((select m.role from public.workspace_members m
  where m.workspace_id=p_workspace and m.user_id=actor),'') not in ('owner','admin','member') then
  raise exception 'Not allowed' using errcode='42501';
 end if;
 select * into bud from aedrova_private.personal_buds where id=p_bud and workspace_id=p_workspace;
 if not found then return jsonb_build_object('bud',false); end if;
 if bud.user_id=actor then return jsonb_build_object('bud',true,'allowed',true); end if;
 owner_name := aedrova_private.bud_owner_name(bud.user_id);
 return jsonb_build_object('bud',true,'allowed',false,'owner_name',owner_name,
  'notice','Only '||owner_name||' can call this Bud.');
end $$;

do $$
declare f text; begin
 foreach f in array array[
  'public.create_bud_call(uuid,uuid,uuid,uuid,text)',
  'public.bud_call(uuid)',
  'public.set_bud_call_draft(uuid,text,text)',
  'public.post_bud_call(uuid)',
  'public.discard_bud_call(uuid)',
  'public.bud_mention_check(uuid,uuid)'] loop
  execute format('revoke all on function %s from public, anon', f);
  execute format('grant execute on function %s to authenticated', f);
 end loop;
end $$;
notify pgrst, 'reload schema';
commit;
