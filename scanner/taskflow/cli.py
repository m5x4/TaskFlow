"""Command line interface.

    python -m taskflow doctor      check configuration and connectivity
    python -m taskflow auth        one-time Gmail consent
    python -m taskflow init-db     apply migrations
    python -m taskflow scan        fetch new mail and extract tasks
    python -m taskflow worker      scan every connected account on a loop
    python -m taskflow list        show open tasks
    python -m taskflow show <id>   full detail for one task
    python -m taskflow done <id>   mark a task done
    python -m taskflow map         backfill file suggestions

    python -m taskflow backfill-user --email <address>
                                   claim pre-sign-in rows for a user
"""

from __future__ import annotations

import logging
import sys

import click

from . import db, gmail
from .config import ConfigError, load_settings
from .models import BUCKET_ORDER
from .pipeline import ScanUser, backfill_files, describe_task, run_scan
from .repo_index import build_index
from .token_crypto import TokenCryptoError, decrypt_token
from .worker import run_worker

BUCKET_LABELS = {
    "do_now": "DO NOW",
    "quick_win": "QUICK WIN",
    "schedule": "SCHEDULE",
    "backlog": "BACKLOG",
}

BUCKET_COLORS = {
    "do_now": "red",
    "quick_win": "yellow",
    "schedule": "cyan",
    "backlog": "white",
}


def _configure_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(levelname)s %(message)s",
        stream=sys.stderr,
    )
    # These libraries are chatty at INFO and drown out our own output.
    logging.getLogger("googleapiclient").setLevel(logging.ERROR)
    logging.getLogger("google_auth_oauthlib").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # The genai SDK announces automatic function calling on every request. We
    # pass no tools, so the notice is pure noise.
    logging.getLogger("google_genai").setLevel(logging.WARNING)


def _flagged_accounts(conn) -> list[str]:
    """Addresses whose stored grant Google has stopped honouring."""
    with conn.cursor() as cur:
        cur.execute(
            "select email from gmail_accounts where needs_reconsent order by email"
        )
        return [r["email"] for r in cur.fetchall()]


def _fail(message: str) -> None:
    click.secho(f"error: {message}", fg="red", err=True)
    sys.exit(1)


def _suggest_model(listed: list[str], current: str) -> str | None:
    """Pick a plausible replacement when the configured model fails.

    Ordering is deliberate. `models.list` returns retired 2.x names that 404 on
    use, so suggesting the first "flash" match sends you to a dead model. The
    "lite" variants are also skipped: they were observed returning persistent
    504s while their full-size siblings answered in seconds.
    """
    def rank(name: str) -> tuple:
        return (
            "lite" in name,          # full-size first
            name.startswith("gemini-2"),  # 2.x is retired for new keys
            "preview" in name,
            "latest" not in name,    # rolling aliases outlive pinned versions
            name,
        )

    usable = [
        m
        for m in listed
        if "flash" in m
        and m != current
        and not any(x in m for x in ("image", "tts", "live", "thinking"))
    ]
    return min(usable, key=rank) if usable else None


def _human_duration(seconds: float) -> str:
    if seconds < 60:
        return f"{int(seconds)}s"
    minutes, remainder = divmod(int(seconds), 60)
    return f"{minutes}m {remainder}s" if remainder else f"{minutes}m"


def _value_state(value: str) -> str:
    """Distinguish a real value from a placeholder copied out of .env.example.

    Reporting "set" for a literal `sk-ant-...` is worse than reporting nothing:
    it sends you looking for the problem somewhere else.
    """
    if not value:
        return "MISSING"
    if value.endswith("...") or "YOUR-" in value.upper() or "xxxx" in value:
        return "PLACEHOLDER — still the example value"
    return "set"


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.option("-v", "--verbose", is_flag=True, help="Debug logging.")
@click.pass_context
def cli(ctx: click.Context, verbose: bool) -> None:
    """Turn website task requests arriving by email into tracked work."""
    _configure_logging(verbose)
    ctx.ensure_object(dict)
    ctx.obj["verbose"] = verbose


# ---------------------------------------------------------------------------


@cli.command()
def doctor() -> None:
    """Check configuration, database, Gmail, and repo index."""
    ok = True

    try:
        settings = load_settings(require_db=False, require_api_key=False)
    except ConfigError as exc:
        _fail(str(exc))
        return

    click.echo("Configuration")
    for label, value in [
        ("DATABASE_URL", _value_state(settings.database_url)),
        ("GEMINI_API_KEY", _value_state(settings.gemini_api_key)),
        ("model", settings.gemini_model),
        ("credentials.json", "found" if settings.gmail_credentials_path.exists() else "MISSING"),
        ("token.json", "found" if settings.gmail_token_path.exists() else "not yet — run `auth`"),
        ("OAuth redirect URI", gmail.redirect_uri(settings)),
        ("TARGET_REPO_PATH", str(settings.target_repo_path or "unset (file suggestions off)")),
    ]:
        missing = value == "MISSING"
        ok = ok and not missing
        click.secho(f"  {label:<20} {value}", fg="red" if missing else None)

    if settings.database_url:
        click.echo("\nDatabase")
        try:
            version = db.check_connection(settings)
            click.secho(f"  connected — {version.split(',')[0]}", fg="green")

            # Migration 005 leaves user_id nullable rather than failing when
            # rows predate sign-in, so the gap has to be reported somewhere or
            # it is invisible until someone wonders why the constraint is not
            # there.
            with db.connect(settings) as conn:
                unowned = db.unowned_row_counts(conn)
                total = sum(unowned.values())
                if total:
                    detail = ", ".join(f"{n} {t}" for t, n in unowned.items() if n)
                    click.secho(
                        f"  {total} row(s) have no owner ({detail})", fg="yellow"
                    )
                    click.echo(
                        "    These predate sign-in. Claim them with:\n"
                        "      python -m taskflow backfill-user --email <your address>"
                    )
                else:
                    click.secho("  every row has an owner", fg="green")
        except Exception as exc:  # noqa: BLE001
            ok = False
            click.secho(f"  cannot connect: {exc}", fg="red")

    if _value_state(settings.gemini_api_key) == "set":
        click.echo("\nGemini")
        from google.genai import types

        from .extract import make_client

        # A diagnostic must fail fast. No retries and a short timeout, so a
        # rate-limited or stalled key is reported in seconds rather than
        # leaving doctor looking hung.
        client = make_client(settings, retries=1, timeout_seconds=20)

        # The API returns fully-qualified names ("models/gemini-3.5-flash");
        # GEMINI_MODEL is written bare, so compare on the bare form.
        try:
            listed = [
                (m.name or "").removeprefix("models/")
                for m in client.models.list()
                if m.supported_actions is None
                or "generateContent" in m.supported_actions
            ]
            click.secho(f"  key valid — {len(listed)} model(s) listed", fg="green")
        except Exception as exc:  # noqa: BLE001
            listed = []
            ok = False
            click.secho(f"  key rejected: {exc}", fg="red")

        # Listing is not proof: retired models still appear in models.list but
        # 404 on use ("no longer available to new users"). Only a real call
        # settles it, so spend a couple of tokens rather than fail mid-scan.
        if listed:
            try:
                client.models.generate_content(
                    model=settings.gemini_model,
                    contents="ok",
                    config=types.GenerateContentConfig(max_output_tokens=1000),
                )
                click.secho(f"  {settings.gemini_model} responds", fg="green")
            except Exception as exc:  # noqa: BLE001
                ok = False
                from .extract import is_quota_error

                if is_quota_error(exc):
                    # Not a broken key or a bad model name — the quota is spent.
                    # Scans handle this with pacing and backoff; doctor just
                    # reports it, since waiting here proves nothing.
                    click.secho(
                        f"  rate limited — the key and model are fine, the quota "
                        f"is currently exhausted",
                        fg="yellow",
                    )
                    click.secho(
                        f"  scans pace themselves at "
                        f"{settings.gemini_requests_per_minute}/min; lower "
                        f"GEMINI_REQUESTS_PER_MINUTE if this keeps happening",
                        fg="yellow",
                    )
                else:
                    click.secho(f"  {settings.gemini_model} unusable: {exc}", fg="red")
                    alt = _suggest_model(listed, settings.gemini_model)
                    if alt:
                        click.secho(f"  try GEMINI_MODEL={alt}", fg="yellow")

    # Connected accounts first: once sign-in is live these are the grants that
    # actually matter, and token.json is a leftover from single-user days whose
    # expiry says nothing about whether the worker can read anyone's mail.
    if settings.database_url:
        try:
            with db.connect(settings) as conn:
                accounts = db.list_scan_candidates(conn)
                flagged = _flagged_accounts(conn)
        except Exception:  # noqa: BLE001 — the database section already reported
            accounts, flagged = [], []

        if accounts or flagged:
            click.echo("\nConnected accounts")
            for row in accounts:
                try:
                    token = decrypt_token(
                        row["refresh_token_enc"], settings.gmail_token_enc_key
                    )
                    creds = gmail.credentials_from_refresh_token(settings, token)
                    address = gmail.account_email(
                        gmail.build_service(settings, credentials=creds)
                    )
                    click.secho(f"  {address} — read-only access works", fg="green")
                except ConfigError as exc:
                    ok = False
                    click.secho(f"  {row['email']}: {exc}", fg="red")
                except Exception as exc:  # noqa: BLE001
                    ok = False
                    click.secho(f"  {row['email']}: {exc}", fg="red")
            for address in flagged:
                ok = False
                click.secho(
                    f"  {address} — needs to reconnect Gmail on the board", fg="red"
                )

    if settings.gmail_token_path.exists():
        click.echo("\nLocal token.json (single-user scans only)")
        try:
            service = gmail.build_service(settings)
            click.secho(f"  authorized as {gmail.account_email(service)} (read-only)", fg="green")
        except Exception as exc:  # noqa: BLE001
            # Not a failure of the deployment: the worker never reads this file.
            # Only `scan` without --user does, so a stale token here is worth
            # reporting but must not make an otherwise healthy install look ill.
            click.secho(f"  expired or revoked — run `auth --force` if you", fg="yellow")
            click.secho(f"  still use single-user scans ({exc})", fg="yellow")

    if settings.target_repo_path:
        index = build_index(settings.target_repo_path, settings.max_index_files)
        click.echo("\nRepo index")
        if index.is_empty:
            click.secho(f"  nothing indexed at {settings.target_repo_path}", fg="yellow")
        else:
            click.secho(f"  {len(index.entries)} files indexed", fg="green")

    click.echo()
    if ok:
        click.secho("All checks passed.", fg="green")
    else:
        click.secho("Some checks failed — see above.", fg="yellow")
        sys.exit(1)


@cli.command()
@click.option("--force", is_flag=True, help="Re-run consent even if a token exists.")
def auth(force: bool) -> None:
    """Authorize Gmail access (read-only). Opens a browser once."""
    try:
        settings = load_settings(require_db=False, require_api_key=False)
        click.echo("Opening a browser for Google consent (read-only Gmail access)...")
        service = gmail.build_service(settings, force_auth=force)
        address = gmail.account_email(service)
    except ConfigError as exc:
        _fail(str(exc))
        return
    except Exception as exc:  # noqa: BLE001
        _fail(f"authorization failed: {exc}")
        return

    click.secho(f"Authorized as {address}.", fg="green")
    click.echo(f"Token saved to {settings.gmail_token_path}")


@cli.command("init-db")
def init_db_cmd() -> None:
    """Create the database schema (idempotent)."""
    try:
        settings = load_settings(require_api_key=False)
        applied = db.init_db(settings)
    except ConfigError as exc:
        _fail(str(exc))
        return
    except Exception as exc:  # noqa: BLE001
        _fail(f"migration failed: {exc}")
        return

    for name in applied:
        click.secho(f"applied {name}", fg="green")


@cli.command("backfill-user")
@click.option("--email", required=True, help="The signed-in Google address to claim rows for.")
@click.option("--dry-run", is_flag=True, help="Report what would change and stop.")
@click.option(
    "--purge-duplicates",
    is_flag=True,
    help="Delete leftover rows the account already has a copy of.",
)
def backfill_user_cmd(email: str, dry_run: bool, purge_duplicates: bool) -> None:
    """Assign pre-sign-in rows to a user.

    Everything scanned before sign-in existed has no owner, and belongs to
    whoever was running the scanner. Run this once, after that person has signed
    in to the board for the first time — the account has to exist before its
    rows can point at it, which is why this is a command and not a migration.
    """
    try:
        settings = load_settings(require_api_key=False)
        with db.connect(settings) as conn:
            try:
                user_id = db.user_id_for_email(conn, email)
            except Exception as exc:  # noqa: BLE001
                _fail(
                    f"could not read auth.users: {exc}\n\n"
                    "This command only works against Supabase, where sign-in "
                    "lives. A plain Postgres database has no auth schema."
                )
                return

            if user_id is None:
                _fail(
                    f"no signed-in user found for {email}.\n\n"
                    "Sign in to the board with that Google account first — the "
                    "account is created on first sign-in, and this command "
                    "needs its id to point the old rows at."
                )
                return

            before = db.unowned_row_counts(conn)
            total = sum(before.values())
            if total == 0:
                click.secho("Nothing to do — every row already has an owner.", fg="green")
                return

            click.echo(f"{email} is {user_id}")
            for table, n in before.items():
                click.echo(f"  {n:>6} unowned in {table}")

            if dry_run:
                conflicts = db.purge_unowned_duplicates(conn, user_id, dry_run=True)
                blocked = sum(conflicts.values())
                if blocked:
                    click.secho(
                        f"\n{blocked} of these already exist under this account and "
                        "would be left behind.\nRe-run with --purge-duplicates to "
                        "delete the older copies.",
                        fg="yellow",
                    )
                click.echo("\nDry run — nothing was changed.")
                return

            moved = db.backfill_user_id(conn, user_id)
            for table, n in moved.items():
                click.secho(f"  claimed {n} in {table}", fg="green")

            left = db.unowned_row_counts(conn)
            if sum(left.values()) == 0:
                click.secho("\nEvery row now has an owner.", fg="green")
                return

            # Left behind because claiming them would collide with a row the
            # account already has — the same message scanned twice, once before
            # sign-in and once after.
            click.secho(
                f"\n{sum(left.values())} rows were left unowned because this "
                "account already has a copy of them:",
                fg="yellow",
            )
            for table, n in left.items():
                if n:
                    click.echo(f"  {n:>6} in {table}")

            if not purge_duplicates:
                click.echo(
                    "\nThe copies under your account are the newer ones. Delete "
                    "the older duplicates with:\n"
                    f"    python -m taskflow backfill-user --email {email} "
                    "--purge-duplicates"
                )
                return

            purged = db.purge_unowned_duplicates(conn, user_id)
            for table, n in purged.items():
                if n:
                    click.secho(f"  deleted {n} duplicate rows from {table}", fg="green")
            click.secho("\nEvery row now has an owner.", fg="green")

    except ConfigError as exc:
        _fail(str(exc))
    except Exception as exc:  # noqa: BLE001
        _fail(f"backfill failed: {exc}")


def _resolve_scan_user(settings, email: str):
    """Build a ScanUser from a stored Gmail grant, or exit with the reason."""
    with db.connect(settings) as conn:
        try:
            user_id = db.user_id_for_email(conn, email)
        except Exception as exc:  # noqa: BLE001
            _fail(
                f"could not read auth.users: {exc}\n\n"
                "--user only works against Supabase, where sign-in lives."
            )
            return None

        if user_id is None:
            _fail(f"no signed-in user found for {email}.")
            return None

        account = db.get_gmail_account(conn, user_id)
        if account is None:
            _fail(
                f"{email} has signed in but has not granted Gmail access.\n"
                "Open the board and use Connect Gmail."
            )
            return None

    try:
        refresh_token = decrypt_token(
            account["refresh_token_enc"], settings.gmail_token_enc_key
        )
    except TokenCryptoError as exc:
        _fail(f"stored token for {email} could not be read: {exc}")
        return None

    return ScanUser(
        user_id=user_id,
        email=account["email"],
        credentials=gmail.credentials_from_refresh_token(settings, refresh_token),
        gmail_query=account["gmail_query"],
        initial_lookback_days=account["initial_lookback_days"],
        max_emails_per_scan=account["max_emails_per_scan"],
    )


@cli.command()
@click.option("--once", is_flag=True, help="Run one cycle and exit.")
def worker(once: bool) -> None:
    """Scan every connected account on a schedule.

    The long-running counterpart to `scan`: it serves the Scan now button and
    the periodic sweep for all users at once. This is what launchd should run
    instead of `scan` once sign-in is live.
    """
    try:
        settings = load_settings()
        run_worker(settings, once=once)
    except ConfigError as exc:
        _fail(str(exc))
    except KeyboardInterrupt:
        click.echo("\nStopped.", err=True)
    except Exception as exc:  # noqa: BLE001
        _fail(f"worker failed: {exc}")


@cli.command()
@click.option("--limit", type=int, help="Max emails this run (default from .env).")
@click.option("--dry-run", is_flag=True, help="Read and extract, but write nothing.")
@click.option(
    "--user",
    "user_email",
    help="Scan this signed-in account instead of the local token.json.",
)
def scan(limit: int | None, dry_run: bool, user_email: str | None) -> None:
    """Fetch new mail and extract tasks.

    Without --user this is the original single-user scan: it reads token.json
    and writes rows with no owner. With it, the account's stored Gmail grant is
    used and everything written belongs to them — the same path the worker
    takes, runnable by hand for one account.
    """

    def start(total: int, skipped: int, per_minute: int, eta_seconds: float) -> None:
        if not total:
            return
        note = f"{total} email(s) to process"
        if skipped:
            note += f", {skipped} already seen"
        click.echo(note, err=True)
        if eta_seconds >= 30:
            # Below half a minute the pacing is not worth mentioning; above it,
            # silence for minutes looks like a hang.
            click.echo(
                f"Paced at {per_minute} request(s)/min to stay inside the quota "
                f"— roughly {_human_duration(eta_seconds)}.",
                err=True,
            )

    def progress(position: int, total: int, subject: str) -> None:
        click.echo(f"  [{position}/{total}] {subject[:70]}", err=True)

    try:
        settings = load_settings()
        scan_user = _resolve_scan_user(settings, user_email) if user_email else None
        summary = run_scan(
            settings,
            user=scan_user,
            limit=limit,
            dry_run=dry_run,
            on_progress=progress,
            on_start=start,
        )
    except ConfigError as exc:
        _fail(str(exc))
        return
    except Exception as exc:  # noqa: BLE001
        _fail(f"scan failed: {exc}")
        return

    click.echo()
    if dry_run:
        click.secho("DRY RUN — nothing was written", fg="yellow", bold=True)
        if summary.preview:
            current = None
            for subject, task in summary.preview:
                if subject != current:
                    click.secho(f"\n{subject or '(no subject)'}", bold=True)
                    current = subject
                click.echo(f"  {describe_task(task)}")
                for f in task.files:
                    click.echo(f"      → {f.path}  ({f.reason})")
        else:
            click.echo("No tasks found in the emails scanned.")
        click.echo()

    click.echo(
        f"{summary.emails_seen} email(s) processed, "
        f"{summary.emails_skipped} already seen, "
        f"{summary.emails_actionable} actionable."
    )
    if not dry_run:
        click.echo(
            f"{summary.tasks_created} task(s) created, "
            f"{summary.tasks_updated} updated."
        )
    if summary.seconds_paced >= 30:
        click.echo(f"Spent {_human_duration(summary.seconds_paced)} pacing requests.")

    if summary.emails_deferred and not summary.aborted:
        # A capped run looks identical to a complete one from the counts alone.
        # Say what is still waiting, so the backlog is visible rather than
        # discovered later.
        click.echo(
            f"{summary.emails_deferred} more email(s) in this window than the "
            f"cap allows — scan again to continue from where this run stopped."
        )

    if summary.aborted:
        click.secho("\nScan stopped early", fg="yellow", bold=True)
        click.echo(f"  {summary.abort_reason}")
        if summary.emails_remaining:
            click.echo(f"  {summary.emails_remaining} email(s) not yet processed.")

    if summary.errors:
        click.secho(f"\n{len(summary.errors)} email(s) failed:", fg="yellow")
        for message in summary.errors[:10]:
            click.echo(f"  {message[:300]}")
        click.secho(
            "The scan watermark was not advanced — these will be retried next run.",
            fg="yellow",
        )


@cli.command("list")
@click.option("--all", "show_all", is_flag=True, help="Include done and dismissed.")
@click.option("--category", help="Filter by category.")
def list_cmd(show_all: bool, category: str | None) -> None:
    """Show tasks, grouped by priority bucket."""
    statuses = (
        ("open", "in_progress", "done", "wont_do") if show_all else ("open", "in_progress")
    )
    try:
        settings = load_settings(require_api_key=False)
        with db.connect(settings) as conn:
            rows = db.list_tasks(conn, statuses=statuses, category=category)
    except ConfigError as exc:
        _fail(str(exc))
        return

    if not rows:
        click.echo("No tasks. Run `scan` to check your mail.")
        return

    current = None
    for row in sorted(rows, key=lambda r: BUCKET_ORDER.get(r["priority_bucket"], 9)):
        bucket = row["priority_bucket"]
        if bucket != current:
            click.secho(
                f"\n{BUCKET_LABELS.get(bucket, bucket)}",
                fg=BUCKET_COLORS.get(bucket),
                bold=True,
            )
            current = bucket
        files = f"  [{row['file_count']} file(s)]" if row["file_count"] else ""
        status = "" if row["status"] == "open" else f"  <{row['status']}>"
        click.echo(f"  {str(row['id'])[:8]}  {row['title'][:64]}{files}{status}")
        click.echo(
            f"            {row['category']} · {row['urgency']} urgency · "
            f"{row['impact']} impact · from {row['sender'][:40]}"
        )
    click.echo()


@cli.command()
@click.argument("task_id")
def show(task_id: str) -> None:
    """Full detail for one task. Accepts an id prefix."""
    try:
        settings = load_settings(require_api_key=False)
        with db.connect(settings) as conn:
            task = _resolve_task(conn, task_id)
    except ConfigError as exc:
        _fail(str(exc))
        return

    if task is None:
        _fail(f"no task matching {task_id!r}")
        return

    click.secho(task["title"], bold=True)
    click.echo(f"  id         {task['id']}")
    click.echo(f"  bucket     {task['priority_bucket']}")
    click.echo(f"  urgency    {task['urgency']}")
    click.echo(f"  impact     {task['impact']}")
    click.echo(f"  category   {task['category']}")
    click.echo(f"  status     {task['status']}")
    click.echo(f"  confidence {task['confidence']:.2f}")
    if task["due_date"]:
        click.echo(f"  due        {task['due_date']}")
    if task["manually_edited"]:
        click.secho("  edited by hand — scans will not overwrite this", fg="cyan")

    click.echo(f"\n{task['description']}")

    if task["notes"]:
        click.secho("\nNotes", bold=True)
        click.echo(f"  {task['notes']}")

    click.secho("\nSource email", bold=True)
    click.echo(f"  from     {task['sender']}")
    click.echo(f"  subject  {task['subject']}")
    click.echo(f"  received {task['received_at']:%Y-%m-%d %H:%M}")
    click.echo(f"  snippet  {task['snippet'][:200]}")
    click.echo(
        f"  open     https://mail.google.com/mail/u/0/#inbox/{task['gmail_message_id']}"
    )

    click.secho("\nSuggested files", bold=True)
    if task["files"]:
        for f in task["files"]:
            click.echo(f"  {f['path']}  (confidence {f['confidence']:.2f})")
            click.echo(f"      {f['reason']}")
    else:
        click.echo("  none — set TARGET_REPO_PATH and run `map` to backfill")
    click.echo()


def _resolve_task(conn, task_id: str):
    """Look up by full id, falling back to a unique prefix match."""
    task = db.get_task(conn, task_id)
    if task:
        return task
    rows = db.list_tasks(conn, statuses=("open", "in_progress", "done", "wont_do"))
    matches = [r for r in rows if str(r["id"]).startswith(task_id)]
    if len(matches) == 1:
        return db.get_task(conn, str(matches[0]["id"]))
    if len(matches) > 1:
        click.secho(f"{task_id!r} matches {len(matches)} tasks — use more characters", fg="yellow")
    return None


@cli.command()
@click.argument("task_id")
@click.option(
    "--status",
    type=click.Choice(["open", "in_progress", "done", "wont_do"]),
    default="done",
    help="Status to set (default: done).",
)
def done(task_id: str, status: str) -> None:
    """Mark a task done, or set another status."""
    try:
        settings = load_settings(require_api_key=False)
        with db.connect(settings) as conn:
            task = _resolve_task(conn, task_id)
            if task is None:
                _fail(f"no task matching {task_id!r}")
                return
            db.set_status(conn, str(task["id"]), status)
    except ConfigError as exc:
        _fail(str(exc))
        return

    click.secho(f"{task['title']} → {status}", fg="green")


@cli.command("map")
@click.option("--repo", type=click.Path(exists=True, file_okay=False), help="Override TARGET_REPO_PATH.")
def map_cmd(repo: str | None) -> None:
    """Backfill file suggestions for open tasks that have none."""
    from pathlib import Path

    try:
        settings = load_settings(require_api_key=False)
        root = Path(repo).resolve() if repo else settings.target_repo_path
        if root is None:
            _fail("no repo path — pass --repo or set TARGET_REPO_PATH in .env")
            return

        index = build_index(root, settings.max_index_files)
        if index.is_empty:
            _fail(f"nothing indexable found in {root}")
            return

        click.echo(f"Indexed {len(index.entries)} files from {root}")
        considered, updated = backfill_files(settings, index)
    except ConfigError as exc:
        _fail(str(exc))
        return

    click.secho(
        f"{updated} of {considered} task(s) matched a file.", fg="green"
    )
    if considered and not updated:
        click.echo("No lexical overlap found — the repo may not match these tasks yet.")


if __name__ == "__main__":
    cli()
