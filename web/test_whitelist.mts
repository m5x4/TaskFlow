import assert from "node:assert/strict";
import { parseSenderAddresses } from "./lib/whitelist.ts";

assert.deepEqual(parseSenderAddresses(" CLIENT@example.com, client@example.com;\nteam+work@example.org "), ["client@example.com", "team+work@example.org"]);
for (const input of ["", "*", "@example.com", "example.com", "a@example.com OR from:evil", "Name <a@example.com>", "a@example.com\"}", "a@-example.com", "a@example..com"]) {
  assert.throws(() => parseSenderAddresses(input));
}
assert.equal(parseSenderAddresses(Array.from({ length: 100 }, (_, i) => `sender${i}@example.com`).join(",")).length, 100);
assert.throws(() => parseSenderAddresses(Array.from({ length: 101 }, (_, i) => `sender${i}@example.com`).join(",")));
console.log("Whitelist validation checks passed");
