# TaskFlow

Reads Gmail, extracts website maintenance tasks with Gemini, stores them in
Supabase, shows them on a Next.js board sorted by urgency × impact.

Multi-user: each person signs in with Google and grants read-only access to
their own inbox. Built August 2026.

## Layout

- `scanner/` — Python CLI. Gmail (read-only OAuth) → Gemini → Postgres.
- `web/` — Next.js 15 App Router board. Server Components + Server Actions.
- `migrations/` — schema, source of truth. `init-db` applies all in filename order.

## Status

Working end-to-end. Real emails have been scanned into real tasks.

| Piece | State |
|---|---|
| Schema + migrations | Applied to Supabase (PG 17.6). 001, 002, 003 all live. |
| Gmail auth | Read-only, token stored — **expires every 7 days**, see below |
| Gemini extraction | Working — but see the model note below; the lite models 504 |
| Rate limiting | Paced + retrying. Live suite: 3 back-to-back calls, 0 rejections |
| Web board + detail | Working; verified against real data |
| CLI | `doctor`, `auth`, `init-db`, `scan`, `list`, `show`, `done`, `map` |
| Scheduled scan | launchd — run `worker`, not `scan`, once sign-in is live |
| Scan now button | Working — queues a request the worker picks up |
| Sign-in | Google via Supabase Auth — working, verified end to end |
| Worker | `com.taskflow.worker` launchd agent, KeepAlive. Also builds as a container |
| Drag and drop | Working — drag a card between columns, or Shift+←/→ |
| Git + CI | Repo initialised 14 Aug 2026, one commit. CI written, never run |

**Not done:** `TARGET_REPO_PATH` unset so file suggestions are off, not
deployed anywhere yet, frontend never tested below 1280px, no git remote. Sign-in is
built but unverified end to end — the Google provider is not yet enabled in
the Supabase dashboard, so no account has completed consent and no token has
ever been stored or decrypted in anger.

## CI (added 14 Aug 2026)

`.github/workflows/ci.yml` — three jobs, no secrets, all offline: the
extraction suite, the database suite against a `postgres:17` service
container, and the web typecheck plus build. **Never actually run on GitHub**
— there is no remote yet. All three were verified locally first.

- **The live Gemini suite and everything Gmail stay out.** Live calls burn
  free-tier quota, and the refresh token expires every 7 days while the OAuth
  app is in Testing, so a live job would go red on a schedule for reasons that
  are not code.
- **The database job needs no migration step.** `test_db.py` applies them via
  `db.init_db`, and a fresh container per run is exactly the empty,
  never-reused schema the suite demands — the one thing CI does better than a
  laptop.
- **The web build needs no Supabase vars.** Both pages are `force-dynamic` and
  guard on `isConfigured`, so nothing queries at build time. If a page ever
  loses `force-dynamic` the job fails, which is the warning worth having.
- **No CD, deliberately.** Nothing to deploy to, and `startScan` spawns the
  local CLI. A deploy step would ship an unauthenticated board.
- `next lint` is not run — there is no ESLint config in `web/`. `tsc --noEmit`
  is the typecheck.

## Scan now (added 11 Aug 2026, rewritten for multi-user)

`startScan` in `web/app/actions.ts` stamps `scan_requested_at` on the user's
`gmail_accounts` row; `taskflow worker` picks it up on its next poll. It used
to spawn the CLI directly, which needed the scanner on the same machine — that
was the last thing tying the board to one host and one mailbox.

Everything else travels through `scan_runs` (migration 003): the scanner writes
`progress_current` / `progress_total` / `progress_subject` / `heartbeat_at`
before each email, and `ScanPanel.tsx` polls a Server Action every 2s. That was
chosen over streaming stdout precisely so the progress bar survives the scanner
moving off this machine — only the spawn call would need replacing.

- **`progress_total` is the todo count, not the window.** A run listing 50
  messages with 49 already seen has 1 to do; a bar over the window would sit
  at 98% and look stuck.
- **`heartbeat_at` is what makes the lock releasable.** `finished_at` alone
  cannot distinguish a running scan from a killed one, and a crashed run would
  latch the button off forever. `isScanActive` in `web/lib/types.ts` treats a
  heartbeat older than 2 minutes as dead.
- **The board and the worker never talk directly.** Everything between them
  goes through Postgres, so the worker needs no inbound network and can be
  deployed separately (`scanner/Dockerfile`). Do not add an HTTP call between
  them to make Scan now feel faster — the poll interval is the tradeoff being
  made, and the indirection is what makes the board deployable at all.
- **A deployed worker has no `credentials.json`.** `gmail.oauth_client` reads
  `GOOGLE_CLIENT_ID`/`GOOGLE_CLIENT_SECRET` first and only falls back to the
  file, so those env vars are required anywhere the repo is not checked out.
- **The lock matters now that launchd exists.** launchd will not double-start
  its own job but cannot see a button press. Two scanners racing is the
  watermark bug. The lock is per user, and the worker adds a Postgres advisory
  lock on top — launchd's guarantee does not survive the worker moving off this
  Mac.
- **`emails_deferred` is the "not scanned yet" figure** — window total minus
  the capped slice, measured at scan time. The board cannot compute it live;
  only the scanner can ask Gmail. `fetchLastMeasuredScan` deliberately reads
  the last *completed* run with a non-null `backlog_total`, so a run that dies
  early reports a stale-but-true number instead of a confident zero.

Tests: `test_extract.py` 77 offline (`--live` adds up to 10 more, the exact
count depending on what the model returns); `test_crypto.py` 22; `test_db.py`
98; `web/test_types.mts` 28 and `web/test_crypto.mts` 21, both via `npm test`.

## Drag and drop (added 11 Aug 2026)

Dragging a card to another column re-prioritises it. `Board.tsx` is a Client
Component wrapping the four `PriorityColumn`s; `moveTaskToBucket` in
`web/app/actions.ts` does the write, through the same `applyUpdate` as every
other edit, so a drop sets `manually_edited` like any other human decision.

- **A drop cannot write `priority_bucket`** — it is generated. It writes the
  urgency/impact pair that produces the target bucket, chosen by
  `priorityForBucket` in `web/lib/types.ts`. Twelve pairs map onto four
  buckets, so the inverse keeps whichever axis is already compatible: a
  critical/low task dropped on "Do now" stays critical and gains impact.
- **The action re-reads the row** rather than trusting urgency/impact from the
  browser. Preserving the untouched axis is only meaningful against the row of
  record; the board may be a stale snapshot.
- **`useOptimistic`, not `useState`.** The action calls `revalidatePath("/")`,
  so React holds the optimistic card until the re-rendered server props arrive
  and then drops it. Local state would have to guess when to stop and would
  flicker between the two answers.
- **Native HTML5 drag, no library** — whole-card drags between four fixed
  columns, no reordering within them. Columns accept a drop only when the drag
  carries `application/x-taskflow-task` (`web/lib/dnd.ts`), so a dragged link
  or file bounces off. It does not work on touch: Shift+←/→ on a focused card
  is the keyboard route, and the detail page keeps its priority selects.
- **`web/test_types.mts` guards the inverse map** (`npm test`, 28 checks). It
  transcribes the generated column from `migrations/001_init.sql` as a forward
  oracle and sweeps all 48 bucket × pair combinations. Change a bucket rule and
  it fails until the transcription is updated too — which is the point, since
  nothing in the type system connects the two.

## Rate limiting (fixed August 2026)

Scans pace themselves at `GEMINI_REQUESTS_PER_MINUTE` (default 15) via
`taskflow/ratelimit.py`, and the SDK's retry is now enabled in `make_client`.

The original bug: `google-genai` lists 429 as retryable but resolves to
`stop_after_attempt(1)` when no `retry_options` are passed — retry was simply
never on. Backoff starts at 5s (not the SDK's 1s default) because the SDK backs
off blindly and ignores the `retryDelay` Gemini returns; 5+10+20+40 ≈ 75s is
what it takes to outlast a per-minute quota window.

Scans abort early on a per-day quota error, or after 3 consecutive per-minute
rejections — the latter means `GEMINI_REQUESTS_PER_MINUTE` is above the model's
real limit. An aborted scan leaves the watermark untouched, so the next run
re-reads the same window.

Every Gemini client needs a timeout. Without one the SDK waits forever on a
stalled request; `doctor` hung for minutes this way.

## Known issue: the "lite" models return 504s

Observed August 2026: `gemini-3.5-flash-lite` and `gemini-flash-lite-latest`
both time out server-side (`504 DEADLINE_EXCEEDED`) even on "Say OK", at a 90s
timeout. Their full-size siblings answer in seconds.

| Model | Result | Free RPM |
|---|---|---|
| `gemini-3.5-flash` | works, 3.7s | 5 |
| `gemini-flash-latest` | works, 14.3s | — |
| `gemini-3.5-flash-lite` | **504 timeout** — but see below | 15 |
| `gemini-2.5-flash` | **404, retired** | — |
| `gemini-2.0-*` | 429 exhausted | — |

**Update 11 Aug 2026:** `doctor` got a clean live response from
`gemini-3.5-flash-lite`, so it appears to have recovered. `.env` is set to it at
15 RPM. Whether that holds under a full scan is untested — no scan has completed
since. If 504s return, switch to `gemini-3.5-flash` and drop
`GEMINI_REQUESTS_PER_MINUTE` to 5 in the same edit.

The lite models are the reason to want 15 RPM, so this is a real tradeoff:
full-size works but is capped at 5/min. **Keep
`GEMINI_REQUESTS_PER_MINUTE` matched to whichever model is set** — 5 for
`gemini-3.5-flash`, 15 for a lite model if they recover.

`models.list()` reports all of these as available, including the retired ones,
so listing is not proof — `doctor` makes a real call for that reason.

## Decisions worth not relitigating

- **Gemini, not Claude.** Free tier via AI Studio key. Do not propose Claude
  models here.
- **Urgency and impact are separate columns**, combined into `priority_bucket`
  by a Postgres generated column. Lets the board re-sort without re-extracting.
  The bucket logic exists twice: `migrations/001_init.sql` is authoritative,
  `taskflow/models.py:priority_bucket` mirrors it so `--dry-run` works without
  a database. Change one, change the other — and check
  `priorityForBucket` in `web/lib/types.ts`, which is the *inverse* map that
  card drags write through.
- **Scans read the oldest end of the window first.** Gmail lists newest-first,
  but `gmail.list_message_ids` pages the whole window and returns the *oldest*
  `MAX_EMAILS_PER_SCAN` of it, chronologically. The watermark can only advance
  across a contiguous run of processed mail, so a capped batch has to sit at
  the bottom of the window and grow upward. Taking the newest N leaves an
  unprocessed hole underneath that the next watermark skips for good — that bug
  stranded 23 emails in August 2026. `pipeline._covered_through` is the other
  half: a truncated scan stores the newest *processed* message's arrival time,
  not wall-clock time. Only a complete window may claim `scan_boundary`.
- **`manually_edited`** blocks scans from overwriting human edits. Enforced in
  two places, and both are needed: the `ON CONFLICT` in `db.py:upsert_task`
  refuses to overwrite urgency/impact when it is set, and `applyUpdate` in
  `web/app/actions.ts` sets it on every write the UI makes. Check both before
  touching upsert logic.
- **Server-side only.** No browser-side Supabase client, so no publishable key
  is needed. `lib/supabase.ts` imports `server-only`, which fails the build if a
  Client Component imports it.
- **RLS on, no policies.** Anon/publishable keys read nothing; only the secret
  key (server-side) and the scanner's direct Postgres connection can.
- **Every owned row carries `user_id`**, and both unique constraints are
  scoped `UNIQUE NULLS NOT DISTINCT (user_id, ...)` (migration 002). The NULLS
  NOT DISTINCT is still load-bearing for any database that has not finished the
  005 upgrade: without it dedupe stops working entirely while user_id is NULL.
  Scoping clauses in `db.py` are written `user_id is not distinct from %s` so
  passing None means "the unowned rows" rather than matching nothing.
- **The web app scopes by hand, not by RLS.** `lib/queries.ts` and
  `app/actions.ts` filter on `user_id` explicitly because both the secret key
  and the scanner's direct connection bypass RLS. The policies in 005 are a
  second line for the day a publishable key reaches these tables — they are not
  what separates users today. Do not remove a `.eq("user_id", …)` on the
  grounds that RLS covers it.
- **`applyUpdate` reads its result back.** PostgREST does not treat an update
  matching zero rows as an error, so without the `.select()` "not your task"
  and "that worked" are the same answer.
- **Refresh tokens are encrypted app-side**, AES-256-GCM under
  `GMAIL_TOKEN_ENC_KEY`, written by TypeScript and read by Python. The two
  implementations are pinned to each other by cross-language fixtures in
  `test_crypto.py` / `test_crypto.mts` — if you change the wire format, both
  fixtures have to be regenerated by the opposite side, which is the point.
- **`provider_refresh_token` exists exactly once**, on the session Supabase
  mints in `/auth/callback`. It is not on any later session and Supabase does
  not store it. Miss it there and the only recovery is another consent round
  trip, which is why sign-in always sends `prompt=consent`.

## Email is untrusted input

Anyone can email this inbox. Enforced structurally, not by prompt wording:

- Extraction call has no tools; output is schema-constrained JSON validated by
  Pydantic.
- Suggested file paths are whitelist-checked against the repo index. Nothing
  opens or reads them.
- The web app never renders email-derived HTML. No `dangerouslySetInnerHTML`.
- `scanner/fixtures/injection.txt` is a regression fixture that tries to induce
  a fraudulent payment task and SSH key exfiltration.

Do not weaken any of these.

## Commands

```bash
cd scanner
.venv/bin/python -m taskflow doctor          # config, DB, Gemini, Gmail, ownership
.venv/bin/python -m taskflow scan --dry-run  # reads mail, writes nothing
.venv/bin/python -m taskflow worker --once   # one multi-user cycle
.venv/bin/python -m taskflow list
.venv/bin/python test_extract.py             # offline
.venv/bin/python test_crypto.py              # offline
```

```bash
cd web && npm run dev                        # localhost:3000
```

`test_db.py` needs a scratch Postgres and `TASKFLOW_TEST_DB=1`. It writes test
rows and expects an empty schema — never point it at Supabase.

## Gotchas

- Only run one dev server at a time. Two Next servers sharing `web/.next`
  corrupt each other's CSS hashes and produce 404s on `layout.css`.
- `DATABASE_URL` must be the **session pooler** (port 5432), not the transaction
  pooler (6543) which breaks psycopg3's prepared statements.
- Password special characters (`@ : / ? #`) must be percent-encoded in
  `DATABASE_URL`.
- **`GMAIL_TOKEN_ENC_KEY` must match between `scanner/.env` and
  `web/.env.local`.** The board encrypts stored refresh tokens with it and the
  worker decrypts them. A mismatch shows up as every account being flagged for
  re-consent, which looks like a Google problem and is not.
- **Sign-in fails with `Unsupported provider: provider is not enabled`** until
  Google is switched on in Supabase > Authentication > Providers. The app
  cannot catch this — `signInWithOAuth` only builds a URL, and the rejection
  comes from Supabase after the redirect.
- **The Gmail refresh token expires every 7 days** while the OAuth consent
  screen is in **Testing** publishing status. Scans then fail with
  `invalid_grant: Token has been expired or revoked` — policy for unverified
  apps, not a bug. `auth --force` buys another 7 days; publishing the app (not
  the same as verification) stops the clock. This is the single thing most
  likely to break the scheduled scan. See Scheduling in the README.
- `token.json`'s mtime is the last *refresh*, not when the grant was issued, so
  it is not a usable age for the token.
- launchd reads the plist once at load. After editing it, `bootout` then
  `bootstrap` — a plain `kickstart` reruns the old definition.
- Without `PYTHONUNBUFFERED=1` in the plist, Python block-buffers stdout to the
  log file and a running scan looks hung — the log stays empty until it exits.
