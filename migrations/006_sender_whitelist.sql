-- Empty lists intentionally pause scanning. Existing tasks are untouched.
create table if not exists sender_whitelist (
  user_id uuid not null references gmail_accounts(user_id) on delete cascade,
  email text not null check (
    length(email) <= 254 and email = lower(email)
    and email ~ '^[a-z0-9.!#$%&''*+/=?^_`{|}~-]+@[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$'
  ),
  added_at timestamptz not null default now(),
  backfill_before timestamptz,
  primary key (user_id, email)
);

-- Only the server secret key and scanner can access these settings.
alter table sender_whitelist enable row level security;

alter table scan_runs add column if not exists scan_kind text not null default 'normal'
  check (scan_kind in ('normal', 'backfill'));

-- Serialize additions on the account row so concurrent requests respect the
-- limit. Duplicates preserve both the original start time and backfill state.
create or replace function add_whitelist_senders(
  p_user_id uuid, p_emails text[], p_backfill boolean default false
) returns void language plpgsql set search_path = public, pg_temp as $$
declare
  n integer;
begin
  perform 1 from gmail_accounts where user_id = p_user_id for update;
  if not found then raise exception 'Connect Gmail before adding senders.'; end if;
  select count(*) into n from (
    select email from sender_whitelist where user_id = p_user_id
    union select unnest(p_emails)
  ) addresses;
  if n > 100 then raise exception 'You can approve up to 100 senders.'; end if;
  insert into sender_whitelist(user_id, email, backfill_before)
    select p_user_id, address, case when p_backfill then now() else null end
    from unnest(p_emails) address
    on conflict (user_id, email) do nothing;
  update gmail_accounts set scan_requested_at = now() where user_id = p_user_id;
end;
$$;

revoke all on function add_whitelist_senders(uuid, text[], boolean) from public;
do $$ begin
  if exists (select 1 from pg_roles where rolname = 'service_role') then
    grant execute on function add_whitelist_senders(uuid, text[], boolean) to service_role;
  end if;
end $$;

notify pgrst, 'reload schema';
