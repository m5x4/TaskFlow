-- Ownership becomes mandatory, and RLS gets the policies 002 sketched.
--
-- This is the last step of the multi-user migration and the only one that can
-- be blocked by data: user_id cannot be made NOT NULL while rows written before
-- sign-in existed still have none. Those rows are claimed by
--
--     python -m taskflow backfill-user --email you@example.com
--
-- which cannot be a migration, because the uuid it needs does not exist until
-- that person has signed in to the board at least once.

-- ---------------------------------------------------------------------------
-- 1. Row level security policies
--
-- RLS has been enabled with no policies since 001, which denies everything to
-- any key that does not bypass it. That was right when the only readers were
-- the scanner (direct Postgres) and the web app (secret key), and it stays
-- right — both still bypass RLS, so these policies do not enforce the boundary
-- between users today. The explicit .eq("user_id", …) in web/lib/queries.ts
-- does that.
--
-- They are worth creating anyway. The day something reaches these tables with a
-- publishable key — a browser client, an edge function, a dashboard query run
-- as an end user — the difference between "denied by default" and "scoped to
-- its owner" is the difference between a broken feature and a data leak.
--
-- auth.uid() only exists on Supabase, so the whole block is skipped on the
-- plain Postgres container CI and test_db.py run against.
-- ---------------------------------------------------------------------------

do $$
begin
  if not exists (
    select 1 from information_schema.tables
     where table_schema = 'auth' and table_name = 'users'
  ) then
    raise notice
      'auth.users not found — skipping RLS policies. Expected on plain '
      'Postgres, where auth.uid() does not exist.';
    return;
  end if;

  -- Dropped first so re-running this file replaces rather than errors.
  drop policy if exists "own emails"     on emails;
  drop policy if exists "own tasks"      on tasks;
  drop policy if exists "own scan runs"  on scan_runs;
  drop policy if exists "own task files" on task_files;

  create policy "own emails" on emails
    for all using (auth.uid() = user_id) with check (auth.uid() = user_id);

  create policy "own tasks" on tasks
    for all using (auth.uid() = user_id) with check (auth.uid() = user_id);

  create policy "own scan runs" on scan_runs
    for all using (auth.uid() = user_id) with check (auth.uid() = user_id);

  -- task_files has no user_id of its own; ownership is transitive through the
  -- task it belongs to, which is why this one is an EXISTS rather than a
  -- column comparison.
  create policy "own task files" on task_files
    for all using (
      exists (
        select 1 from tasks t
         where t.id = task_files.task_id and t.user_id = auth.uid()
      )
    );
end $$;

-- gmail_accounts deliberately gets no policy. It holds encrypted refresh
-- tokens; RLS is enabled on it and stays closed to everything but the secret
-- key and the scanner's own connection. See migration 004.

-- ---------------------------------------------------------------------------
-- 2. user_id becomes mandatory
--
-- Applied only when there is nothing left to claim. The obvious alternative —
-- letting the ALTER fail and stop the world — is worse than it sounds here:
-- db.init_db applies every migration in one transaction, so a hard failure on
-- this file would roll back 004 as well, and an operator who has not backfilled
-- yet could not create the gmail_accounts table they need in order to sign in
-- and backfill. The order would be impossible to satisfy.
--
-- So this converges instead of failing: run the backfill, run init-db again,
-- and the constraint lands. `taskflow doctor` reports the gap in the meantime,
-- so a skipped tightening is visible rather than silent.
-- ---------------------------------------------------------------------------

do $$
declare
  unowned bigint;
  t       text;
begin
  select (select count(*) from emails    where user_id is null)
       + (select count(*) from tasks     where user_id is null)
       + (select count(*) from scan_runs where user_id is null)
    into unowned;

  if unowned > 0 then
    raise notice
      'Leaving user_id nullable: % row(s) still have no owner. Run '
      '`python -m taskflow backfill-user --email <you>` and apply migrations '
      'again to finish.', unowned;
    return;
  end if;

  foreach t in array array['emails', 'tasks', 'scan_runs'] loop
    execute format('alter table %I alter column user_id set not null', t);
  end loop;

  raise notice 'user_id is now NOT NULL on emails, tasks and scan_runs.';
end $$;
