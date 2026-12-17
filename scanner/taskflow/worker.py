"""The scan worker: one process, every user's mailbox.

Replaces the arrangement where the board spawned the scanner as a subprocess.
That only ever worked because the two lived on the same machine and shared one
token.json, and it is exactly what stopped the board from being deployable.

What the worker needs is a database, a Gemini key, and the OAuth client — no
inbox of its own, no browser, no local token. It can run under launchd on a
laptop or in a container next to nothing at all, and moving it does not change
a line of this file.

Two things bring an account round:

- Somebody pressed Scan now, which sets `scan_requested_at` on their row.
- Enough time has passed since their last run (`SCAN_INTERVAL_SECONDS`).

Fairness matters more here than it did with one user. Every mailbox is
extracted through the same free-tier Gemini key, so the work one user creates is
quota another user does not get. Two things keep that honest: a shared
RateLimiter paces the key as a whole rather than per scan, and a per-user daily
budget stops one large mailbox from spending the day before anyone else is
served.
"""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

import psycopg

from . import db, gmail
from .config import ConfigError, Settings
from .extract import is_daily_quota_error
from .pipeline import ScanUser, run_scan
from .ratelimit import RateLimiter
from .token_crypto import TokenCryptoError, decrypt_token

log = logging.getLogger(__name__)

# A run whose heartbeat is older than this is treated as dead, matching
# isScanActive in web/lib/types.ts. The two must agree: the board greys out its
# button on one side of this line and the worker declines to start on the other.
STALE_RUN_SECONDS = 120


@dataclass(frozen=True)
class Candidate:
    """A gmail_accounts row plus its most recent run."""

    user_id: uuid.UUID
    email: str
    refresh_token_enc: str
    scan_requested_at: datetime | None
    gmail_query: str | None
    initial_lookback_days: int | None
    max_emails_per_scan: int | None
    last_started_at: datetime | None
    last_finished_at: datetime | None
    last_heartbeat_at: datetime | None
    has_senders: bool = True

    @property
    def is_running(self) -> bool:
        """Whether a scan for this user looks alive.

        Unfinished is not enough — a killed scanner leaves a row that never
        finishes, and treating that as running would lock the account out
        forever. The heartbeat is what distinguishes the two.
        """
        if self.last_started_at is None or self.last_finished_at is not None:
            return False
        beat = self.last_heartbeat_at or self.last_started_at
        return _age_seconds(beat) < STALE_RUN_SECONDS

    def is_due(self, *, interval_seconds: int) -> bool:
        if not self.has_senders:
            return False
        if self.is_running:
            return False
        if self.last_started_at is None:
            return True
        # A press only counts if it came in after the last run started;
        # otherwise a stale timestamp would re-trigger on every poll.
        if self.scan_requested_at and self.scan_requested_at > self.last_started_at:
            return True
        return _age_seconds(self.last_started_at) >= interval_seconds


def _age_seconds(when: datetime) -> float:
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - when).total_seconds()


def load_candidates(conn) -> list[Candidate]:
    return [
        Candidate(
            user_id=row["user_id"],
            email=row["email"],
            refresh_token_enc=row["refresh_token_enc"],
            scan_requested_at=row["scan_requested_at"],
            gmail_query=row["gmail_query"],
            initial_lookback_days=row["initial_lookback_days"],
            max_emails_per_scan=row["max_emails_per_scan"],
            last_started_at=row["last_started_at"],
            last_finished_at=row["last_finished_at"],
            last_heartbeat_at=row["last_heartbeat_at"],
            has_senders=row["has_senders"],
        )
        for row in db.list_scan_candidates(conn)
    ]


def is_invalid_grant(exc: BaseException) -> bool:
    """Whether Google has stopped honouring a stored refresh token.

    Revoked access, a consent that lapsed, or the 7-day expiry that applies
    while the OAuth app is unpublished. No amount of retrying fixes any of
    them — only the user going back through consent does.
    """
    text = f"{type(exc).__name__}: {exc}".lower()
    return "invalid_grant" in text or "token has been expired or revoked" in text


def is_missing_gmail_scope(exc: BaseException) -> bool:
    """A sign-in grant without Gmail permission requires another consent."""
    text = str(exc).lower()
    return any(marker in text for marker in (
        "invalid_scope", "insufficientpermissions", "access_token_scope_insufficient",
    ))


def _try_lock(conn, user_id: uuid.UUID) -> bool:
    """Take a per-user advisory lock, or report that someone else holds it.

    Belt to the heartbeat's braces. The heartbeat closes the window between two
    workers that both looked before either wrote; this closes it completely, and
    costs one round trip. Two scanners on one mailbox is the failure that
    stranded 23 emails in August 2026 — worth two mechanisms.

    Session-scoped, so it is released explicitly rather than at commit.
    """
    with conn.cursor() as cur:
        cur.execute(
            "select pg_try_advisory_lock(hashtext(%s)) as got",
            (f"taskflow_scan_{user_id}",),
        )
        return bool(cur.fetchone()["got"])


def _unlock(conn, user_id: uuid.UUID) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "select pg_advisory_unlock(hashtext(%s))", (f"taskflow_scan_{user_id}",)
        )


def scan_one(
    settings: Settings, conn, candidate: Candidate, limiter: RateLimiter
) -> bool:
    """Scan one account. Returns False if the whole cycle should stop.

    Only a shared-resource failure stops the cycle — a per-day Gemini quota is
    spent for everybody, so continuing would just walk the remaining users into
    the same wall. Everything else is this user's problem alone and the next
    account still gets its turn.
    """
    requested_at = candidate.scan_requested_at

    spent = db.emails_scanned_recently(conn, candidate.user_id)
    budget = settings.gemini_daily_emails_per_user
    if budget and spent >= budget:
        log.info(
            "%s has used %d/%d emails in the last 24h — skipping.",
            candidate.email, spent, budget,
        )
        return True

    try:
        refresh_token = decrypt_token(
            candidate.refresh_token_enc, settings.gmail_token_enc_key
        )
    except TokenCryptoError as exc:
        # Unreadable rather than rejected: the wrong key, or a corrupted row.
        # Not something the user can fix by signing in again, so the account is
        # flagged but the message says what actually happened.
        log.error("Cannot decrypt the stored token for %s: %s", candidate.email, exc)
        db.set_needs_reconsent(conn, candidate.user_id)
        return True

    user = ScanUser(
        user_id=candidate.user_id,
        email=candidate.email,
        credentials=gmail.credentials_from_refresh_token(settings, refresh_token),
        gmail_query=candidate.gmail_query,
        initial_lookback_days=candidate.initial_lookback_days,
        max_emails_per_scan=candidate.max_emails_per_scan,
    )

    remaining = max(budget - spent, 0) if budget else None

    log.info("Scanning %s", candidate.email)
    try:
        summary = run_scan(settings, user=user, limiter=limiter, limit=remaining)
    except Exception as exc:  # noqa: BLE001 — one account must not end the cycle
        if is_invalid_grant(exc) or is_missing_gmail_scope(exc):
            log.warning("Gmail access for %s is no longer valid.", candidate.email)
            db.set_needs_reconsent(conn, candidate.user_id)
            reason = (
                "Gmail permission is missing. Reconnect Gmail and select the "
                "permission to view your email messages and settings."
                if is_missing_gmail_scope(exc) else str(exc)
            )
            _record_failed_run(conn, candidate.user_id, reason)
            return True

        log.exception("Scan failed for %s", candidate.email)
        _record_failed_run(conn, candidate.user_id, f"{type(exc).__name__}: {exc}")
        return not is_daily_quota_error(exc)
    finally:
        # Cleared even when the scan failed. The request has been served in the
        # sense that matters — retrying it immediately would fail the same way,
        # and the interval will bring the account round again anyway.
        if requested_at is not None:
            db.clear_scan_request(conn, candidate.user_id, requested_at=requested_at)

    log.info(
        "%s: %d email(s), %d task(s) created, %d updated%s",
        candidate.email,
        summary.emails_seen,
        summary.tasks_created,
        summary.tasks_updated,
        " (aborted)" if summary.aborted else "",
    )

    # An abort caused by the shared daily quota ends the cycle; one caused by
    # this account's own trouble does not.
    if summary.aborted and summary.abort_reason and "daily quota" in summary.abort_reason:
        log.warning("Stopping the cycle: %s", summary.abort_reason)
        return False

    return True


def _record_failed_run(conn, user_id: uuid.UUID, error: str) -> None:
    """Leave a trace of a scan that never got as far as opening its own row.

    Without this the board would show the previous, successful run and give no
    sign that anything is wrong — the failure would be visible only in the
    worker's log, which is not where anyone is looking.
    """
    run_id = db.start_scan_run(conn, user_id=user_id)
    db.finish_scan_run(
        conn,
        run_id,
        emails_seen=0,
        emails_skipped=0,
        tasks_created=0,
        tasks_updated=0,
        covered_through_epoch=None,  # claim no coverage
        error=error[:2000],
    )


def run_cycle(settings: Settings, conn, limiter: RateLimiter) -> int:
    """One pass over every due account. Returns how many were scanned."""
    scanned = 0
    for candidate in load_candidates(conn):
        if not candidate.is_due(interval_seconds=settings.scan_interval_seconds):
            continue
        if not _try_lock(conn, candidate.user_id):
            log.debug("Another worker holds the lock for %s", candidate.email)
            continue
        try:
            scanned += 1
            if not scan_one(settings, conn, candidate, limiter):
                break
        finally:
            _unlock(conn, candidate.user_id)
    return scanned


def run_worker(settings: Settings, *, once: bool = False) -> None:
    """Poll for due accounts until interrupted.

    One long-lived database connection: the advisory locks above are
    session-scoped, and reconnecting between cycles would drop them.
    """
    if not settings.gmail_token_enc_key:
        raise ConfigError(
            "GMAIL_TOKEN_ENC_KEY is not set, so stored Gmail tokens cannot be "
            "read. It must match the key the web app encrypts with."
        )

    # Constructed once and shared by every scan in every cycle: the budget being
    # paced belongs to the API key, not to any one user.
    limiter = RateLimiter(settings.gemini_requests_per_minute)

    log.info(
        "Worker started — polling every %ds, scanning each account every %ds.",
        settings.worker_poll_seconds,
        settings.scan_interval_seconds,
    )

    while True:
        try:
            with db.connect(settings) as conn:
                while True:
                    run_cycle(settings, conn, limiter)
                    conn.commit()
                    if once:
                        return
                    time.sleep(settings.worker_poll_seconds)
        except KeyboardInterrupt:
            log.info("Worker stopped.")
            return
        except psycopg.Error as exc:
            # The database going away is expected over a long life — a Supabase
            # restart, a dropped pooler connection. Reconnect rather than exit,
            # or a blip would need a person to notice and restart the worker.
            if once:
                raise
            log.warning("Database connection lost (%s) — reconnecting in %ds.",
                        exc, settings.worker_poll_seconds)
            time.sleep(settings.worker_poll_seconds)
