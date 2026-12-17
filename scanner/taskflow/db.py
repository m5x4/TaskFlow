"""Database access. Every query lives here; nothing else imports psycopg.

All writes are parameterized. Model output is passed as bound values, never
interpolated into SQL — that boundary is what keeps text from an untrusted
email from being able to influence a statement.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlparse

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from .config import SCANNER_ROOT, ConfigError, Settings
from .models import EmailMessage, ExtractedTask, clamp_confidence, parse_due_date
from .whitelist import ApprovedSender

MIGRATIONS_DIR = SCANNER_ROOT.parent / "migrations"

# Every owned row is scoped by user_id, and every scoping clause is written as
# `user_id is not distinct from %s` rather than `= %s`. Passing None then means
# "the rows with no owner" instead of matching nothing, which is what keeps a
# single-user install — where every row predates sign-in and user_id is NULL —
# working unchanged while the multi-user path is built around it. Migration 005
# retires the NULL era; this spelling stays correct either way.
UserId = uuid.UUID | None


@contextmanager
def connect(settings: Settings) -> Iterator[psycopg.Connection]:
    """Open a connection with dict rows.

    Supabase's transaction pooler (port 6543) cannot handle the prepared
    statements psycopg3 starts using after a few executions. The session pooler
    (5432) is what .env.example recommends, but detect the other case and
    disable prepared statements rather than failing with a confusing
    "prepared statement already exists" error mid-scan.
    """
    try:
        port = urlparse(settings.database_url).port
    except ValueError as exc:
        # urlparse fails on the port when the password contains an unencoded
        # character that changes where the URI splits. Supabase generates
        # passwords that can include these, so this is a common first-run
        # failure and the raw error ("Port could not be cast to integer") gives
        # no hint about the cause.
        raise ConfigError(
            "DATABASE_URL could not be parsed. This usually means your database "
            "password contains a character that has meaning in a URL — most "
            "often @, but also : / ? # [ ] %.\n\n"
            "Percent-encode it in the password portion of the URI:\n"
            "    @ -> %40    : -> %3A    / -> %2F    ? -> %3F\n"
            "    # -> %23    [ -> %5B    ] -> %5D    % -> %25\n\n"
            "To encode yours without pasting it anywhere:\n"
            "    python3 -c \"import urllib.parse,getpass; "
            'print(urllib.parse.quote(getpass.getpass(\'password: \'), safe=\'\'))"\n\n'
            "Or reset it in Supabase (Settings > Database > Reset database "
            "password) and choose one with letters and digits only.\n\n"
            f"Underlying error: {exc}"
        ) from exc

    prepare_threshold = None if port == 6543 else 5

    conn = psycopg.connect(
        settings.database_url,
        row_factory=dict_row,
        prepare_threshold=prepare_threshold,
        connect_timeout=15,
    )
    try:
        yield conn
    finally:
        conn.close()


def check_connection(settings: Settings) -> str:
    """Verify the database is reachable. Returns the server version."""
    with connect(settings) as conn:
        with conn.cursor() as cur:
            cur.execute("select version() as v")
            row = cur.fetchone()
    return (row or {}).get("v", "unknown")


def init_db(settings: Settings) -> list[str]:
    """Apply every migration in order. Migrations are idempotent."""
    applied: list[str] = []
    paths = sorted(MIGRATIONS_DIR.glob("*.sql"))
    if not paths:
        raise FileNotFoundError(f"No migrations found in {MIGRATIONS_DIR}")

    with connect(settings) as conn:
        for path in paths:
            conn.execute(path.read_text())
            applied.append(path.name)
        conn.commit()
    return applied


# ---------------------------------------------------------------------------
# Scan bookkeeping
# ---------------------------------------------------------------------------


def last_covered_epoch(
    conn: psycopg.Connection, user_id: UserId = None
) -> int | None:
    """Where this user's next scan should resume from.

    Only successful runs count, so a crashed scan re-reads its window rather
    than leaving a hole in coverage.

    Scoped per user, and it has to be: a shared maximum would let one mailbox's
    watermark skip past mail another user has never been offered, which is the
    stranded-email bug with more people to lose mail.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            select max(covered_through_epoch) as epoch
              from scan_runs
             where error is null and finished_at is not null
               and scan_kind = 'normal'
               and user_id is not distinct from %s
            """,
            (user_id,),
        )
        row = cur.fetchone()
    return (row or {}).get("epoch")


def approved_senders(conn, user_id: uuid.UUID) -> list[ApprovedSender]:
    rows = conn.execute(
        "select email, added_at, backfill_before from sender_whitelist "
        "where user_id = %s order by email", (user_id,),
    ).fetchall()
    return [ApprovedSender(**row) for row in rows]


def scan_checkpoint(conn, user_id: uuid.UUID) -> tuple[int | None, uuid.UUID | None, bool]:
    row = conn.execute(
        "select scan_checkpoint_at, scan_checkpoint_version, scan_checkpoint_override "
        "from gmail_accounts where user_id = %s", (user_id,),
    ).fetchone()
    if not row:
        return None, None, False
    when = row["scan_checkpoint_at"]
    return (int(when.timestamp()) if when else None,
            row["scan_checkpoint_version"], row["scan_checkpoint_override"])


def complete_sender_backfills(conn, user_id: uuid.UUID, senders: list[ApprovedSender]) -> None:
    # A removed/re-added sender or a newer request must survive an older scan.
    for sender in senders:
        conn.execute(
            "update sender_whitelist set backfill_before = null "
            "where user_id = %s and email = %s and added_at = %s and backfill_before = %s",
            (user_id, sender.email, sender.added_at, sender.backfill_before),
        )
    conn.execute("update gmail_accounts set scan_requested_at = now() where user_id = %s", (user_id,))
    conn.commit()


def start_scan_run(
    conn: psycopg.Connection,
    *,
    user_id: UserId = None,
    progress_total: int = 0,
    backlog_total: int | None = None,
    scan_kind: str = 'normal',
) -> uuid.UUID:
    """Open a run row. `progress_total` is the todo count, not the window size.

    Both numbers are known before the first Gemini call, so the board can draw a
    full progress bar and a backlog figure from the moment a scan starts rather
    than waiting for the first email to land.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            insert into scan_runs (user_id, progress_total, backlog_total, scan_kind,
                                   heartbeat_at)
            values (%s, %s, %s, %s, now())
            returning id
            """,
            (user_id, progress_total, backlog_total, scan_kind),
        )
        run_id = cur.fetchone()["id"]
    conn.commit()
    return run_id


def update_scan_progress(
    conn: psycopg.Connection,
    run_id: uuid.UUID,
    *,
    current: int,
    subject: str | None,
) -> None:
    """Record position before the expensive call, and beat the heartbeat.

    Called before extraction rather than after, so the board shows what is being
    worked on now instead of what finished last — with pacing at 12/min there
    are five seconds of silence between emails to account for.

    Committed on its own because the caller's transaction covers one email and
    gets rolled back when that email fails; progress and the heartbeat have to
    survive that rollback or a run that hits an error looks dead to the lock.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            update scan_runs
               set progress_current = %s,
                   progress_subject = %s,
                   heartbeat_at = now()
             where id = %s
            """,
            (current, (subject or "")[:200] or None, run_id),
        )
    conn.commit()


def set_scan_workload(conn, run_id: uuid.UUID, total: int, backlog: int) -> None:
    conn.execute(
        "update scan_runs set progress_total = %s, backlog_total = %s, "
        "heartbeat_at = now(), progress_subject = null where id = %s",
        (total, backlog, run_id),
    )
    conn.commit()


def update_scan_totals(
    conn, run_id: uuid.UUID, *, emails_seen: int, tasks_created: int, tasks_updated: int,
) -> None:
    """Publish saved work in the email's transaction. The caller commits.

    The board uses emails_seen as its refresh signal, so it must become visible
    in the same commit as the email and its tasks, never before them.
    """
    conn.execute(
        "update scan_runs set emails_seen = %s, tasks_created = %s, "
        "tasks_updated = %s, heartbeat_at = now() where id = %s",
        (emails_seen, tasks_created, tasks_updated, run_id),
    )


def finish_scan_run(
    conn: psycopg.Connection,
    run_id: uuid.UUID,
    *,
    emails_seen: int,
    emails_skipped: int,
    tasks_created: int,
    tasks_updated: int,
    covered_through_epoch: int | None,
    emails_deferred: int = 0,
    error: str | None = None,
    checkpoint_version: uuid.UUID | None = None,
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            update scan_runs
               set finished_at = now(),
                   emails_seen = %s,
                   emails_skipped = %s,
                   tasks_created = %s,
                   tasks_updated = %s,
                   covered_through_epoch = %s,
                   emails_deferred = %s,
                   error = %s,
                   heartbeat_at = now(),
                   progress_subject = null
             where id = %s
            """,
            (
                emails_seen,
                emails_skipped,
                tasks_created,
                tasks_updated,
                covered_through_epoch,
                emails_deferred,
                error,
                run_id,
            ),
        )
    # Save only a complete normal scan, and only if the user has not changed
    # the checkpoint while this run was working from its earlier snapshot.
    if covered_through_epoch is not None and not error and not emails_deferred and checkpoint_version is not None:
        conn.execute(
            "update gmail_accounts a set scan_checkpoint_at = to_timestamp(%s), "
            "scan_checkpoint_override = false from scan_runs s "
            "where s.id = %s and s.scan_kind = 'normal' and a.user_id = s.user_id "
            "and a.scan_checkpoint_version = %s "
            "and (a.scan_checkpoint_at is null or a.scan_checkpoint_at <= to_timestamp(%s))",
            (covered_through_epoch, run_id, checkpoint_version, covered_through_epoch),
        )
    conn.commit()


def seen_message_ids(
    conn: psycopg.Connection, message_ids: list[str], user_id: UserId = None
) -> set[str]:
    """Which of these Gmail messages this user has already processed.

    Scoped because a Gmail message id is not globally unique across mailboxes:
    two people on the same newsletter hold the same id, and an unscoped answer
    would tell the second one their mail was already done.
    """
    if not message_ids:
        return set()
    with conn.cursor() as cur:
        cur.execute(
            """
            select gmail_message_id
              from emails
             where gmail_message_id = any(%s)
               and user_id is not distinct from %s
            """,
            (message_ids, user_id),
        )
        return {r["gmail_message_id"] for r in cur.fetchall()}


def max_received_epoch(
    conn: psycopg.Connection, message_ids: list[str], user_id: UserId = None
) -> int | None:
    """Arrival time of the newest of these messages that has been processed.

    Read after a capped scan commits, when every message in the batch is in the
    table — some written by this run, the rest already there. The newest one's
    arrival time is then exactly how far coverage reaches, which is the
    watermark a truncated scan needs: wall-clock time would claim the part of
    the window the cap left behind.
    """
    if not message_ids:
        return None
    with conn.cursor() as cur:
        cur.execute(
            """
            select max(extract(epoch from received_at))::bigint as epoch
              from emails
             where gmail_message_id = any(%s)
               and user_id is not distinct from %s
            """,
            (message_ids, user_id),
        )
        row = cur.fetchone()
    return (row or {}).get("epoch")


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------


def upsert_email(
    conn: psycopg.Connection,
    email: EmailMessage,
    is_actionable: bool,
    user_id: UserId = None,
) -> uuid.UUID:
    with conn.cursor() as cur:
        cur.execute(
            """
            insert into emails (user_id, gmail_message_id, thread_id, sender,
                                subject, received_at, snippet, body_hash,
                                is_actionable)
                 values (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            -- Conflict target matches emails_user_message_uniq from migration
            -- 002. The constraint is NULLS NOT DISTINCT, so a NULL user_id
            -- still collides with NULL and pre-sign-in dedupe holds.
            on conflict (user_id, gmail_message_id) do update
                    set is_actionable = excluded.is_actionable,
                        processed_at  = now()
              returning id
            """,
            (
                user_id,
                email.gmail_message_id,
                email.thread_id,
                email.sender,
                email.subject,
                email.received_at,
                email.snippet,
                email.body_hash,
                is_actionable,
            ),
        )
        return cur.fetchone()["id"]


def upsert_task(
    conn: psycopg.Connection,
    email_id: uuid.UUID,
    task: ExtractedTask,
    fingerprint: str,
    user_id: UserId = None,
) -> tuple[uuid.UUID, bool]:
    """Insert a task, or refresh an existing one with the same fingerprint.

    Returns (task_id, created). On conflict the description and category are
    refreshed from the newer email, but urgency, impact, and status are left
    alone when manually_edited is set — a human decision outranks a re-run.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            insert into tasks (user_id, email_id, title, description, urgency,
                               impact, category, due_date, confidence,
                               fingerprint)
                 values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            -- Matches tasks_user_fingerprint_uniq from migration 002; see the
            -- note in upsert_email about the NULL user_id. fingerprint itself
            -- is not salted per user — the constraint is what scopes it, so two
            -- people on one thread get a task each rather than sharing one.
            on conflict (user_id, fingerprint) do update
                    set description = excluded.description,
                        category    = excluded.category,
                        due_date    = coalesce(excluded.due_date, tasks.due_date),
                        confidence  = excluded.confidence,
                        urgency     = case when tasks.manually_edited
                                           then tasks.urgency else excluded.urgency end,
                        impact      = case when tasks.manually_edited
                                           then tasks.impact else excluded.impact end
              returning id, (xmax = 0) as created
            """,
            (
                user_id,
                email_id,
                task.title,
                task.description,
                task.urgency,
                task.impact,
                task.category,
                parse_due_date(task.due_date),
                clamp_confidence(task.confidence),
                fingerprint,
            ),
        )
        row = cur.fetchone()
        return row["id"], row["created"]


def replace_task_files(
    conn: psycopg.Connection, task_id: uuid.UUID, files: list[dict[str, Any]]
) -> None:
    """Swap in a fresh set of file suggestions for a task."""
    with conn.cursor() as cur:
        cur.execute("delete from task_files where task_id = %s", (task_id,))
        for f in files:
            cur.execute(
                """
                insert into task_files (task_id, path, reason, confidence)
                     values (%s, %s, %s, %s)
                on conflict (task_id, path) do nothing
                """,
                (
                    task_id,
                    f["path"],
                    f["reason"],
                    clamp_confidence(f["confidence"]),
                ),
            )


# ---------------------------------------------------------------------------
# Reads (CLI)
# ---------------------------------------------------------------------------


def list_tasks(
    conn: psycopg.Connection,
    *,
    user_id: UserId = None,
    statuses: tuple[str, ...] = ("open", "in_progress"),
    category: str | None = None,
) -> list[dict[str, Any]]:
    sql = """
        select t.id, t.title, t.urgency, t.impact, t.category, t.priority_bucket,
               t.status, t.due_date, t.created_at, e.sender, e.subject,
               (select count(*) from task_files f where f.task_id = t.id) as file_count
          from tasks t
          join emails e on e.id = t.email_id
         where t.status = any(%s)
           and t.deleted_at is null
           and t.user_id is not distinct from %s
    """
    params: list[Any] = [list(statuses), user_id]
    if category:
        sql += " and t.category = %s"
        params.append(category)
    sql += """
         order by case t.priority_bucket
                    when 'do_now'    then 0
                    when 'quick_win' then 1
                    when 'schedule'  then 2
                    else 3
                  end,
                  t.created_at desc
    """
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def get_task(
    conn: psycopg.Connection, task_id: str, user_id: UserId = None
) -> dict[str, Any] | None:
    with conn.cursor() as cur:
        cur.execute(
            """
            select t.*, e.sender, e.subject, e.received_at, e.snippet,
                   e.gmail_message_id, e.thread_id
              from tasks t
              join emails e on e.id = t.email_id
             where t.id::text = %s
               and t.deleted_at is null
               and t.user_id is not distinct from %s
            """,
            (task_id, user_id),
        )
        task = cur.fetchone()
        if not task:
            return None
        cur.execute(
            """
            select path, reason, confidence
              from task_files
             where task_id = %s
             order by confidence desc
            """,
            (task["id"],),
        )
        task["files"] = cur.fetchall()
    return task


def set_status(
    conn: psycopg.Connection, task_id: str, status: str, user_id: UserId = None
) -> bool:
    with conn.cursor() as cur:
        cur.execute(
            """
            update tasks
               set status = %s, manually_edited = true
             where id::text = %s
               and deleted_at is null
               and user_id is not distinct from %s
            """,
            (status, task_id, user_id),
        )
        changed = cur.rowcount > 0
    conn.commit()
    return changed


def tasks_needing_files(
    conn: psycopg.Connection, user_id: UserId = None
) -> list[dict[str, Any]]:
    """Open tasks with no file suggestions yet — the backfill worklist."""
    with conn.cursor() as cur:
        cur.execute(
            """
            select t.id, t.title, t.description, t.category
              from tasks t
             where t.status in ('open', 'in_progress')
               and t.deleted_at is null
               and t.user_id is not distinct from %s
               and not exists (select 1 from task_files f where f.task_id = t.id)
             order by t.created_at desc
            """,
            (user_id,),
        )
        return cur.fetchall()


# ---------------------------------------------------------------------------
# Accounts
#
# The web sign-in callback writes gmail_accounts; the scanner reads it. The one
# exception is upsert_gmail_account, which exists so a token can be seeded from
# the CLI without a browser — useful for tests and for recovering an account
# when the board is not running.
# ---------------------------------------------------------------------------


def get_gmail_account(
    conn: psycopg.Connection, user_id: uuid.UUID
) -> dict[str, Any] | None:
    with conn.cursor() as cur:
        cur.execute(
            "select * from gmail_accounts where user_id = %s", (user_id,)
        )
        return cur.fetchone()


def upsert_gmail_account(
    conn: psycopg.Connection,
    user_id: uuid.UUID,
    *,
    email: str,
    refresh_token_enc: str,
) -> None:
    """Store a new encrypted refresh token, clearing any reconnect prompt.

    A fresh grant is exactly what `needs_reconsent` was asking for, so writing
    one resets the flag. `scan_requested_at` is left alone: a scan someone asked
    for before their token lapsed is still a scan they want.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            insert into gmail_accounts (user_id, email, refresh_token_enc)
                 values (%s, %s, %s)
            on conflict (user_id) do update
                    set email             = excluded.email,
                        refresh_token_enc = excluded.refresh_token_enc,
                        needs_reconsent   = false
            """,
            (user_id, email, refresh_token_enc),
        )
    conn.commit()


def set_needs_reconsent(
    conn: psycopg.Connection, user_id: uuid.UUID, value: bool = True
) -> None:
    """Flag an account whose refresh token Google no longer honours.

    Set when a refresh comes back `invalid_grant` — revoked access, or a consent
    that lapsed. The worker stops offering the account so it is not retried
    every poll forever, and the board turns the flag into a reconnect prompt.
    """
    with conn.cursor() as cur:
        cur.execute(
            "update gmail_accounts set needs_reconsent = %s where user_id = %s",
            (value, user_id),
        )
    conn.commit()


def clear_scan_request(
    conn: psycopg.Connection, user_id: uuid.UUID, *, requested_at: Any
) -> None:
    """Retire a served "Scan now" request.

    Guarded on the timestamp the worker saw when it started, so a press that
    lands *during* a scan survives and triggers another pass. Clearing
    unconditionally would swallow it, and the run in flight cannot include mail
    that arrived after it built its window.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            update gmail_accounts
               set scan_requested_at = null
             where user_id = %s
               and scan_requested_at is not distinct from %s
            """,
            (user_id, requested_at),
        )
    conn.commit()


def list_scan_candidates(conn: psycopg.Connection) -> list[dict[str, Any]]:
    """Accounts the worker may scan, each with its most recent run.

    Whether an account is *due* is decided in Python (see worker.py) — this
    returns the facts that decision needs. Ordered least-recently-scanned first,
    so a mailbox that takes the whole cap every time cannot starve the others.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            select a.user_id, a.email, a.refresh_token_enc, a.scan_requested_at,
                   exists (select 1 from sender_whitelist w where w.user_id = a.user_id) as has_senders,
                   a.gmail_query, a.initial_lookback_days, a.max_emails_per_scan,
                   r.id           as last_run_id,
                   r.started_at   as last_started_at,
                   r.finished_at  as last_finished_at,
                   r.heartbeat_at as last_heartbeat_at,
                   r.error        as last_error
              from gmail_accounts a
              left join lateral (
                   select id, started_at, finished_at, heartbeat_at, error
                     from scan_runs s
                    where s.user_id = a.user_id
                    order by s.started_at desc
                    limit 1
              ) r on true
             where a.scan_enabled and not a.needs_reconsent
             order by coalesce(r.started_at, '-infinity'::timestamptz) asc
            """
        )
        return cur.fetchall()


def emails_scanned_recently(
    conn: psycopg.Connection, user_id: uuid.UUID, *, hours: int = 24
) -> int:
    """How many emails this user has spent from the shared Gemini quota.

    A rolling window rather than a calendar day: Gemini's free-tier daily quota
    resets on Pacific midnight, which is neither the server's day nor the user's,
    and a rolling 24 hours needs no timezone to be defensible.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            select coalesce(sum(emails_seen), 0)::int as seen
              from scan_runs
             where user_id = %s
               and started_at > now() - make_interval(hours => %s)
            """,
            (user_id, hours),
        )
        row = cur.fetchone()
    return (row or {}).get("seen", 0)


def user_id_for_email(conn: psycopg.Connection, email: str) -> uuid.UUID | None:
    """Look up a Supabase auth user by address. Supabase only.

    Reads auth.users, which does not exist on a plain Postgres container, so
    callers must be ones that only ever run against the real database — the
    backfill command and `--user`. Case-insensitive: Supabase stores the address
    as the provider sent it, and nobody types it back the same way.
    """
    with conn.cursor() as cur:
        cur.execute(
            "select id from auth.users where lower(email) = lower(%s)", (email,)
        )
        row = cur.fetchone()
    return (row or {}).get("id")


# The tables carrying an ownership column, and the key that must stay unique
# within an owner. scan_runs has no such key — nothing about a run collides.
_OWNED_TABLES: tuple[tuple[str, str | None], ...] = (
    ("emails", "gmail_message_id"),
    ("tasks", "fingerprint"),
    ("scan_runs", None),
)


def unowned_row_counts(conn: psycopg.Connection) -> dict[str, int]:
    """How many rows still predate sign-in, per table.

    Both the preview for a backfill and the check afterwards. Migration 005
    cannot make user_id NOT NULL until every one of these is zero.
    """
    counts: dict[str, int] = {}
    with conn.cursor() as cur:
        for table, _ in _OWNED_TABLES:
            # sql.Identifier rather than an f-string: these names are literals
            # in the tuple above and could not be anything else, but this
            # module's rule is that nothing is interpolated into SQL, and a rule
            # with one exception in it is not a rule anyone can rely on.
            cur.execute(
                sql.SQL(
                    "select count(*)::int as n from {} where user_id is null"
                ).format(sql.Identifier(table))
            )
            counts[table] = cur.fetchone()["n"]
    return counts


def backfill_user_id(
    conn: psycopg.Connection, user_id: uuid.UUID
) -> dict[str, int]:
    """Claim the unowned rows for a user. Returns how many each table gave up.

    The one-time bridge out of the single-user era: rows written before sign-in
    existed have user_id NULL and all belong to whoever was running the scanner.
    This cannot be a migration — the uuid it needs does not exist until that
    person signs in for the first time and Supabase mints one.

    Rows that would collide with something the user already owns are left alone
    rather than claimed. That case is real: sign in, let a scan run under the
    new uuid, then backfill, and the legacy copy of a message now has an owned
    twin. Claiming it would violate emails_user_message_uniq and abort the whole
    backfill partway. The owned row is the newer of the two and wins; call
    `unowned_row_counts` afterwards to see what was left behind, and
    `purge_unowned_duplicates` to clear it.

    Idempotent: a second run finds nothing to claim and reports zeros.
    """
    counts: dict[str, int] = {}
    with conn.cursor() as cur:
        for table, key in _OWNED_TABLES:
            ident = sql.Identifier(table)
            if key is None:
                statement = sql.SQL(
                    "update {} set user_id = %s where user_id is null"
                ).format(ident)
            else:
                statement = sql.SQL(
                    """
                    update {table} as legacy
                       set user_id = %s
                     where legacy.user_id is null
                       and not exists (
                           select 1 from {table} as owned
                            where owned.user_id = %s
                              and owned.{key} = legacy.{key}
                       )
                    """
                ).format(table=ident, key=sql.Identifier(key))
            params = (user_id,) if key is None else (user_id, user_id)
            cur.execute(statement, params)
            counts[table] = cur.rowcount
    conn.commit()
    return counts


def purge_unowned_duplicates(
    conn: psycopg.Connection, user_id: uuid.UUID, *, dry_run: bool = False
) -> dict[str, int]:
    """Delete legacy rows the user already owns a copy of.

    Only reachable after a backfill has left something behind, which means the
    row is a duplicate of one already under this account. Destructive and opt-in
    for a reason: the legacy copy could carry a manual edit its owned twin never
    got, and no automatic rule can tell which of the two a person meant to keep.

    Deleting an email cascades to its tasks, so emails are handled first and the
    task pass only sees rows whose email survived.
    """
    counts: dict[str, int] = {}
    with conn.cursor() as cur:
        for table, key in _OWNED_TABLES:
            if key is None:
                continue
            ident = sql.Identifier(table)
            verb = (
                sql.SQL("select count(*)::int as n from {} as legacy")
                if dry_run
                else sql.SQL("delete from {} as legacy")
            ).format(ident)
            cur.execute(
                verb
                + sql.SQL(
                    """
                     where legacy.user_id is null
                       and exists (
                           select 1 from {table} as owned
                            where owned.user_id = %s
                              and owned.{key} = legacy.{key}
                       )
                    """
                ).format(table=ident, key=sql.Identifier(key)),
                (user_id,),
            )
            counts[table] = cur.fetchone()["n"] if dry_run else cur.rowcount

    if dry_run:
        conn.rollback()
    else:
        conn.commit()
    return counts
