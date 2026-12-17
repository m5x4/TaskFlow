"use client";

import { useCallback, useEffect, useRef, useState, useTransition } from "react";

import { getScanStatus, refreshBoard, startScan } from "@/app/actions";
import { isScanActive, type ScanRun } from "@/lib/types";
import { inboxStatusText, scanBoardVersion } from "@/lib/scanStatus";
import { ScanCheckpoint } from "./ScanCheckpoint";

/*
 * A scan takes minutes: the request that starts one cannot
 * wait for it, so progress has to be pulled rather than rendered once. Polling
 * goes back through Server Actions because lib/supabase.ts imports `server-only`
 * — the secret key never reaches the browser.
 */

/** Poll cadence while a scan runs. Pacing is 12/min, so this is ample. */
const POLL_MS = 2000;

/**
 * Faster while waiting for a queued scan to appear, so the handover from the
 * optimistic state to the real row is not visibly laggy.
 */
const STARTING_POLL_MS = 750;

/**
 * How long to wait for a queued scan to become a run row.
 *
 * The worker polls on WORKER_POLL_SECONDS (15 by default), then has to refresh
 * the Gmail token and list the window before it touches scan_runs. So the floor
 * is one poll interval plus startup, and this leaves room for several: timing
 * out sooner would blame the app for a worker that was merely about to get
 * there.
 */
const START_TIMEOUT_MS = 90_000;

function percentOf(run: ScanRun): number {
  if (run.progress_total <= 0) return 0;
  return Math.min(
    100,
    Math.round((run.progress_current / run.progress_total) * 100),
  );
}

/**
 * Time left, derived from pacing alone.
 *
 * The scanner spaces calls at GEMINI_REQUESTS_PER_MINUTE, so the remaining work
 * has a knowable floor without measuring throughput. It reads low while a
 * request is retrying with backoff — the honest direction to be wrong, since
 * finishing early beats promising a time already missed.
 */
function etaLabel(run: ScanRun, perMinute = 12): string | null {
  const left = run.progress_total - run.progress_current;
  if (left <= 0) return null;
  const seconds = Math.round(left * (60 / perMinute));
  return seconds < 60 ? `~${seconds}s left` : `~${Math.round(seconds / 60)} min left`;
}

export function ScanPanel({
  initial,
  initialBacklog,
  initialUpToDateAt,
  initialCheckpointAt,
  checkpointEnabled,
  paused = false,
}: {
  initial: ScanRun | null;
  initialBacklog: number;
  initialUpToDateAt: string | null;
  initialCheckpointAt: string | null;
  checkpointEnabled: boolean;
  paused?: boolean;
}) {
  const [run, setRun] = useState<ScanRun | null>(initial);
  const [active, setActive] = useState(() => isScanActive(initial));
  const [starting, setStarting] = useState(false);
  const [backlog, setBacklog] = useState(initialBacklog);
  const [upToDateAt, setUpToDateAt] = useState(initialUpToDateAt);
  const [checkpointAt, setCheckpointAt] = useState(initialCheckpointAt);
  const [error, setError] = useState<string | null>(null);
  const [pending, startTransition] = useTransition();

  const lastBoardVersion = useRef(scanBoardVersion(initial));
  const polling = useRef(false);

  /*
   * Handover from the queued request to its database row.
   *
   * A scan is not visible the instant it is asked for: the worker has to poll,
   * refresh the Gmail token and list the window before inserting into
   * scan_runs — and it may be on another machine entirely. Polling
   * during that gap returns the *previous* run, so trusting it would report
   * "idle" for a scan that is very much alive.
   *
   * The row is recognised by id rather than by comparing timestamps: started_at
   * comes from Postgres and any deadline would come from the browser, and those
   * two clocks have no reason to agree.
   */
  const priorRunId = useRef<string | null>(null);
  const startedAt = useRef<number | null>(null);

  const poll = useCallback(async () => {
    // A slow response or board refresh must not overlap the next interval.
    if (polling.current) return;
    polling.current = true;
    try {
      const { run: next, active: liveActive, upToDateAt: coverage, checkpointAt: checkpoint } = await getScanStatus();
      setRun(next);
      setUpToDateAt(coverage);
      setCheckpointAt(checkpoint);

      let busy = liveActive;

      if (startedAt.current !== null) {
        const appeared = next !== null && next.id !== priorRunId.current;

        if (appeared) {
          // The real row is here — stop guessing and follow it, including the
          // case where a one-email scan already finished between two polls.
          startedAt.current = null;
          setStarting(false);
        } else if (Date.now() - startedAt.current > START_TIMEOUT_MS) {
          startedAt.current = null;
          setStarting(false);
          // The request is queued, not spawned, so the overwhelmingly likely
          // cause is that nothing is polling for it. A worker that is running
          // but broken reports itself through scan_runs.error instead.
          setError(
            "The scan was queued but nothing picked it up. Check that " +
              "`python -m taskflow worker` is running.",
          );
          busy = false;
        } else {
          busy = true; // still booting; hold the optimistic state
        }
      }

      setActive(busy);

      // Only a completed run has measured the backlog. Reading it from one
      // still in flight would show the figure from before it started work.
      if (next?.finished_at && next.backlog_total !== null) {
        setBacklog(next.emails_deferred);
      }

      // The scanner commits this counter with each email's tasks. Refresh on
      // saved work, plus completion, instead of waiting for the whole batch.
      const version = scanBoardVersion(next);
      if (version !== lastBoardVersion.current) {
        await refreshBoard();
        lastBoardVersion.current = version;
      }
    } catch {
      // A dropped poll is not worth surfacing: the next is seconds away, and
      // the scan is unaffected by the board losing contact.
    } finally {
      polling.current = false;
    }
  }, []);

  useEffect(() => {
    // Sender additions can queue work without pressing Scan now. Notice those
    // runs too, then switch to the usual live progress cadence.
    if (paused && !active && !starting) return;
    const id = setInterval(poll, starting ? STARTING_POLL_MS : active ? POLL_MS : 15000);
    return () => clearInterval(id);
  }, [active, starting, paused, poll]);

  function onScan() {
    setError(null);
    startTransition(async () => {
      const result = await startScan();
      if (!result.started) {
        setError(result.reason);
        return;
      }
      // Optimistic until the row shows up. Deliberately no immediate poll —
      // it would read the previous run and cancel this the tick after setting
      // it, which is exactly how the first version of this failed.
      priorRunId.current = run?.id ?? null;
      startedAt.current = Date.now();
      setStarting(true);
      setActive(true);
    });
  }

  const percent = run ? percentOf(run) : 0;
  const label =
    pending || starting ? "Starting…" : active ? "Scanning…" : "Scan now";

  // While starting, `run` is still the previous run — drawing the bar from it
  // would flash the last scan's progress, typically a full one.
  const following = active && !starting && run !== null;

  /*
   * A scan with nothing to do still opens a run row, so `following` alone would
   * render "0 / 0" behind a bar pinned at zero for the few seconds it takes to
   * list an empty window. Common in normal use — most scans find no new mail.
   */
  const hasWork = following && (run?.progress_total ?? 0) > 0;
  const checkingOnly = following && !hasWork;

  return (
    <div className="panel p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={onScan}
            disabled={active || pending || paused}
            aria-busy={active || pending}
            className="btn disabled:cursor-not-allowed disabled:opacity-60"
          >
            {label}
          </button>

          {!active && !starting && (
            <span className="muted text-xs">
              {inboxStatusText(run, backlog, upToDateAt, paused)}
            </span>
          )}

          {checkingOnly && (
            <span className="muted text-xs">Checking approved senders…</span>
          )}
          {following && run?.scan_kind === "backfill" && <span className="muted text-xs">Scanning past 3 days</span>}
        </div>

        {hasWork && run && (
          <span className="muted text-xs tabular-nums">
            {run.progress_current} / {run.progress_total}
            {etaLabel(run) ? ` · ${etaLabel(run)}` : ""}
          </span>
        )}
      </div>

      {hasWork && run && (
        <div className="mt-2.5">
          <div
            role="progressbar"
            aria-valuenow={percent}
            aria-valuemin={0}
            aria-valuemax={100}
            aria-label="Scan progress"
            className="h-1.5 w-full overflow-hidden rounded-full bg-[#e3e6ea] dark:bg-[#262c36]"
          >
            <div
              className="h-full rounded-full bg-[#2f6fed] transition-[width] duration-500"
              style={{ width: `${percent}%` }}
            />
          </div>
          {run.progress_subject && (
            <p className="muted mt-1.5 truncate text-xs">
              {run.progress_subject}
            </p>
          )}
        </div>
      )}

      <ScanCheckpoint checkpointAt={checkpointAt} enabled={checkpointEnabled} onSaved={setCheckpointAt} />

      {error && (
        <p className="mt-2 text-xs text-[#b91c1c] dark:text-[#f87171]">{error}</p>
      )}
    </div>
  );
}
