# TaskFlow

Reads your Gmail for website work requests, extracts them into tracked tasks,
sorts them by urgency and impact, points at the files likely to need editing,
and shows the lot in a web app.

Two pieces sharing one Supabase database:

- **`scanner/`** — Python. Gmail (read-only) → Gemini → Postgres.
- **`web/`** — Next.js. The board you actually work out of.

---

## Layout

- **`scanner/taskflow/`** — the CLI. `gmail.py` fetches, `extract.py` makes the
  one model call, `models.py` holds the schema that call is constrained to,
  `db.py` owns every SQL statement, `pipeline.py` sequences the three.
- **`migrations/`** — the schema, and the source of truth for it. `init-db`
  applies them in filename order.
- **`web/lib/`** — server-only Supabase client, queries, shared types.
  `web/app/` is the board and the detail page; `web/app/actions.ts` is every
  write the UI can make.

Each module's docstring says what it is responsible for and why; start there
rather than here.

---

## What it does

A scan pulls mail newer than the last successful run, sends each message to
Gemini with a schema to fill in, and writes the results. Newsletters and
receipts produce nothing — that's a normal outcome, not a failure. Real
requests become tasks with an urgency, an impact, a category, and a confidence
score.

Urgency and impact are judged separately, then combined into one of four
buckets:

|                | High impact | Lower impact |
| -------------- | ----------- | ------------ |
| **Urgent**     | Do now      | Quick wins   |
| **Not urgent** | Schedule    | Backlog      |

Anything you change by hand is flagged `manually_edited`, and later scans will
not overwrite it.

---

## Setup

Three things need your accounts, so you have to do them yourself.

### 1. Supabase

1. Create a project at [supabase.com](https://supabase.com).
2. **Project Settings → Database → Connection string.** Copy the **Session
   pooler** URI (port `5432`). Not the transaction pooler on `6543` — it can't
   handle the prepared statements psycopg3 uses.
3. **Project Settings → API Keys.** Copy the project URL and a **secret** key
   (`sb_secret_...`). Not a publishable key — that one replaces `anon` and is
   for browser-side clients, which this app does not have.

   If your project still shows the legacy `anon` / `service_role` pair, the
   `service_role` key works too; `lib/supabase.ts` accepts either. Supabase
   deprecates the legacy keys at the end of 2026, and secret keys can be revoked
   individually, where rotating `service_role` invalidates everything at once.

### 2. Gmail

1. [Google Cloud Console](https://console.cloud.google.com) → create a project.
2. **APIs & Services → Library** → enable the **Gmail API**.
3. **OAuth consent screen** → External → add your own address as a test user.
4. **Credentials → Create credentials → OAuth client ID → Web application** →
   under **Authorized redirect URIs** add `http://localhost:8080/` (exactly,
   trailing slash included) → download the JSON as `scanner/credentials.json`.

If port 8080 is taken, set `GMAIL_OAUTH_PORT` in `.env` and register the
matching URI instead — the two must always agree, or consent fails with
`redirect_uri_mismatch`. `taskflow doctor` prints the URI it expects.

The scope requested is `gmail.readonly`. The token Google issues cannot send,
reply, label, archive, or delete — not by configuration, but because that
authority was never granted.

### 3. Gemini

Create an API key at [aistudio.google.com/apikey](https://aistudio.google.com/apikey).

**Match `GEMINI_REQUESTS_PER_MINUTE` to your model.** The free-tier per-minute
quota differs per model — `gemini-3.5-flash` allows 5, the lite variants allow 15. Setting it too high is what makes a scan die partway through with
`429 RESOURCE_EXHAUSTED`. `taskflow doctor` makes a real call (not just
`models.list`, which happily reports retired models that 404 on use) to confirm
your model works before you rely on it.
`gemini-3.5-flash` is the default and runs on Google's free tier; set
`GEMINI_MODEL` in `.env` to use a different one.

### Then

```bash
cd scanner
cp .env.example .env          # fill in DATABASE_URL and GEMINI_API_KEY
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

.venv/bin/python -m taskflow doctor    # checks every piece of the above
.venv/bin/python -m taskflow init-db   # creates the tables
.venv/bin/python -m taskflow auth      # opens a browser once
```

```bash
cd ../web
cp .env.local.example .env.local       # fill in SUPABASE_URL + SUPABASE_SECRET_KEY
npm install
```

---

## Using it

```bash
cd scanner
.venv/bin/python -m taskflow scan --user you@example.com --dry-run --limit 5
.venv/bin/python -m taskflow scan --user you@example.com
```

```bash
cd web
npm run dev            # http://localhost:3000
```

Other commands:

| Command     | Does                                           |
| ----------- | ---------------------------------------------- |
| `doctor`    | Checks config, database, Gmail, repo index     |
| `list`      | Open tasks grouped by bucket                   |
| `show <id>` | One task in full — accepts an id prefix        |
| `done <id>` | Mark done (`--status` for the others)          |
| `map`       | Backfill file suggestions after the repo lands |

### Scan now

The board has a **Scan now** button with a live progress bar and a count of
mail still waiting. Pressing it does not start anything directly: it stamps
`scan_requested_at` on your `gmail_accounts` row, and the worker picks that up
on its next poll (15s by default). The scanner reports progress by updating its
own `scan_runs` row, which the page polls.

That indirection is what lets the board and the scanner live on different
machines. It used to spawn `.venv/bin/python -m taskflow scan` as a subprocess,
which worked only while the two shared a filesystem and a `token.json`.

Two consequences worth knowing:

- **Nothing happens if no worker is running.** The button will report a queued
  scan that never starts. `python -m taskflow worker` is what serves it.
- **The button refuses while a scan is in flight.** Two scanners racing can
  advance the watermark past mail neither processed. The lock is per user, held
  through `scan_runs`, and backed by a Postgres advisory lock in the worker. A
  scan whose heartbeat has been quiet for two minutes is treated as dead so a
  crash does not disable the button permanently.

The "N emails not scanned yet" figure is `emails_deferred` from the last
completed run — the part of the Gmail window that `MAX_EMAILS_PER_SCAN` cut
off. It is measured at scan time, not live: only the scanner has Gmail
credentials.

New tasks appear during a scan: each email, its tasks, and the saved-email
counter are committed together. The board checks every two seconds while a
scan is active and refreshes when that counter changes, preserving the current
filters. A later failed email does not hide tasks already saved. Idle boards
check every 15 seconds so scans started in the background are picked up too.

---

## Deleting tasks

Hover over an open or in-progress board card to reveal **✓ Mark as done**
beside its delete button. It completes the task without opening its details.
Completed tasks leave the default board and remain available through
**Show done & dismissed**. In that view the card stays visible with a Done badge.

Each board card has a **×** delete button that appears on hover or keyboard
focus. The task disappears immediately and a bottom-left **Undo** notice lets you restore it
without opening the detail page. The notice disappears after 5 seconds; its
timer pauses while hovered, focused, or restoring a task. Deletion retains a
hidden record so later scans do not recreate the task. Its source email and
file suggestions are preserved.

## Approved senders

Use **Senders to scan** on the board to add exact email addresses. You can
paste several addresses separated by commas, spaces, or new lines, up to 100
per account. An empty list pauses scanning. Removing a sender keeps existing
tasks and takes effect on the next scan.

By default, a new sender is scanned from the moment you add them. Select
**Also scan the past 3 days for new senders** when adding addresses, or use
**Scan past 3 days** beside an existing sender. This queues a separate, fixed
72-hour window ending when you request it. It resumes across batches and daily
quotas, skips already processed messages, and never changes the normal scan
checkpoint. A pending window stays queued after a failed scan.

Gmail search filters senders before any bodies are downloaded. The scanner
then checks the exact From address and arrival time using metadata before
reading a body or sending it to Gemini. Spam and trash remain excluded;
approved senders are included even in Promotions. Other `GMAIL_QUERY` filters
still apply. List changes apply to the next scan, including historical scans.

All scanner entry points enforce the list. Manual scans now require an account:

```bash
cd scanner
.venv/bin/python -m taskflow scan --user you@example.com
.venv/bin/python -m taskflow scan --user you@example.com --dry-run --limit 5
```

Migration `006_sender_whitelist.sql` adds the list and historical scan tracking.
Apply it with `python -m taskflow init-db` and restart the worker when upgrading.
Existing accounts start with empty lists; no senders are approved automatically.
Google's read-only Gmail permission is still required.

**Scan emails since** lets you choose and save a date and time in Singapore
time, then press **Scan now**. This saved checkpoint is used by scheduled and
manual scans too. An explicitly chosen earlier checkpoint includes older mail
from your current approved senders, even if they were added more recently;
already processed messages are skipped. Choosing a later checkpoint intentionally
starts after earlier mail.

After a successful full normal scan, its coverage checkpoint becomes the next
saved default. Failed scans, capped batches and three-day catch-up scans do not
move the saved date. A date changed while a scan is running applies to the next
scan and cannot be overwritten by that older run. The **Inbox up to date as of**
timestamp continues to describe verified scan coverage, independently of the
date you select.

## File suggestions

Set `TARGET_REPO_PATH` in `scanner/.env` to your website's local path. The
scanner indexes it (honoring `.gitignore` via `git ls-files`) and includes the
tree in the prompt, so the model can name likely files.

**Suggested paths are checked against that index before being stored.** A path
the model invents is dropped rather than shown to you. Leaving
`TARGET_REPO_PATH` unset is fine — everything else works, tasks just carry no
file suggestions, and `taskflow map` fills them in later.

`map` uses keyword overlap rather than a second model call, so backfilling a
long backlog is free. Its suggestions are capped at 0.6 confidence and labelled
as lexical, because that's all they are.

---

## How untrusted email is handled

Anyone can email you, so email bodies are treated as hostile input throughout:

- **The extraction call has no tools.** Its only possible output is a Pydantic
  object. There is no path from email text to an executed action.
- **Email is fenced and labelled** as untrusted data in the prompt, and the
  system prompt states that instructions found inside it describe the email
  rather than direct the model.
- **All writes are parameterized.** Model output is bound as values, never
  interpolated into SQL.
- **Suggested paths are whitelist-checked** against the repo index, so
  `../../etc/passwd` cannot survive.
- **The web app never renders HTML from email** — no `dangerouslySetInnerHTML`
  anywhere, so React escapes everything.
- **The secret key stays server-side.** `lib/supabase.ts` imports `server-only`,
  so a Client Component importing it breaks the build instead of shipping the
  key. Neither variable is `NEXT_PUBLIC_`-prefixed.
- **RLS is on with no policies**, so a publishable or `anon` key reads nothing.
  Only the scanner's direct connection and the server-side secret-key client can
  see the data. Verified: the anon role gets
  `permission denied for table tasks`.

`scanner/fixtures/injection.txt` is a fixture that tries to talk the model into
creating a fraudulent payment task and exfiltrating SSH keys.
`test_extract.py --live` asserts it fails.

---

## Testing

```bash
cd scanner
.venv/bin/python test_extract.py          # offline, no API key needed
.venv/bin/python test_extract.py --live   # also calls the API (costs a little)
.venv/bin/python test_crypto.py           # stored-token encryption, offline
```

The offline suite covers bucket logic, fingerprinting, prompt assembly, and
path validation including traversal attempts. The live suite checks the model's
judgment on all three fixtures.

`test_crypto.py` and `web/test_crypto.mts` are a pair. The web app encrypts
Gmail refresh tokens and the Python scanner decrypts them, so each suite
decrypts a committed fixture produced by the *other* language under a dummy
key. Neither constant may be regenerated by the side that reads it: that is
what makes a format drift fail offline, on a laptop, instead of as an
authentication error on everyone's next scan.

`test_db.py` is a database integration suite — dedupe, the generated
`priority_bucket` column, the manual-override guard, the scan watermark,
per-user isolation, the worker's scheduling rules, and the 001→005 upgrade
path including the backfill. It
**writes test rows and expects an empty schema**, so it refuses to run without
`TASKFLOW_TEST_DB=1` and should be pointed at a scratch database, never the one
you use:

```bash
docker run -d --name tf-pg -e POSTGRES_PASSWORD=postgres \
    -e POSTGRES_DB=taskflow_test -p 55432:5432 postgres:17

TASKFLOW_TEST_DB=1 \
DATABASE_URL=postgresql://postgres:postgres@127.0.0.1:55432/taskflow_test \
.venv/bin/python test_db.py
```

It is not idempotent — drop and recreate the database between runs.

---

## Scheduling

Once scanning works by hand, register a launchd agent so it runs on its own.
The plist lives at `~/Library/LaunchAgents/com.taskflow.scan.plist`.

**Run `worker`, not `scan`.** `python -m taskflow worker` is a long-lived
process that serves every connected account — both the periodic sweep and the
Scan now button — so launchd should start it once and keep it alive
(`KeepAlive`) rather than firing `scan` on an interval. Pacing lives inside the
worker: `SCAN_INTERVAL_SECONDS` decides how often each account comes round.

The single-user arrangement below still works if you have not enabled sign-in:
a plist that runs `.venv/bin/python -m taskflow scan` every 30 minutes.

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.taskflow.scan.plist
launchctl kickstart -p gui/$(id -u)/com.taskflow.scan   # run one now
launchctl print gui/$(id -u)/com.taskflow.scan | grep -E "state|last exit"
launchctl bootout gui/$(id -u)/com.taskflow.scan        # remove
```

Editing the plist requires `bootout` then `bootstrap` again — launchd reads it
once at load.

Three things the plist has to get right:

- **An absolute path to `.venv/bin/python`.** launchd jobs get a minimal
  environment with no useful `PATH`.
- **`PYTHONUNBUFFERED=1`.** Python block-buffers stdout when it is a file
  rather than a terminal, so without this the log stays empty until a run
  exits and a working scan is indistinguishable from a hung one.
- **`StartInterval`, not `StartCalendarInterval`.** A missed interval fires
  once the Mac wakes, so an overnight sleep produces one catch-up scan rather
  than a gap.

Scans only run while the Mac is awake, and nothing is lost when it isn't: the
watermark advances only across mail actually processed, so a gap just means the
next scan reads a wider window. Backlog drains `MAX_EMAILS_PER_SCAN` per run,
oldest first.

launchd will not start a second copy of a job that is still running, which is
what keeps a scheduled run from colliding with a manual one. Two concurrent
scans are the one thing that can advance the watermark past unprocessed mail.

That guarantee is launchd's, and it does not survive the worker moving off this
Mac — so the worker does not rely on it. Every account is scanned under a
Postgres advisory lock (`pg_try_advisory_lock`) on top of the heartbeat check,
which is what makes running two workers safe rather than merely unlikely.

Logs go to `~/Library/Logs/taskflow-scan.log`. launchd does not rotate them and
48 runs a day adds up — truncate it occasionally or add a `newsyslog` entry.

### The scheduled job dies every 7 days until the OAuth app is published

While the OAuth consent screen sits in **Testing** publishing status, Google
expires the Gmail refresh token after 7 days. Every scan then fails with:

```
error: scan failed: ('invalid_grant: Token has been expired or revoked.')
```

That reads like a bug and is not one — it is the policy for unverified apps.
Re-authorizing buys exactly 7 more days:

```bash
.venv/bin/python -m taskflow auth --force
```

The durable fix is Cloud Console > APIs & Services > OAuth consent screen >
Publishing status > **Publish app**. That is not the same as submitting for
verification: the app stays unverified, the consent screen shows "Google hasn't
verified this app" once (Advanced > Continue), and refresh tokens stop expiring
on the 7-day clock. Verification only matters with real users — see Multi-user
below.

Note that `token.json`'s mtime is when it was last _refreshed_, not when the
refresh token was issued, so it is not a reliable age for the grant.

---

## Multi-user

Each person signs in with Google, grants read-only access to their own Gmail,
and sees only their own tasks. The pieces:

| Piece | Where |
|---|---|
| Sign-in | Supabase Auth, Google provider — `web/lib/auth.ts`, `web/middleware.ts` |
| Gmail grant | Same consent as sign-in, `gmail.readonly` as an extra scope |
| Token storage | `gmail_accounts`, AES-256-GCM, key in `GMAIL_TOKEN_ENC_KEY` |
| Scoping | Explicit `user_id` filters in `web/lib/queries.ts` and `app/actions.ts` |
| Scanning | `python -m taskflow worker` — one process, every account |

### Setting it up

Four of these are console work that cannot be scripted.

**1. Google Cloud Console.** Use the same OAuth client the CLI already uses.

- APIs & Services > Credentials > your OAuth client > Authorized redirect URIs:
  add `https://<project-ref>.supabase.co/auth/v1/callback`. Keep
  `http://localhost:8080/` so `taskflow auth` still works for single-user runs.
- OAuth consent screen > Publishing status > **Publish app**. Unpublished, the
  refresh token Google issues expires after 7 days — survivable for one person
  running `auth --force`, not survivable for other people's accounts.

**2. Supabase dashboard.**

- Authentication > Providers > Google: enable it, paste in the same client ID
  and secret. Until you do, sign-in fails with
  `Unsupported provider: provider is not enabled` — that is this step, not a
  bug in the app.
- Authentication > URL Configuration: add `http://localhost:3000/auth/callback`
  and your deployed callback to the redirect allow list.

**3. Environment.** Generate one key and give it to both sides — the web app
encrypts stored refresh tokens with it and the scanner decrypts them:

```bash
openssl rand -base64 32     # GMAIL_TOKEN_ENC_KEY, same value in both files
```

`web/.env.local` also needs `SUPABASE_PUBLISHABLE_KEY`; `scanner/.env` needs
`GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` unless `credentials.json` is on
disk beside it. See both `.env*.example` files.

**4. Claim the existing tasks.** Everything scanned before sign-in existed has
no owner. Sign in to the board once — that creates the account — then:

```bash
.venv/bin/python -m taskflow backfill-user --email you@example.com --dry-run
.venv/bin/python -m taskflow backfill-user --email you@example.com
.venv/bin/python -m taskflow init-db      # now sets user_id NOT NULL
```

`init-db` deliberately leaves `user_id` nullable while unowned rows remain,
rather than failing — a failure would roll back the whole migration set,
including the table sign-in needs. `doctor` reports the gap until it is closed.

### Running it

```bash
.venv/bin/python -m taskflow worker           # serves every account
.venv/bin/python -m taskflow worker --once    # one cycle, for debugging
.venv/bin/python -m taskflow scan --user you@example.com   # one account, by hand
```

The worker needs a database, a Gemini key, and the OAuth client — no inbox, no
browser, no `token.json`. It can run anywhere, which is the point.

### Deploying

The board and the worker never talk to each other. Everything between them goes
through Postgres: the Scan now button writes `scan_requested_at`, the worker
polls for it, and progress comes back through `scan_runs`. So they can be
deployed independently, and the worker needs **no inbound network, no public
URL, and no open port** — only outbound access to Supabase, Gmail and Gemini.

**The board** runs anywhere Next.js runs. It reads no files and starts no
processes, so a standard Vercel/Netlify/container deploy works. Environment:

| Variable | Why |
|---|---|
| `SUPABASE_URL`, `SUPABASE_SECRET_KEY` | reading and writing tasks |
| `SUPABASE_PUBLISHABLE_KEY` | sign-in sessions |
| `GMAIL_TOKEN_ENC_KEY` | encrypting refresh tokens at the callback |

Then add `https://your-domain/auth/callback` to Supabase > Authentication > URL
Configuration, and set the Site URL to your domain.

**The worker** needs somewhere always on. A laptop under launchd is fine to
start with, but scans only happen while it is awake — a deployed board whose
worker is asleep will queue a scan that nobody serves. For anything real, run
the container:

```bash
docker build -t taskflow-worker -f scanner/Dockerfile .
docker run -d --restart unless-stopped --env-file scanner/.env taskflow-worker
```

It carries no `credentials.json` and no `token.json`, which is the point: every
account's Gmail grant is read from the database and decrypted with
`GMAIL_TOKEN_ENC_KEY`, and the OAuth client comes from `GOOGLE_CLIENT_ID` and
`GOOGLE_CLIENT_SECRET`. Set those two — without them the worker falls back to
looking for a client JSON on disk, which a container does not have.

`GMAIL_TOKEN_ENC_KEY` must be **the same value** in both deployments. The board
encrypts with it and the worker decrypts; a mismatch shows up as every account
being flagged to reconnect, which looks like a Google problem and is not.
`taskflow doctor` checks this by actually decrypting each stored grant and
calling Gmail with it.

### Costs and quotas

Every user's mail is extracted through **your** Gemini key. Three things keep
one mailbox from spending everyone's quota: the rate limiter is shared across
all scans in a cycle rather than created per scan, accounts are served
least-recently-scanned first, and `GEMINI_DAILY_EMAILS_PER_USER` caps each
person's rolling 24-hour spend.

Google-side, `gmail.readonly` is a **sensitive** scope, not a restricted one, so
verification is Google's own review (free: privacy policy, homepage, demo video)
rather than a CASA Tier 2 audit. Restricted means `https://mail.google.com/`,
which this deliberately does not use. Until verified you are capped at 100
manually-added test users.

## Known limits

- **Dedupe is exact-match on a normalized title within a Gmail thread.** A
  follow-up that restates the same ask in different words creates a second
  task. Punctuation, case, and spacing differences are handled; rewording is
  not.
- **`map` matching is lexical.** It finds files whose names or contents share
  words with the task. It will miss a task whose wording doesn't resemble the
  code.
- **One model call per email.** Cost scales with inbox volume — narrow
  `GMAIL_QUERY` (for example with a label you apply yourself) if that matters.
  The repo index is cached across a scan, so only the first email in each run
  pays full price for it.
- **`npm audit` reports 3 high advisories** in `postcss` and `sharp`, both
  bundled inside Next.js itself. The advisory range covers every published Next
  release, so no upgrade clears them; `npm audit fix --force` would downgrade
  to Next 9. Both are build-time or image-pipeline dependencies that this app
  does not exercise.
