-- Per-user Gmail credentials and scan preferences.
--
-- This is the table migration 002 said was still needed: somewhere to keep a
-- Google refresh token per signed-in user, so the scanner can read their inbox
-- without a token.json on the machine that happens to be running it.
--
-- One row per user, keyed on the Supabase auth uuid. A user has exactly one
-- scanned inbox — the account they signed in with — so user_id is the primary
-- key rather than a foreign key on a list of accounts. Scanning a mailbox other
-- than the one you authenticate as would need a different shape here, and is
-- deliberately not supported.
--
-- Nothing in this migration changes single-user behaviour: the table starts
-- empty, and the scanner still falls back to token.json when a scan is not run
-- on behalf of a user.

-- ---------------------------------------------------------------------------
-- The table
--
-- refresh_token_enc holds ciphertext, never a bare token. A Google refresh
-- token is standing read access to someone's mail, so a database dump must not
-- be enough to use it: the key lives in the environment (GMAIL_TOKEN_ENC_KEY),
-- outside this database, and both writers hold it.
--
-- Format is "v1:<base64 nonce>.<base64 ciphertext||tag>", AES-256-GCM. The
-- version prefix exists so a future key rotation can be told apart from the
-- current format rather than guessed at. See scanner/taskflow/token_crypto.py
-- and web/lib/tokenCrypto.ts — the web callback writes, the scanner reads, so
-- the two implementations must agree byte for byte.
-- ---------------------------------------------------------------------------

create table if not exists gmail_accounts (
  user_id               uuid primary key,
  email                 text not null,
  refresh_token_enc     text not null,

  -- Set when Google stops honouring the stored token (the user revoked access,
  -- or consent lapsed). The board reads this to show a reconnect prompt; the
  -- worker reads it to stop retrying a grant that cannot recover on its own.
  needs_reconsent       boolean not null default false,

  -- Lets a user (or an operator) park an account without deleting the token.
  scan_enabled          boolean not null default true,

  -- The "Scan now" queue. The button sets this timestamp and the worker clears
  -- it once a run that started after it completes. A timestamp rather than a
  -- boolean because the worker has to tell "requested before this run started"
  -- from "requested while it was running" — the second case must survive and
  -- trigger another pass.
  scan_requested_at     timestamptz,

  -- Per-user overrides for the scan window. NULL means "use the scanner's
  -- configured default", so changing the default in .env still moves everyone
  -- who has not chosen otherwise.
  gmail_query           text,
  initial_lookback_days integer,
  max_emails_per_scan   integer,

  created_at            timestamptz not null default now(),
  updated_at            timestamptz not null default now()
);

-- The worker asks "who is due?" on every poll, and the answer is almost always
-- a short list out of a longer table.
create index if not exists gmail_accounts_due_idx
  on gmail_accounts (scan_requested_at)
  where scan_enabled and not needs_reconsent;

-- ---------------------------------------------------------------------------
-- updated_at maintenance
--
-- Reuses set_updated_at() from 001. Dropped and recreated so re-running this
-- file is a no-op rather than a duplicate-trigger error.
-- ---------------------------------------------------------------------------

drop trigger if exists gmail_accounts_set_updated_at on gmail_accounts;
create trigger gmail_accounts_set_updated_at
  before update on gmail_accounts
  for each row execute function set_updated_at();

-- ---------------------------------------------------------------------------
-- Foreign key to auth.users — Supabase only
--
-- Same guard as migration 002: the auth schema exists on Supabase but not on
-- the plain Postgres container scanner/test_db.py and CI run against.
--
-- ON DELETE CASCADE means deleting the auth user takes the token with it, which
-- is the behaviour you want from a "delete my account" button.
-- ---------------------------------------------------------------------------

do $$
begin
  if not exists (
    select 1 from information_schema.tables
     where table_schema = 'auth' and table_name = 'users'
  ) then
    raise notice
      'auth.users not found — skipping gmail_accounts foreign key. Expected '
      'on plain Postgres; on Supabase it means this ran somewhere unexpected.';
    return;
  end if;

  if not exists (
    select 1 from pg_constraint where conname = 'gmail_accounts_user_id_fkey'
  ) then
    alter table gmail_accounts add constraint gmail_accounts_user_id_fkey
      foreign key (user_id) references auth.users(id) on delete cascade;
  end if;
end $$;

-- ---------------------------------------------------------------------------
-- Row level security
--
-- Enabled with no policies, and unlike the other four tables that is permanent
-- rather than provisional. Migration 005 gives emails/tasks/scan_runs policies
-- so a browser session can read its own rows; this table gets none, ever. Only
-- the secret key (the auth callback, writing) and the scanner's direct Postgres
-- connection (reading) have any business touching an encrypted refresh token,
-- and both bypass RLS. A publishable key must find this table empty.
-- ---------------------------------------------------------------------------

alter table gmail_accounts enable row level security;
