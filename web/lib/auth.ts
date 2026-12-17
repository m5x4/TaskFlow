import "server-only";

import { createServerClient } from "@supabase/ssr";
import { cookies } from "next/headers";
import { redirect } from "next/navigation";

/**
 * Sign-in and sessions.
 *
 * There are two Supabase clients in this app and they do different jobs. This
 * one holds the user's session in cookies and is built on the *publishable*
 * key, so it can only ever act as the signed-in person. It is used to find out
 * who that is and nothing else.
 *
 * Reading and writing task data stays on the secret-key client in
 * `lib/supabase.ts`, which bypasses row level security, with an explicit
 * `.eq("user_id", …)` on every query. That is deliberate rather than lazy: the
 * scanner reaches the same tables over a direct Postgres connection and bypasses
 * RLS too, so application-level scoping has to be correct regardless. Migration
 * 005 adds the policies underneath as a second line of defence, not the first.
 *
 * Google is the only provider, because the account someone signs in with is the
 * mailbox that gets scanned — a separate login identity would just be a second
 * thing to keep in sync with the Gmail grant.
 */

/*
 * Neither name is prefixed with NEXT_PUBLIC_, and that is not an oversight.
 * Every call into Supabase Auth in this app happens on the server — the
 * middleware, this module, the sign-in action, the callback route. No Client
 * Component ever holds a Supabase client, so there is nothing for Next.js to
 * inline into the browser bundle and no reason to ask for it.
 *
 * The NEXT_PUBLIC_ spellings are accepted as a fallback because that is what
 * most Supabase guides tell you to set, and a key that works but is ignored is
 * a miserable thing to debug.
 */
const url = process.env.SUPABASE_URL ?? process.env.NEXT_PUBLIC_SUPABASE_URL;
const publishableKey =
  process.env.SUPABASE_PUBLISHABLE_KEY ??
  process.env.NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY ??
  process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY;

/**
 * Whether sign-in can work at all.
 *
 * Checked before anything calls into Supabase Auth so a half-configured install
 * shows a setup notice instead of a stack trace — and so `next build` succeeds
 * in CI, where none of these variables exist.
 */
export const isAuthConfigured = Boolean(url && publishableKey);

/** The Gmail scope, requested alongside sign-in. See app/login/actions.ts. */
export const GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.readonly";

export type SessionUser = { id: string; email: string };

/**
 * Reduce a "where was I going" value to a same-origin path.
 *
 * This travels through a query string and a round trip via Google before being
 * handed to a redirect, so it is attacker-controlled by the time it comes back.
 * Anything that is not a plain absolute path becomes "/" — including protocol
 * relative "//host", which a naive `startsWith("/")` would wave through and
 * which browsers resolve as an absolute URL to another origin.
 */
export function safeNext(value: string | null | undefined): string {
  const raw = String(value ?? "");
  return raw.startsWith("/") && !raw.startsWith("//") ? raw : "/";
}

export async function createAuthClient() {
  if (!url || !publishableKey) {
    throw new Error(
      "Supabase Auth is not configured. Set SUPABASE_URL and " +
        "SUPABASE_PUBLISHABLE_KEY in web/.env.local.",
    );
  }

  const store = await cookies();

  return createServerClient(url, publishableKey, {
    cookies: {
      getAll() {
        return store.getAll();
      },
      setAll(list) {
        try {
          for (const { name, value, options } of list) {
            store.set(name, value, options);
          }
        } catch {
          // Server Components cannot set cookies. That is expected here: the
          // middleware refreshes the session on every request, so a token that
          // rotates mid-render has already been persisted by the time this
          // throws, and swallowing it is the documented @supabase/ssr pattern.
        }
      },
    },
  });
}

/**
 * The signed-in user, or null.
 *
 * `getUser()` rather than `getSession()` on purpose: getSession trusts whatever
 * is in the cookie, while getUser revalidates it against Supabase. Everything
 * downstream scopes database rows by this id, so it has to be a verified claim
 * rather than a decoded one.
 */
export async function getUser(): Promise<SessionUser | null> {
  if (!isAuthConfigured) return null;

  const supabase = await createAuthClient();
  const { data, error } = await supabase.auth.getUser();
  if (error || !data.user) return null;

  return { id: data.user.id, email: data.user.email ?? "" };
}

/**
 * The signed-in user, or a redirect to sign-in.
 *
 * Every page and Server Action starts here. The middleware already turns away
 * unauthenticated requests, but it must not be the only check: middleware runs
 * on routes it is configured to match, and a Server Action is reachable by
 * anyone who can construct the request. This is the check that actually holds.
 */
export async function requireUser(): Promise<SessionUser> {
  const user = await getUser();
  if (!user) redirect("/login");
  return user;
}
