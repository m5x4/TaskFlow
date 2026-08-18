"""Encryption for stored Google refresh tokens.

A refresh token is standing read access to someone's mailbox and it does not
expire on its own, so it is never written to the database in the clear. The key
lives in the environment (`GMAIL_TOKEN_ENC_KEY`), which means a database dump —
a backup, a leaked connection string, a support session in the Supabase table
editor — is not enough to read anyone's mail.

The web sign-in callback encrypts (see `web/lib/tokenCrypto.ts`) and this module
decrypts, so the two must agree exactly. They are pinned to each other by
cross-language fixtures in `test_crypto.py` and `web/test_crypto.mts`: each side
decrypts a constant produced by the other.

Format
------

    v1:<base64 nonce>.<base64 ciphertext||tag>

AES-256-GCM, 12-byte nonce, 16-byte tag. GCM is authenticated, so tampering with
a stored value fails loudly instead of yielding garbage that gets sent to Google
as a token. The `v1:` prefix is what makes a future key rotation legible: a
second format can be added without having to guess which scheme produced a row.
"""

from __future__ import annotations

import base64
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .config import ConfigError

VERSION = "v1"
KEY_BYTES = 32  # AES-256
NONCE_BYTES = 12  # GCM standard; 96 bits is what the mode is defined for


class TokenCryptoError(RuntimeError):
    """Raised when a stored token cannot be decrypted."""


def load_key(key_b64: str) -> bytes:
    """Decode and validate the base64 key from the environment.

    Raises ConfigError rather than TokenCryptoError: a bad key is a deployment
    mistake affecting every user, not one unreadable row.
    """
    raw = (key_b64 or "").strip()
    if not raw:
        raise ConfigError(
            "GMAIL_TOKEN_ENC_KEY is not set. It encrypts stored Gmail refresh "
            "tokens and must match the value the web app uses.\n\n"
            "Generate one with:\n"
            "    openssl rand -base64 32"
        )

    try:
        key = base64.b64decode(raw, validate=True)
    except (ValueError, base64.binascii.Error) as exc:
        raise ConfigError(
            f"GMAIL_TOKEN_ENC_KEY is not valid base64: {exc}"
        ) from exc

    if len(key) != KEY_BYTES:
        raise ConfigError(
            f"GMAIL_TOKEN_ENC_KEY must decode to {KEY_BYTES} bytes for AES-256, "
            f"got {len(key)}. Generate one with: openssl rand -base64 32"
        )
    return key


def encrypt_token(plaintext: str, key_b64: str) -> str:
    """Encrypt a refresh token for storage.

    The scanner only decrypts in normal operation — the web callback is what
    writes. This exists for tests, for the backfill path, and so a token can be
    seeded from the CLI without going through a browser.
    """
    key = load_key(key_b64)
    nonce = os.urandom(NONCE_BYTES)
    sealed = AESGCM(key).encrypt(nonce, plaintext.encode("utf-8"), None)
    return f"{VERSION}:{_b64(nonce)}.{_b64(sealed)}"


def decrypt_token(payload: str, key_b64: str) -> str:
    """Recover a refresh token written by either side.

    Every failure mode lands on TokenCryptoError so a single unreadable row can
    be caught per user by the worker and turned into a reconnect prompt, rather
    than taking down a cycle that would have served everyone else.
    """
    key = load_key(key_b64)
    raw = (payload or "").strip()

    version, _, body = raw.partition(":")
    if not body:
        raise TokenCryptoError(
            "Stored token is not in the expected 'v1:<nonce>.<ciphertext>' form."
        )
    if version != VERSION:
        raise TokenCryptoError(
            f"Stored token has unknown format version {version!r}; "
            f"this build understands {VERSION!r}."
        )

    nonce_b64, sep, sealed_b64 = body.partition(".")
    if not sep or not nonce_b64 or not sealed_b64:
        raise TokenCryptoError(
            "Stored token is missing its nonce or ciphertext separator."
        )

    try:
        nonce = base64.b64decode(nonce_b64, validate=True)
        sealed = base64.b64decode(sealed_b64, validate=True)
    except (ValueError, base64.binascii.Error) as exc:
        raise TokenCryptoError(f"Stored token is not valid base64: {exc}") from exc

    if len(nonce) != NONCE_BYTES:
        raise TokenCryptoError(
            f"Stored token nonce is {len(nonce)} bytes, expected {NONCE_BYTES}."
        )

    try:
        return AESGCM(key).decrypt(nonce, sealed, None).decode("utf-8")
    except InvalidTag as exc:
        # Either the wrong key or a modified value — GCM cannot tell you which,
        # and the distinction does not change what to do about it.
        raise TokenCryptoError(
            "Stored token failed authentication. The encryption key does not "
            "match the one that wrote this row, or the value was altered."
        ) from exc
    except UnicodeDecodeError as exc:
        raise TokenCryptoError("Decrypted token is not valid UTF-8.") from exc


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")
