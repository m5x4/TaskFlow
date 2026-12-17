"""Scan orchestration: fetch → extract → persist."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any

from . import db, gmail
from .config import ConfigError, Settings
from .extract import extract_tasks, is_daily_quota_error, is_quota_error, make_client
from .models import ExtractedTask, fingerprint, priority_bucket
from .ratelimit import RateLimiter
from .repo_index import RepoIndex, build_index
from .whitelist import build_whitelist_query, sender_allowed

log = logging.getLogger(__name__)


# Consecutive per-minute rejections that mean pacing is misconfigured rather
# than unlucky. With pacing and retry both working this should be unreachable;
# reaching it means GEMINI_REQUESTS_PER_MINUTE is above the model's real limit.
MAX_CONSECUTIVE_QUOTA_ERRORS = 3


def abort_reason(
    exc: BaseException, consecutive_quota_errors: int, settings: Settings
) -> str | None:
    """Why the scan should stop here, or None to keep going.

    Some failures make the rest of the batch pointless — continuing just burns
    quota to rediscover the same rejection. Stopping leaves the watermark
    untouched, so the next scan re-reads this same window and nothing is lost.

    Pulled out of the scan loop so it can be tested without a live inbox.
    """
    if is_daily_quota_error(exc):
        return (
            "Gemini's daily quota is exhausted. The remaining emails would all "
            "fail, so the scan stopped. Nothing was lost — the next scan resumes "
            "from the same point once the quota resets."
        )

    if consecutive_quota_errors >= MAX_CONSECUTIVE_QUOTA_ERRORS:
        return (
            f"{consecutive_quota_errors} rate-limit rejections in a row despite "
            f"pacing at {settings.gemini_requests_per_minute}/min. "
            f"GEMINI_REQUESTS_PER_MINUTE is probably above what "
            f"{settings.gemini_model} actually allows — lower it in scanner/.env "
            f"and scan again."
        )

    return None


@dataclass(frozen=True)
class ScanUser:
    """One account to scan on behalf of.

    Assembled by the worker from a gmail_accounts row: the credentials come from
    that user's stored refresh token rather than token.json, and the three
    optional fields override the scan window for this user only, leaving None to
    mean "whatever scanner/.env says".

    Every scan uses the owner's saved sender whitelist.
    """

    user_id: uuid.UUID
    email: str
    credentials: Any
    gmail_query: str | None = None
    initial_lookback_days: int | None = None
    max_emails_per_scan: int | None = None


def _effective_settings(settings: Settings, user: ScanUser | None) -> Settings:
    """Fold a user's overrides into the process-wide settings.

    Settings is frozen and built once from the environment, so a per-user copy
    is the honest way to express "this user reaches back 30 days and everyone
    else reaches back 7" — every function downstream keeps taking one Settings
    and does not need to know a user exists.
    """
    if user is None:
        return settings

    overrides: dict[str, Any] = {}
    if user.gmail_query:
        overrides["gmail_query"] = user.gmail_query
    if user.initial_lookback_days:
        overrides["initial_lookback_days"] = user.initial_lookback_days
    if user.max_emails_per_scan:
        overrides["max_emails_per_scan"] = user.max_emails_per_scan

    return replace(settings, **overrides) if overrides else settings


@dataclass
class ScanSummary:
    emails_seen: int = 0
    emails_skipped: int = 0
    emails_actionable: int = 0
    tasks_created: int = 0
    tasks_updated: int = 0
    errors: list[str] = field(default_factory=list)
    preview: list[tuple[str, ExtractedTask]] = field(default_factory=list)
    dry_run: bool = False
    aborted: bool = False
    abort_reason: str | None = None
    emails_remaining: int = 0
    emails_deferred: int = 0
    seconds_paced: float = 0.0

    @property
    def ok(self) -> bool:
        return not self.errors


def run_scan(
    settings: Settings,
    *,
    user: ScanUser | None = None,
    limiter: RateLimiter | None = None,
    limit: int | None = None,
    dry_run: bool = False,
    on_progress=None,
    on_start=None,
) -> ScanSummary:
    """Process new mail into tasks.

    A dry run still reads Gmail and calls the model — that is the part worth
    previewing — but writes nothing and does not advance the scan watermark,
    so the same emails are picked up again on the next real scan.

    `user` is required: it identifies the whitelist, mailbox, checkpoint and
    owner of all rows written. A pending historical request uses a separate
    fixed three-day window and never advances the normal checkpoint.

    `limiter` lets the worker share one rate limiter across every user in a
    cycle. The pacing budget belongs to the Gemini API key, not to a scan, and
    every user's mail goes through the same key — a fresh limiter per user would
    pace each one correctly and still collectively blow the quota.
    """
    settings = _effective_settings(settings, user)
    user_id = user.user_id if user else None

    summary = ScanSummary(dry_run=dry_run)
    max_emails = min(limit, settings.max_emails_per_scan) if limit is not None else settings.max_emails_per_scan
    if user is None:
        raise ConfigError("Scanning requires an approved sender list. Use scan --user <your email> and manage senders on the board.")
    if max_emails <= 0:
        raise ConfigError("The scan limit must be greater than zero.")

    index = build_index(settings.target_repo_path, settings.max_index_files)
    if index.is_empty:
        log.info("No repository indexed — tasks will have no file suggestions.")
    else:
        log.info("Indexed %d files from %s", len(index.entries), index.root)

    limiter = limiter or RateLimiter(settings.gemini_requests_per_minute)

    with db.connect(settings) as conn:
        senders = db.approved_senders(conn, user_id)
        if not senders:
            raise ConfigError("Add a sender to start scanning. Manage approved senders on the board.")
        saved_epoch, checkpoint_version, checkpoint_override = db.scan_checkpoint(conn, user_id)
        historical = not checkpoint_override and any(s.backfill_before is not None for s in senders)
        if historical:
            senders = [s for s in senders if s.backfill_before is not None]
        since_epoch = saved_epoch if saved_epoch is not None else db.last_covered_epoch(conn, user_id)
        conn.commit()
        run_id = None if dry_run else db.start_scan_run(
            conn, user_id=user_id, scan_kind="backfill" if historical else "normal",
        )

        # Capture the boundary before fetching. Anything that arrives mid-scan
        # falls after this mark and is picked up next time rather than being
        # skipped by a watermark set from the newest message we happened to see.
        scan_boundary = int(datetime.now(timezone.utc).timestamp())
        query = build_whitelist_query(senders, since_epoch, scan_boundary, historical,
                                      settings.gmail_query, checkpoint_override)
        log.info("Scanning %d approved sender(s)%s", len(senders), " (past 3 days)" if historical else "")
        try:
            service = gmail.build_service(settings, credentials=user.credentials)
            client = make_client(settings)
            # Dedupe before capping so fixed historical windows drain across runs.
            listed = gmail.list_message_ids(service, query, None)
            message_ids = listed.ids
            already_seen = db.seen_message_ids(conn, message_ids, user_id)
            conn.commit()
            unseen = [m for m in message_ids if m not in already_seen]
            matching = []
            for position, message_id in enumerate(unseen):
                if run_id is not None and position % 10 == 0:
                    db.update_scan_progress(conn, run_id, current=0, subject="Checking approved senders")
                header, received_epoch = gmail.fetch_sender_metadata(service, message_id)
                if sender_allowed(header, received_epoch, senders, since_epoch, scan_boundary,
                                  historical, checkpoint_override):
                    matching.append(message_id)
        except Exception as exc:
            conn.rollback()
            if run_id is not None:
                db.finish_scan_run(conn, run_id, emails_seen=0, emails_skipped=0,
                                   tasks_created=0, tasks_updated=0,
                                   covered_through_epoch=None, error=f"{type(exc).__name__}: {exc}"[:2000])
            raise
        todo = matching[:max_emails]
        window = gmail.MessageWindow(ids=todo, total=len(matching))
        summary.emails_skipped = len(already_seen) + len(unseen) - len(matching)
        summary.emails_deferred = len(matching) - len(todo)

        if window.truncated:
            log.info(
                "Window holds %d message(s); processing the oldest %d and "
                "leaving %d for the next scan.",
                window.total,
                len(todo),
                summary.emails_deferred,
            )

        if on_start:
            # Pacing makes a large scan take minutes. Say so up front, so a
            # working scan is not mistaken for a hung one.
            on_start(
                len(todo),
                summary.emails_skipped,
                settings.gemini_requests_per_minute,
                limiter.estimate_seconds(len(todo)),
            )

        if run_id is not None:
            db.set_scan_workload(conn, run_id, len(todo), window.total)
        consecutive_quota_errors = 0

        for position, message_id in enumerate(todo, start=1):
            saved_totals = (summary.emails_seen, summary.emails_actionable,
                            summary.tasks_created, summary.tasks_updated)
            try:
                email = gmail.fetch_message(service, message_id, settings.max_body_chars)
                if not sender_allowed(email.sender, email.received_at.timestamp(), senders,
                                      since_epoch, scan_boundary, historical, checkpoint_override):
                    raise ValueError("Sender or arrival time changed after whitelist check")
                if on_progress:
                    on_progress(position, len(todo), email.subject or "(no subject)")

                # Published before the Gemini call, so the board names the email
                # currently being worked on rather than the last one finished.
                if run_id is not None:
                    db.update_scan_progress(
                        conn, run_id, current=position, subject=email.subject
                    )

                result = extract_tasks(client, settings, email, index, limiter)
                consecutive_quota_errors = 0
                summary.emails_seen += 1
                if result.is_actionable and result.tasks:
                    summary.emails_actionable += 1

                if dry_run:
                    for task in result.tasks:
                        summary.preview.append((email.subject, task))
                    continue

                _persist(conn, email, result, summary, user_id)
                if run_id is not None:
                    db.update_scan_totals(
                        conn, run_id, emails_seen=summary.emails_seen,
                        tasks_created=summary.tasks_created, tasks_updated=summary.tasks_updated,
                    )
                conn.commit()

            except Exception as exc:  # noqa: BLE001 — one bad email must not end the scan
                conn.rollback()
                (summary.emails_seen, summary.emails_actionable,
                 summary.tasks_created, summary.tasks_updated) = saved_totals
                message = f"{message_id}: {type(exc).__name__}: {exc}"
                summary.errors.append(message)
                log.warning("Skipping message %s", message)

                if is_quota_error(exc) and not is_daily_quota_error(exc):
                    consecutive_quota_errors += 1
                else:
                    consecutive_quota_errors = 0

                summary.abort_reason = abort_reason(
                    exc, consecutive_quota_errors, settings
                )

                if summary.abort_reason:
                    summary.aborted = True
                    summary.emails_remaining = len(todo) - position
                    log.warning("Aborting scan: %s", summary.abort_reason)
                    break

        summary.seconds_paced = limiter.total_waited

        if not dry_run and run_id is not None:
            # Backfills never write the normal checkpoint. Capped normal runs
            # dedupe and drain their window before claiming complete coverage.
            covered = _covered_through(conn, summary, window, scan_boundary, user_id, historical=historical)
            db.finish_scan_run(
                conn,
                run_id,
                emails_seen=summary.emails_seen,
                emails_skipped=summary.emails_skipped,
                tasks_created=summary.tasks_created,
                tasks_updated=summary.tasks_updated,
                covered_through_epoch=covered,
                emails_deferred=summary.emails_deferred,
                error="; ".join(summary.errors[:5]) if summary.errors else None,
                checkpoint_version=checkpoint_version,
            )
            if historical and summary.ok and not window.truncated:
                db.complete_sender_backfills(conn, user_id, senders)

    return summary


def _covered_through(
    conn,
    summary: ScanSummary,
    window: gmail.MessageWindow,
    scan_boundary: int,
    user_id: uuid.UUID | None = None,
    *, historical: bool = False,
) -> int | None:
    """Claim coverage only after a complete, successful normal window.

    Capped windows drain by excluding seen IDs before the next batch's cap.
    Leaving the checkpoint alone also avoids dropping messages sharing a
    timestamp. A one-second overlap on complete windows handles Gmail's epoch
    precision; historical windows never affect the normal checkpoint.
    """
    if historical or not summary.ok or window.truncated:
        return None
    return scan_boundary - 1


def _persist(conn, email, result, summary: ScanSummary, user_id=None) -> None:
    """Write one email and its tasks. Caller commits."""
    email_id = db.upsert_email(conn, email, result.is_actionable, user_id)

    for task in result.tasks:
        task_id, created = db.upsert_task(
            conn, email_id, task, fingerprint(task.title, email.thread_id), user_id
        )
        if created:
            summary.tasks_created += 1
        else:
            summary.tasks_updated += 1

        if task.files:
            db.replace_task_files(
                conn,
                task_id,
                [
                    {"path": f.path, "reason": f.reason, "confidence": f.confidence}
                    for f in task.files
                ],
            )


def backfill_files(settings: Settings, index: RepoIndex) -> tuple[int, int]:
    """Attach file suggestions to open tasks that have none.

    Used after the website code lands locally, so tasks captured before the
    repo existed still get pointed at the right files. Matching is lexical —
    task words against path and hint tokens — rather than a second model call,
    which keeps a backfill over a long backlog free.
    """
    if index.is_empty:
        return (0, 0)

    hints = {path: hint for path, hint in index.entries}
    considered = 0
    updated = 0

    with db.connect(settings) as conn:
        for task in db.tasks_needing_files(conn):
            considered += 1
            matches = _lexical_matches(task, hints)
            if not matches:
                continue
            db.replace_task_files(conn, task["id"], matches)
            updated += 1
        conn.commit()

    return considered, updated


_STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "into", "your", "our",
    "you", "are", "was", "not", "but", "all", "can", "has", "have", "should",
    "would", "please", "need", "needs", "make", "add", "fix", "update", "change",
    "page", "site", "website", "link", "text", "new", "old",
}


def _tokens(text: str) -> set[str]:
    return {
        word
        for word in "".join(c if c.isalnum() else " " for c in text.lower()).split()
        if len(word) > 2 and word not in _STOPWORDS
    }


def _lexical_matches(task: dict, hints: dict[str, str]) -> list[dict]:
    """Score indexed files against a task's wording. Best three, if any."""
    task_tokens = _tokens(f"{task['title']} {task['description']}")
    if not task_tokens:
        return []

    scored: list[tuple[int, str]] = []
    for path, hint in hints.items():
        overlap = task_tokens & _tokens(f"{path} {hint}")
        if overlap:
            scored.append((len(overlap), path))

    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    top = scored[:3]
    if not top:
        return []

    best = top[0][0]
    return [
        {
            "path": path,
            "reason": "Filename or contents overlap the task wording "
            "(lexical backfill, not model-reviewed)",
            # Scale against the strongest match so the numbers stay comparable,
            # capped low: this is a keyword guess, not a considered judgment.
            "confidence": round(min(0.6, 0.2 + 0.2 * (score / best)), 2),
        }
        for score, path in top
    ]


def describe_task(task: ExtractedTask) -> str:
    """One-line rendering used by --dry-run output."""
    bucket = priority_bucket(task.urgency, task.impact)
    return (
        f"[{bucket}] {task.title}  "
        f"({task.urgency}/{task.impact}, {task.category}, "
        f"conf {task.confidence:.2f})"
    )
