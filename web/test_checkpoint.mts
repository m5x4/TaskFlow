import assert from "node:assert/strict";
import { checkpointInputValue, parseCheckpointInput } from "./lib/checkpoint.ts";

const now = Date.parse("2026-12-16T16:00:00Z");
assert.equal(checkpointInputValue("2026-12-16T13:14:15Z"), "2026-12-16T21:14:15");
assert.equal(parseCheckpointInput("2026-12-16T21:14:15", now), "2026-12-16T13:14:15.000Z");
assert.equal(parseCheckpointInput("2026-12-16T21:14", now), "2026-12-16T13:14:00.000Z");
assert.equal(parseCheckpointInput("2024-02-29T09:00:00", now), "2024-02-29T01:00:00.000Z");
assert.equal(checkpointInputValue(null), "");
assert.equal(checkpointInputValue("invalid"), "");
for (const invalid of ["", "2026-02-30T12:00", "2026-13-01T12:00", "2026-12-16T25:00", "2026-12-16", "2026-12-16T12:00Z", "1960-01-01T00:00"]) {
  assert.throws(() => parseCheckpointInput(invalid, now));
}
assert.throws(() => parseCheckpointInput("2026-12-18T12:00", now), /future/);
console.log("Scan checkpoint date checks passed");
