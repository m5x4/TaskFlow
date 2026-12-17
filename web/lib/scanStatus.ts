import type { ScanRun } from "./types";

/** Heartbeats and in-flight positions do not mean task data has been saved. */
export function scanBoardVersion(run: ScanRun | null): string {
  return run ? JSON.stringify([run.id, run.emails_seen, run.finished_at]) : "none";
}

export function inboxStatusText(
  run: ScanRun | null,
  backlog: number,
  upToDateAt: string | null,
  paused: boolean,
): string {
  if (paused) return "Add a sender to start scanning";
  const prefix = run?.error
    ? "Last scan failed. "
    : run && !run.finished_at
      ? "Last scan did not finish. "
      : "";
  const pending = backlog > 0
    ? `${backlog} email${backlog === 1 ? "" : "s"} not scanned yet. `
    : "";
  const time = upToDateAt ? new Date(upToDateAt) : null;
  if (!time || !Number.isFinite(time.getTime())) {
    return `${prefix}${pending}No successful full scan yet.`;
  }
  const formatted = new Intl.DateTimeFormat("en-GB", {
    timeZone: "Asia/Singapore",
    day: "2-digit", month: "short", year: "numeric",
    hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
  }).format(time);
  return `${prefix}${pending}Inbox up to date as of: ${formatted} SGT`;
}
