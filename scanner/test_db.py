"""Integration tests for db.py against a real Postgres.

WRITES TEST ROWS. Never point this at the database you actually use — run it
against a scratch database instead:

    docker run -d --name tf-pg -e POSTGRES_PASSWORD=postgres \\
        -e POSTGRES_DB=taskflow_test -p 55432:5432 postgres:17

    TASKFLOW_TEST_DB=1 \\
    DATABASE_URL=postgresql://postgres:postgres@127.0.0.1:55432/taskflow_test \\
    .venv/bin/python test_db.py

The suite assumes an empty schema and is not idempotent — several assertions
check first-insert behavior and the initial absence of a scan watermark. Drop
and recreate the database between runs.
"""

import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from taskflow import db
from taskflow.config import Settings
from taskflow.models import EmailMessage, ExtractedTask, FileSuggestion, fingerprint

if not os.environ.get("TASKFLOW_TEST_DB"):
    sys.exit(
        "Refusing to run: set TASKFLOW_TEST_DB=1 to confirm DATABASE_URL points at a\n"
        "scratch database. This suite writes test rows and expects an empty schema."
    )

if "DATABASE_URL" not in os.environ:
    sys.exit("DATABASE_URL is not set.")

S = Settings(
    database_url=os.environ["DATABASE_URL"], gemini_api_key="x", gemini_model="m",
    gemini_requests_per_minute=15, gemini_max_retries=5,
    gmail_credentials_path=Path("c"), gmail_token_path=Path("t"),
    gmail_oauth_port=8080, gmail_query="",
    max_emails_per_scan=50, max_body_chars=1000, initial_lookback_days=7,
    target_repo_path=None, max_index_files=400,
)

passed = failed = 0
def check(label, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1; print(f"  PASS  {label}")
    else:
        failed += 1; print(f"  FAIL  {label}" + (f" — {detail}" if detail else ""))

# The suite walks the same upgrade path a real installation does, because the
# interesting behaviour is in the transition. Migrations 001-004 first: that is
# the world where user_id is nullable and rows written before sign-in have no
# owner. Migration 005 is applied near the end, once the backfill has given
# every row an owner, and the checks after it confirm the door closed behind us.
#
# Applying a subset means not going through db.init_db here, which is otherwise
# how this suite gets its schema. The final db.init_db call below restores that
# property and doubles as the idempotency check.
def apply_through(last_name: str) -> None:
    with db.connect(S) as conn:
        for path in sorted(db.MIGRATIONS_DIR.glob("*.sql")):
            if path.name > last_name:
                break
            conn.execute(path.read_text())
        conn.commit()


print("\nMigrations before ownership is mandatory")
apply_through("004_gmail_accounts.sql")
check("001-004 apply to an empty database", True)
with db.connect(S) as conn:
    conn.execute((db.MIGRATIONS_DIR / "006_sender_whitelist.sql").read_text())
    conn.execute((db.MIGRATIONS_DIR / "007_scan_checkpoint.sql").read_text())
    conn.execute((db.MIGRATIONS_DIR / "008_task_deletion.sql").read_text())
    conn.commit()

def mail(mid, thread, subject):
    return EmailMessage(
        gmail_message_id=mid, thread_id=thread, sender="Priya <p@example.org>",
        subject=subject, received_at=datetime.now(timezone.utc),
        snippet="snippet", body="body text",
    )

def task(title, urgency, impact, category="bug", files=None):
    return ExtractedTask(
        title=title, description="do the thing", urgency=urgency, impact=impact,
        category=category, confidence=0.9, files=files or [],
    )

with db.connect(S) as conn:
    print("\nInsert and dedupe")
    eid = db.upsert_email(conn, mail("m1", "t1", "Contact form broken"), True)
    tid, created = db.upsert_task(conn, eid, task("Fix contact form", "high", "high"),
                                  fingerprint("Fix contact form", "t1"))
    check("first insert reports created", created)

    tid2, created2 = db.upsert_task(conn, eid, task("fix  CONTACT form!", "low", "low"),
                                    fingerprint("fix  CONTACT form!", "t1"))
    check("restated title dedupes to same row", tid == tid2, f"{tid} vs {tid2}")
    check("second insert reports not-created", not created2)

    tid3, created3 = db.upsert_task(conn, eid, task("Fix contact form", "high", "high"),
                                    fingerprint("Fix contact form", "OTHER-THREAD"))
    check("same title in another thread is a new task", created3 and tid3 != tid)
    conn.commit()

    print("\nGenerated priority_bucket")
    cases = [("critical", "high", "do_now"), ("high", "low", "quick_win"),
             ("low", "high", "schedule"), ("low", "low", "backlog")]
    for i, (u, imp, expected) in enumerate(cases):
        t, _ = db.upsert_task(conn, eid, task(f"bucket case {i}", u, imp),
                              fingerprint(f"bucket case {i}", "t1"))
        row = db.get_task(conn, str(t))
        check(f"{u}/{imp} -> {expected}", row["priority_bucket"] == expected,
              f"got {row['priority_bucket']}")
    conn.commit()

    print("\nManual override survives a re-scan")
    t, _ = db.upsert_task(conn, eid, task("Override me", "low", "low"),
                          fingerprint("Override me", "t1"))
    fp = fingerprint("Override me", "t1")
    with conn.cursor() as cur:
        cur.execute("update tasks set urgency='critical', impact='high', "
                    "manually_edited=true where id=%s", (t,))
    conn.commit()
    db.upsert_task(conn, eid, task("Override me", "low", "low"), fp)
    conn.commit()
    row = db.get_task(conn, str(t))
    check("edited urgency not overwritten", row["urgency"] == "critical", row["urgency"])
    check("edited impact not overwritten", row["impact"] == "high", row["impact"])
    check("bucket follows the human values", row["priority_bucket"] == "do_now")

    print("\nUnedited task IS refreshed by a re-scan")
    t2, _ = db.upsert_task(conn, eid, task("Refresh me", "low", "low"),
                           fingerprint("Refresh me", "t1"))
    conn.commit()
    db.upsert_task(conn, eid, task("Refresh me", "critical", "high"),
                   fingerprint("Refresh me", "t1"))
    conn.commit()
    check("unedited urgency updates", db.get_task(conn, str(t2))["urgency"] == "critical")

    print("\nFile suggestions")
    db.replace_task_files(conn, tid, [
        {"path": "js/form.js", "reason": "handles submit", "confidence": 0.9},
        {"path": "contact.html", "reason": "the form markup", "confidence": 0.7},
    ])
    conn.commit()
    row = db.get_task(conn, str(tid))
    check("both files stored", len(row["files"]) == 2, str(len(row["files"])))
    check("sorted by confidence", row["files"][0]["path"] == "js/form.js")

    db.replace_task_files(conn, tid, [{"path": "css/main.css", "reason": "r", "confidence": 0.5}])
    conn.commit()
    row = db.get_task(conn, str(tid))
    check("replace swaps the whole set", [f["path"] for f in row["files"]] == ["css/main.css"])

    print("\nOut-of-range confidence is clamped before the CHECK constraint")
    t3, _ = db.upsert_task(conn, eid,
        ExtractedTask(title="Clamp me", description="d", urgency="low", impact="low",
                      category="bug", confidence=4.2), fingerprint("Clamp me", "t1"))
    conn.commit()
    check("confidence clamped to 1.0", db.get_task(conn, str(t3))["confidence"] == 1.0)

    print("\nEmail idempotency")
    again = db.upsert_email(conn, mail("m1", "t1", "Contact form broken"), True)
    conn.commit()
    check("same gmail id returns same row", again == eid)

    print("\nSeen-message filtering")
    seen = db.seen_message_ids(conn, ["m1", "m-unknown"])
    check("known id reported seen", "m1" in seen)
    check("unknown id not reported", "m-unknown" not in seen)
    check("empty input is safe", db.seen_message_ids(conn, []) == set())

    print("\nScan watermark")
    check("no watermark before any run", db.last_covered_epoch(conn) is None)
    rid = db.start_scan_run(conn)
    db.finish_scan_run(conn, rid, emails_seen=1, emails_skipped=0, tasks_created=1,
                       tasks_updated=0, covered_through_epoch=1700000000)
    check("successful run sets watermark", db.last_covered_epoch(conn) == 1700000000)
    rid2 = db.start_scan_run(conn)
    db.finish_scan_run(conn, rid2, emails_seen=1, emails_skipped=0, tasks_created=0,
                       tasks_updated=0, covered_through_epoch=None, error="boom")
    check("failed run does not advance watermark", db.last_covered_epoch(conn) == 1700000000)

    print("\nListing and status")
    rows = db.list_tasks(conn)
    check("list returns open tasks", len(rows) > 0)
    order = [r["priority_bucket"] for r in rows]
    rank = {"do_now": 0, "quick_win": 1, "schedule": 2, "backlog": 3}
    check("sorted by bucket", order == sorted(order, key=lambda b: rank[b]), str(order))
    check("file_count present", "file_count" in rows[0])

    db.set_status(conn, str(tid), "done")
    row = db.get_task(conn, str(tid))
    check("status set", row["status"] == "done")
    check("status change flags manual edit", row["manually_edited"])
    check("done task drops off default list",
          str(tid) not in [str(r["id"]) for r in db.list_tasks(conn)])

    print("\nBackfill worklist")
    need = db.tasks_needing_files(conn)
    check("only tasks lacking files are listed",
          all("id" in t for t in need) and len(need) > 0)

    # -----------------------------------------------------------------------
    # Multi-user isolation.
    #
    # Everything above runs with user_id NULL — the single-user era, which must
    # keep behaving exactly as it did. What follows adds two owners and checks
    # that the things which used to be global are now per-user.
    #
    # These uuids are invented rather than read from auth.users: that schema
    # does not exist on a plain Postgres container, so migration 002's foreign
    # keys were skipped here and any uuid is accepted. On Supabase the FK is
    # real and only a genuine auth user id would pass.
    # -----------------------------------------------------------------------
    ALICE = uuid.UUID("11111111-1111-4111-8111-111111111111")
    BOB   = uuid.UUID("22222222-2222-4222-8222-222222222222")

    print("\nTwo users receiving the same message")
    # The case that made migration 002 rescope the unique constraints: one
    # newsletter, one Gmail message id, two mailboxes.
    a_eid = db.upsert_email(conn, mail("shared-1", "th-1", "Newsletter"), True, ALICE)
    b_eid = db.upsert_email(conn, mail("shared-1", "th-1", "Newsletter"), True, BOB)
    conn.commit()
    check("the same gmail id stores once per user", a_eid != b_eid)
    check("alice's row is still hers",
          db.upsert_email(conn, mail("shared-1", "th-1", "Newsletter"), True, ALICE) == a_eid)
    conn.commit()

    null_eid = db.upsert_email(conn, mail("shared-1", "th-1", "Newsletter"), True)
    conn.commit()
    check("an unowned row is distinct from both", null_eid not in (a_eid, b_eid))

    print("\nPer-user task dedupe")
    shared_fp = fingerprint("Fix the newsletter link", "th-1")
    a_tid, a_new = db.upsert_task(conn, a_eid, task("Fix the newsletter link", "high", "high"),
                                  shared_fp, ALICE)
    b_tid, b_new = db.upsert_task(conn, b_eid, task("Fix the newsletter link", "high", "high"),
                                  shared_fp, BOB)
    conn.commit()
    check("an identical fingerprint creates a task per user", a_tid != b_tid)
    check("both were created, neither deduped away", a_new and b_new)

    # The manual-edit guard has to hold per user too: Bob re-scanning must not
    # reach across and refresh a decision Alice made.
    with conn.cursor() as cur:
        cur.execute("update tasks set urgency='critical', manually_edited=true where id=%s",
                    (a_tid,))
    conn.commit()
    db.upsert_task(conn, b_eid, task("Fix the newsletter link", "low", "low"), shared_fp, BOB)
    conn.commit()
    check("alice's edit survives bob's scan",
          db.get_task(conn, str(a_tid), ALICE)["urgency"] == "critical")
    check("bob's own task did update",
          db.get_task(conn, str(b_tid), BOB)["urgency"] == "low")

    print("\nReads are scoped to their owner")
    check("alice cannot read bob's task", db.get_task(conn, str(b_tid), ALICE) is None)
    check("an unowned reader cannot read alice's task", db.get_task(conn, str(a_tid)) is None)
    check("alice's list holds only her rows",
          [str(r["id"]) for r in db.list_tasks(conn, user_id=ALICE)] == [str(a_tid)])
    check("the unowned list never grew",
          all(str(r["id"]) not in (str(a_tid), str(b_tid)) for r in db.list_tasks(conn)))

    check("seen ids are per user",
          db.seen_message_ids(conn, ["shared-1"], ALICE) == {"shared-1"}
          and db.seen_message_ids(conn, ["shared-1"], uuid.uuid4()) == set())

    print("\nWrites are scoped to their owner")
    check("alice cannot close bob's task", not db.set_status(conn, str(b_tid), "done", ALICE))
    check("...and it is still open", db.get_task(conn, str(b_tid), BOB)["status"] == "open")
    check("bob can close his own", db.set_status(conn, str(b_tid), "done", BOB))

    print("\nPer-user watermark")
    check("a new user has no watermark", db.last_covered_epoch(conn, ALICE) is None)
    a_run = db.start_scan_run(conn, user_id=ALICE, progress_total=1)
    db.finish_scan_run(conn, a_run, emails_seen=3, emails_skipped=0, tasks_created=1,
                       tasks_updated=0, covered_through_epoch=1800000000)
    check("alice's run sets her watermark", db.last_covered_epoch(conn, ALICE) == 1800000000)
    check("...and not bob's", db.last_covered_epoch(conn, BOB) is None)
    # The invariant that matters most: a busy mailbox must not drag anyone
    # else's resume point forward past mail they have never been offered.
    check("...and not the unowned one", db.last_covered_epoch(conn) == 1700000000)

    print("\nQuota accounting")
    check("alice's recent emails are counted", db.emails_scanned_recently(conn, ALICE) == 3)
    check("bob has spent nothing", db.emails_scanned_recently(conn, BOB) == 0)

    print("\nAccounts")
    db.upsert_gmail_account(conn, ALICE, email="alice@example.org",
                            refresh_token_enc="v1:fake.fake")
    acct = db.get_gmail_account(conn, ALICE)
    check("account stored", acct is not None and acct["email"] == "alice@example.org")
    check("token is stored as written", acct["refresh_token_enc"] == "v1:fake.fake")
    check("a fresh account is not flagged", not acct["needs_reconsent"])
    check("an unknown user has no account", db.get_gmail_account(conn, BOB) is None)

    db.set_needs_reconsent(conn, ALICE)
    check("reconsent flag set", db.get_gmail_account(conn, ALICE)["needs_reconsent"])
    check("a flagged account is not a scan candidate",
          all(r["user_id"] != ALICE for r in db.list_scan_candidates(conn)))

    # Re-granting is exactly what the flag was asking for, so storing a new
    # token has to clear it — otherwise reconnecting leaves you stuck.
    db.upsert_gmail_account(conn, ALICE, email="alice@example.org",
                            refresh_token_enc="v1:fresh.fresh")
    check("a new token clears the flag",
          not db.get_gmail_account(conn, ALICE)["needs_reconsent"])
    candidates = db.list_scan_candidates(conn)
    check("...and the account is offered again", any(r["user_id"] == ALICE for r in candidates))
    check("candidates carry their last run",
          next(r for r in candidates if r["user_id"] == ALICE)["last_run_id"] == a_run)

    print("\nScan request queue")
    with conn.cursor() as cur:
        cur.execute("update gmail_accounts set scan_requested_at = now() where user_id = %s",
                    (ALICE,))
    conn.commit()
    requested = db.get_gmail_account(conn, ALICE)["scan_requested_at"]
    check("a request is visible to the worker", requested is not None)

    # A press that lands mid-scan must survive: the worker only clears the
    # timestamp it started from, so a newer one still triggers another pass.
    db.clear_scan_request(conn, ALICE, requested_at=datetime.now(timezone.utc))
    check("a request made after the run started is kept",
          db.get_gmail_account(conn, ALICE)["scan_requested_at"] is not None)
    db.clear_scan_request(conn, ALICE, requested_at=requested)
    check("the served request is cleared",
          db.get_gmail_account(conn, ALICE)["scan_requested_at"] is None)

    print("\nBackfilling the single-user era")
    # Bob is the awkward case on purpose: he already owns a copy of "shared-1"
    # and of the shared fingerprint, because the unowned rows above were written
    # with the same ids. That is the real production hazard — sign in, let a
    # scan run under the new uuid, then backfill — and claiming those rows would
    # violate the rescoped unique constraints and abort the whole backfill.
    before = db.unowned_row_counts(conn)
    check("there are unowned rows to claim", before["emails"] > 0)

    moved = db.backfill_user_id(conn, BOB)
    check("scan_runs are claimed outright", moved["scan_runs"] == before["scan_runs"])
    check("the colliding email is left behind", moved["emails"] == before["emails"] - 1)

    left = db.unowned_row_counts(conn)
    check("exactly the duplicates remain", left["emails"] == 1)
    check("bob still owns his original copy",
          db.get_gmail_account(conn, BOB) is None
          and db.seen_message_ids(conn, ["shared-1"], BOB) == {"shared-1"})
    check("the old watermark is now bob's", db.last_covered_epoch(conn, BOB) == 1700000000)
    check("...and alice's is untouched", db.last_covered_epoch(conn, ALICE) == 1800000000)

    check("re-running claims nothing new", db.backfill_user_id(conn, BOB)
          == {"emails": 0, "tasks": 0, "scan_runs": 0})

    print("\nPurging the leftover duplicates")
    preview = db.purge_unowned_duplicates(conn, BOB, dry_run=True)
    check("a dry run reports what it would delete", preview["emails"] == 1)
    check("...and deletes nothing", db.unowned_row_counts(conn)["emails"] == 1)

    purged = db.purge_unowned_duplicates(conn, BOB)
    check("the duplicate is gone", purged["emails"] == 1)
    # Migration 005 cannot set user_id NOT NULL until this is true.
    check("no unowned rows are left at all",
          db.unowned_row_counts(conn) == {"emails": 0, "tasks": 0, "scan_runs": 0})
    check("bob's own copy survived the purge",
          db.seen_message_ids(conn, ["shared-1"], BOB) == {"shared-1"})

    # -----------------------------------------------------------------------
    # Worker scheduling.
    #
    # Pure logic over rows the suite above already produced, so it runs here
    # rather than needing its own fixture. What is being checked is the decision
    # the worker makes before it touches Gmail: who is due, and who is already
    # being scanned by somebody else.
    # -----------------------------------------------------------------------
    print("\nWorker scheduling")
    from taskflow.worker import Candidate, is_invalid_grant, load_candidates

    def candidate(**kw):
        base = dict(
            user_id=ALICE, email="a@example.org", refresh_token_enc="v1:x.y",
            scan_requested_at=None, gmail_query=None, initial_lookback_days=None,
            max_emails_per_scan=None, last_started_at=None,
            last_finished_at=None, last_heartbeat_at=None,
        )
        return Candidate(**{**base, **kw})

    now = datetime.now(timezone.utc)
    long_ago = now - timedelta(hours=3)

    check("a never-scanned account is due",
          candidate().is_due(interval_seconds=1800))
    check("a just-scanned account is not due",
          not candidate(last_started_at=now, last_finished_at=now)
          .is_due(interval_seconds=1800))
    check("an account scanned long ago is due",
          candidate(last_started_at=long_ago, last_finished_at=long_ago)
          .is_due(interval_seconds=1800))

    # The Scan now button, which has to beat the interval.
    check("a fresh request makes a just-scanned account due",
          candidate(last_started_at=now, last_finished_at=now,
                    scan_requested_at=now + timedelta(seconds=1))
          .is_due(interval_seconds=1800))
    check("a request older than the last run is already served",
          not candidate(last_started_at=now, last_finished_at=now,
                        scan_requested_at=now - timedelta(minutes=5))
          .is_due(interval_seconds=1800))

    # A live scan holds the account; a killed one must not hold it forever.
    check("a beating run is treated as running",
          candidate(last_started_at=now, last_heartbeat_at=now).is_running)
    check("...and blocks a request from starting another",
          not candidate(last_started_at=now, last_heartbeat_at=now,
                        scan_requested_at=now).is_due(interval_seconds=1800))
    check("a run with a stale heartbeat is not running",
          not candidate(last_started_at=long_ago, last_heartbeat_at=long_ago)
          .is_running)
    check("...so the account becomes due again",
          candidate(last_started_at=long_ago, last_heartbeat_at=long_ago)
          .is_due(interval_seconds=1800))

    check("invalid_grant is recognised",
          is_invalid_grant(Exception("(invalid_grant: Token has been expired or revoked.)")))
    check("an unrelated failure is not",
          not is_invalid_grant(Exception("503 Service Unavailable")))

    # The advisory lock the worker takes so two of them cannot scan one mailbox.
    print("\nPer-user scan lock")
    with db.connect(S) as other:
        from taskflow.worker import _try_lock, _unlock
        check("the lock can be taken", _try_lock(conn, ALICE))
        check("a second connection is refused", not _try_lock(other, ALICE))
        check("a different user is unaffected", _try_lock(other, BOB))
        _unlock(conn, ALICE)
        check("released, it can be taken again", _try_lock(other, ALICE))
        _unlock(other, ALICE)
        _unlock(other, BOB)

    rows = load_candidates(conn)
    check("candidates load into the worker's shape",
          all(isinstance(r, Candidate) for r in rows))

# -----------------------------------------------------------------------
# Migration 005: ownership becomes mandatory.
#
# Everything above ran against 001-004, and the backfill section left no
# unowned rows behind — which is exactly the precondition 005 waits for. This
# is the real upgrade sequence, not a simulation of it.
# -----------------------------------------------------------------------
print("\nMigration 005 closes the door")
applied = db.init_db(S)
check("every migration applies, and re-applies, without error",
      any(name.startswith("005") for name in applied), str(applied))

with db.connect(S) as conn:
    with conn.cursor() as cur:
        cur.execute(
            """
            select table_name, is_nullable
              from information_schema.columns
             where table_schema = 'public' and column_name = 'user_id'
               and table_name in ('emails', 'tasks', 'scan_runs')
             order by table_name
            """
        )
        nullable = {r["table_name"]: r["is_nullable"] for r in cur.fetchall()}
    check("user_id is NOT NULL on all three tables",
          set(nullable.values()) == {"NO"}, str(nullable))

    # The point of the constraint: an unowned row can no longer be written at
    # all, so a future code path that forgets to pass a user fails loudly here
    # rather than quietly creating rows nobody can see.
    try:
        db.upsert_email(conn, mail("post-005", "t-post", "No owner"), True)
        conn.commit()
        check("an unowned insert is rejected", False, "it was accepted")
    except Exception as exc:
        conn.rollback()
        check("an unowned insert is rejected", "not-null" in str(exc).lower()
              or "null value" in str(exc).lower(), str(exc)[:80])

    # And ownership still works normally on the other side of the migration.
    owned = db.upsert_email(conn, mail("post-005", "t-post", "Owned"), True, ALICE)
    conn.commit()
    check("an owned insert still works", owned is not None)
    check("...and stays scoped to its owner",
          db.seen_message_ids(conn, ["post-005"], ALICE) == {"post-005"}
          and db.seen_message_ids(conn, ["post-005"], BOB) == set())

    print("\nSender whitelist")
    check("existing accounts start with empty lists", db.approved_senders(conn, ALICE) == [])
    conn.execute("select add_whitelist_senders(%s, %s, true)", (ALICE, ["client@example.com"]))
    conn.commit()
    snapshot = db.approved_senders(conn, ALICE)
    check("adding a sender queues historical mail", len(snapshot) == 1 and snapshot[0].backfill_before is not None)
    check("sender lists are scoped to their owner", db.approved_senders(conn, BOB) == [])
    conn.execute("select add_whitelist_senders(%s, %s, false)", (ALICE, ["client@example.com"]))
    conn.commit()
    check("duplicates preserve start and pending history", db.approved_senders(conn, ALICE) == snapshot)
    conn.execute("update sender_whitelist set backfill_before = now() + interval '1 second' where user_id = %s", (ALICE,))
    conn.commit()
    db.complete_sender_backfills(conn, ALICE, snapshot)
    check("an older scan cannot clear a newer request", db.approved_senders(conn, ALICE)[0].backfill_before is not None)
    current = db.approved_senders(conn, ALICE)
    db.complete_sender_backfills(conn, ALICE, current)
    check("a drained historical window is cleared", db.approved_senders(conn, ALICE)[0].backfill_before is None)
    before = db.last_covered_epoch(conn, ALICE)
    rid = db.start_scan_run(conn, user_id=ALICE, scan_kind="backfill")
    db.set_scan_workload(conn, rid, total=2, backlog=5)
    workload = conn.execute("select progress_total, backlog_total from scan_runs where id = %s", (rid,)).fetchone()
    check("batch progress and matching backlog are separate", workload == {"progress_total": 2, "backlog_total": 5})
    db.finish_scan_run(conn, rid, emails_seen=0, emails_skipped=0, tasks_created=0,
                       tasks_updated=0, covered_through_epoch=2000000000)
    check("historical runs cannot affect the normal checkpoint", db.last_covered_epoch(conn, ALICE) == before)
    try:
        conn.execute("select add_whitelist_senders(%s, %s, false)",
                     (ALICE, [f"sender{i}@example.com" for i in range(100)]))
        conn.commit()
        check("sender limit is enforced atomically", False)
    except Exception as exc:
        conn.rollback()
        check("sender limit is enforced atomically", "100 senders" in str(exc))
    check("a failed batch leaves the list unchanged", len(db.approved_senders(conn, ALICE)) == 1)
    check("whitelist RLS is enabled", conn.execute(
        "select relrowsecurity from pg_class where oid='sender_whitelist'::regclass").fetchone()["relrowsecurity"])
    conn.execute("do $$ begin if not exists (select 1 from pg_roles where rolname='whitelist_reader') then create role whitelist_reader nologin; end if; end $$")
    conn.execute("grant usage on schema public to whitelist_reader")
    conn.execute("grant select on sender_whitelist to whitelist_reader")
    conn.commit()
    conn.execute("set local role whitelist_reader")
    check("a role without server privileges cannot see any senders", conn.execute(
        "select count(*) as n from sender_whitelist").fetchone()["n"] == 0)
    conn.rollback()
    check("the whitelist mutation is not publicly executable", not conn.execute(
        "select has_function_privilege('whitelist_reader', 'add_whitelist_senders(uuid,text[],boolean)', 'execute') as allowed"
    ).fetchone()["allowed"])

    print("\nEditable scan checkpoint")
    epoch, version, override = db.scan_checkpoint(conn, ALICE)
    bobs_checkpoint = db.scan_checkpoint(conn, BOB)
    check("the last successful checkpoint seeds the saved default", epoch == before and not override)
    conn.execute("update gmail_accounts set scan_checkpoint_at = to_timestamp(1700000000), "
                 "scan_checkpoint_override = true, scan_checkpoint_version = gen_random_uuid() where user_id = %s", (ALICE,))
    conn.commit()
    chosen, selected_version, override = db.scan_checkpoint(conn, ALICE)
    check("a selected checkpoint can move backwards", chosen == 1700000000 and override)
    check("editing does not change another user's checkpoint", db.scan_checkpoint(conn, BOB) == bobs_checkpoint)
    rid = db.start_scan_run(conn, user_id=ALICE)
    db.finish_scan_run(conn, rid, emails_seen=0, emails_skipped=0, tasks_created=0, tasks_updated=0,
                       covered_through_epoch=1800000010, checkpoint_version=version)
    check("an older in-flight scan cannot overwrite a user edit", db.scan_checkpoint(conn, ALICE) == (chosen, selected_version, True))
    for kind, error, covered, deferred in [('normal', 'failed', None, 0), ('normal', None, None, 5), ('backfill', None, 1800000020, 0)]:
        rid = db.start_scan_run(conn, user_id=ALICE, scan_kind=kind)
        db.finish_scan_run(conn, rid, emails_seen=0, emails_skipped=0, tasks_created=0, tasks_updated=0,
                           covered_through_epoch=covered, checkpoint_version=selected_version,
                           error=error, emails_deferred=deferred)
        check(f"{kind} error={error} deferred={deferred} keeps the selected checkpoint",
              db.scan_checkpoint(conn, ALICE) == (chosen, selected_version, True))
    rid = db.start_scan_run(conn, user_id=ALICE)
    db.finish_scan_run(conn, rid, emails_seen=0, emails_skipped=0, tasks_created=0, tasks_updated=0,
                       covered_through_epoch=1800000030, checkpoint_version=selected_version)
    check("a successful full scan saves its checkpoint as the next default",
          db.scan_checkpoint(conn, ALICE) == (1800000030, selected_version, False))
    rid = db.start_scan_run(conn, user_id=ALICE)
    db.finish_scan_run(conn, rid, emails_seen=0, emails_skipped=0, tasks_created=0, tasks_updated=0,
                       covered_through_epoch=1800000020, checkpoint_version=selected_version)
    check("a slower old run cannot move the saved default backwards",
          db.scan_checkpoint(conn, ALICE) == (1800000030, selected_version, False))

    print("\nLive board refresh visibility")
    rid = db.start_scan_run(conn, user_id=ALICE)
    eid = db.upsert_email(conn, mail("live-refresh", "live-refresh-thread", "New request"), True, ALICE)
    tid, _ = db.upsert_task(conn, eid, task("Refresh live board", "high", "high"),
                            fingerprint("Refresh live board", "live-refresh-thread"), ALICE)
    db.update_scan_totals(conn, rid, emails_seen=1, tasks_created=1, tasks_updated=0)
    with db.connect(S) as reader:
        check("refresh counter is invisible before the email commits", reader.execute(
            "select emails_seen from scan_runs where id = %s", (rid,)).fetchone()["emails_seen"] == 0)
        check("tasks are invisible before the email commits", db.get_task(reader, str(tid), ALICE) is None)
    conn.commit()
    with db.connect(S) as reader:
        live = reader.execute("select emails_seen, tasks_created, finished_at from scan_runs where id = %s", (rid,)).fetchone()
        check("saved email count is visible while the scan is still running", live["emails_seen"] == 1 and live["finished_at"] is None)
        check("the new task and counter become visible together", live["tasks_created"] == 1 and db.get_task(reader, str(tid), ALICE) is not None)

    print("\nDelete from the board and undo")
    conn.execute("update tasks set deleted_at = now(), manually_edited = true "
                 "where id = %s and user_id = %s", (tid, ALICE))
    conn.commit()
    deleted_at = conn.execute("select deleted_at from tasks where id = %s", (tid,)).fetchone()["deleted_at"]
    check("deleted tasks are hidden from details", db.get_task(conn, str(tid), ALICE) is None)
    check("deleted tasks are hidden from the board worklist", tid not in {t["id"] for t in db.list_tasks(conn, user_id=ALICE)})
    check("deleted tasks are excluded from file backfills", tid not in {t["id"] for t in db.tasks_needing_files(conn, ALICE)})
    same_id, created = db.upsert_task(conn, eid, task("Refresh live board", "low", "low"),
                                    fingerprint("Refresh live board", "live-refresh-thread"), ALICE)
    conn.commit()
    check("a scan cannot recreate a deleted task", same_id == tid and not created and db.get_task(conn, str(tid), ALICE) is None)
    result = conn.execute("update tasks set deleted_at = null where id = %s and user_id = %s returning id", (tid, BOB)).fetchall()
    conn.commit()
    check("another user cannot undo the deletion", not result and db.get_task(conn, str(tid), ALICE) is None)
    conn.execute("update tasks set deleted_at = null where id = %s and user_id = %s and deleted_at = %s", (tid, ALICE, deleted_at))
    conn.commit()
    check("undo restores the original task", db.get_task(conn, str(tid), ALICE) is not None)

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
