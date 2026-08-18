import { createCipheriv, createDecipheriv, randomBytes } from "node:crypto";

/**
 * Encryption for stored Google refresh tokens.
 *
 * The sign-in callback is the only place a provider refresh token ever exists
 * in this app, and it must not be written to the database in the clear: a
 * refresh token is standing read access to a mailbox and does not expire on its
 * own. The key lives in the environment (GMAIL_TOKEN_ENC_KEY), so a database
 * dump is not enough to use one.
 *
 * The scanner decrypts these (scanner/taskflow/token_crypto.py), so the two
 * implementations must agree exactly. They are pinned to each other by
 * cross-language fixtures: test_crypto.mts decrypts a constant produced by
 * Python, and the Python suite decrypts one produced here.
 *
 * Format: `v1:<base64 nonce>.<base64 ciphertext||tag>` — AES-256-GCM, 12-byte
 * nonce, 16-byte tag appended to the ciphertext (which is how the Python side
 * expects it, and what its AESGCM returns). The `v1:` prefix is what lets a
 * later key rotation be told apart from this format instead of guessed at.
 *
 * Deliberately no `server-only` import, unlike lib/supabase.ts: test_crypto.mts
 * runs this under plain node, where that package does not resolve. The
 * `node:crypto` import is the guard that matters anyway — a Client Component
 * pulling this in fails to bundle, because the `node:` prefix is not polyfilled
 * for the browser.
 */

const VERSION = "v1";
const KEY_BYTES = 32; // AES-256
const NONCE_BYTES = 12; // GCM standard
const TAG_BYTES = 16;

/** True when the encryption key is configured, for setup-notice style guards. */
export const hasEncryptionKey = Boolean(process.env.GMAIL_TOKEN_ENC_KEY?.trim());

export function loadKey(keyB64?: string): Buffer {
  const raw = (keyB64 ?? process.env.GMAIL_TOKEN_ENC_KEY ?? "").trim();
  if (!raw) {
    throw new Error(
      "GMAIL_TOKEN_ENC_KEY is not set. It encrypts stored Gmail refresh " +
        "tokens and must match the value the scanner uses. " +
        "Generate one with: openssl rand -base64 32",
    );
  }

  const key = Buffer.from(raw, "base64");
  if (key.length !== KEY_BYTES) {
    // Buffer.from is lenient about malformed base64 — it returns a short buffer
    // rather than throwing — so the length check is the real validation.
    throw new Error(
      `GMAIL_TOKEN_ENC_KEY must decode to ${KEY_BYTES} bytes for AES-256, got ` +
        `${key.length}. Generate one with: openssl rand -base64 32`,
    );
  }
  return key;
}

export function encryptToken(plaintext: string, keyB64?: string): string {
  const key = loadKey(keyB64);
  const nonce = randomBytes(NONCE_BYTES);
  const cipher = createCipheriv("aes-256-gcm", key, nonce);

  const ciphertext = Buffer.concat([
    cipher.update(plaintext, "utf8"),
    cipher.final(),
  ]);
  // Python's AESGCM returns ciphertext||tag as one blob; node keeps the tag
  // separate, so append it here to produce the same bytes.
  const sealed = Buffer.concat([ciphertext, cipher.getAuthTag()]);

  return `${VERSION}:${nonce.toString("base64")}.${sealed.toString("base64")}`;
}

export function decryptToken(payload: string, keyB64?: string): string {
  const key = loadKey(keyB64);
  const raw = (payload ?? "").trim();

  const colon = raw.indexOf(":");
  if (colon === -1) {
    throw new Error(
      "Stored token is not in the expected 'v1:<nonce>.<ciphertext>' form.",
    );
  }

  const version = raw.slice(0, colon);
  if (version !== VERSION) {
    throw new Error(
      `Stored token has unknown format version '${version}'; this build ` +
        `understands '${VERSION}'.`,
    );
  }

  const body = raw.slice(colon + 1);
  const dot = body.indexOf(".");
  if (dot === -1) {
    throw new Error("Stored token is missing its nonce or ciphertext separator.");
  }

  const nonce = Buffer.from(body.slice(0, dot), "base64");
  const sealed = Buffer.from(body.slice(dot + 1), "base64");

  if (nonce.length !== NONCE_BYTES) {
    throw new Error(
      `Stored token nonce is ${nonce.length} bytes, expected ${NONCE_BYTES}.`,
    );
  }
  // Exactly TAG_BYTES is legal: it is the empty string sealed. Rejecting that
  // case would put this side out of step with the Python decoder, which accepts
  // it — the kind of drift the cross-language fixtures exist to catch.
  if (sealed.length < TAG_BYTES) {
    throw new Error("Stored token ciphertext is too short to contain a tag.");
  }

  const ciphertext = sealed.subarray(0, sealed.length - TAG_BYTES);
  const tag = sealed.subarray(sealed.length - TAG_BYTES);

  const decipher = createDecipheriv("aes-256-gcm", key, nonce);
  decipher.setAuthTag(tag);

  try {
    return Buffer.concat([
      decipher.update(ciphertext),
      decipher.final(),
    ]).toString("utf8");
  } catch {
    // Wrong key or altered value — GCM cannot distinguish the two, and the
    // distinction would not change what to do about it.
    throw new Error(
      "Stored token failed authentication. The encryption key does not match " +
        "the one that wrote this row, or the value was altered.",
    );
  }
}
