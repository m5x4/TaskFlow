import assert from "node:assert/strict";
import { verifyGmailGrant } from "./lib/gmailGrant.ts";

const originalFetch = globalThis.fetch;
try {
  await assert.rejects(verifyGmailGrant(null), /did not return an access token/);
  globalThis.fetch = async () => new Response(JSON.stringify({ emailAddress: "test@example.com" }));
  await verifyGmailGrant("dummy");

  for (const error of [
    { errors: [{ reason: "insufficientPermissions" }] },
    { details: [{ reason: "ACCESS_TOKEN_SCOPE_INSUFFICIENT" }] },
  ]) {
    globalThis.fetch = async () => new Response(JSON.stringify({ error }), { status: 403 });
    await assert.rejects(verifyGmailGrant("dummy"), /Gmail access was not granted/);
  }
  globalThis.fetch = async () => new Response("Service unavailable", { status: 503 });
  await assert.rejects(verifyGmailGrant("dummy"), /HTTP 503/);
  globalThis.fetch = async () => new Response(JSON.stringify({ error: {
    errors: [{ reason: "accessNotConfigured" }],
  } }), { status: 403 });
  await assert.rejects(verifyGmailGrant("dummy"), /Could not verify Gmail access/);
  console.log("Gmail grant checks passed");
} finally {
  globalThis.fetch = originalFetch;
}
