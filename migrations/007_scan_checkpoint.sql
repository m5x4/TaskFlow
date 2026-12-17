-- The saved start time is separate from historical proof of scan coverage.
alter table gmail_accounts add column if not exists scan_checkpoint_at timestamptz;
alter table gmail_accounts add column if not exists scan_checkpoint_override boolean not null default false;
alter table gmail_accounts add column if not exists scan_checkpoint_version uuid not null default gen_random_uuid();

-- Bootstrap only untouched accounts. Reapplying cannot overwrite a user edit.
update gmail_accounts a
set scan_checkpoint_at = (
  select to_timestamp(max(s.covered_through_epoch))
  from scan_runs s
  where s.user_id = a.user_id and s.scan_kind = 'normal'
    and s.error is null and s.finished_at is not null and s.emails_deferred = 0
)
where a.scan_checkpoint_at is null and not a.scan_checkpoint_override;

notify pgrst, 'reload schema';
