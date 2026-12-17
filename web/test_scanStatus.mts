import assert from "node:assert/strict";
import { inboxStatusText, scanBoardVersion } from "./lib/scanStatus.ts";
import type { ScanRun } from "./lib/types.ts";

const complete: ScanRun = {
  id: "test", user_id: "owner", scan_kind: "normal",
  started_at: "2026-12-16T13:00:00Z", finished_at: "2026-12-16T13:15:00Z",
  error: null, emails_seen: 10, tasks_created: 2,
  progress_current: 10, progress_total: 10, progress_subject: null,
  heartbeat_at: "2026-12-16T13:15:00Z", backlog_total: 10, emails_deferred: 0,
};
const coverage = "2026-12-16T13:00:00Z";
const expected = "Inbox up to date as of: 16 Dec 2026, 21:00:00 SGT";
assert.equal(inboxStatusText(complete, 0, coverage, false), expected);
assert.equal(inboxStatusText({ ...complete, error: "API failure" }, 0, coverage, false), `Last scan failed. ${expected}`);
assert.equal(inboxStatusText({ ...complete, error: "API failure" }, 0, null, false), "Last scan failed. No successful full scan yet.");
assert.equal(inboxStatusText(null, 0, null, false), "No successful full scan yet.");
assert.equal(inboxStatusText(complete, 12, coverage, false), `12 emails not scanned yet. ${expected}`);
assert.equal(inboxStatusText({ ...complete, finished_at: null }, 0, coverage, false), `Last scan did not finish. ${expected}`);
assert.equal(inboxStatusText({ ...complete, scan_kind: "backfill" }, 0, null, false), "No successful full scan yet.");
assert.equal(inboxStatusText(complete, 0, "invalid", false), "No successful full scan yet.");
assert.equal(inboxStatusText(complete, 0, coverage, true), "Add a sender to start scanning");
console.log("Inbox scan status checks passed");

const running = { ...complete, finished_at: null, emails_seen: 0, progress_current: 0 };
assert.equal(scanBoardVersion(null), scanBoardVersion(null));
assert.equal(scanBoardVersion(running), scanBoardVersion({ ...running, progress_current: 1, heartbeat_at: "2026-12-16T13:00:02Z" }));
assert.notEqual(scanBoardVersion(running), scanBoardVersion({ ...running, emails_seen: 1 }));
assert.notEqual(scanBoardVersion({ ...running, emails_seen: 1 }), scanBoardVersion({ ...running, emails_seen: 2 }));
assert.notEqual(scanBoardVersion(running), scanBoardVersion({ ...running, finished_at: complete.finished_at }));
assert.notEqual(scanBoardVersion(running), scanBoardVersion({ ...running, id: "next-run" }));
assert.equal(scanBoardVersion({ ...running, emails_seen: 2 }), scanBoardVersion({ ...running, emails_seen: 2 }));
console.log("Live board refresh signal checks passed");
