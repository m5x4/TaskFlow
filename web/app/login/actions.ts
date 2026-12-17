"use server";

import { headers } from "next/headers";
import { redirect } from "next/navigation";

import { GMAIL_SCOPE, createAuthClient, safeNext } from "@/lib/auth";

/**
 * Starting a Google sign-in.
 *
 * Two things are being asked for at once: an identity to sign in with, and
 * read-only access to that account's Gmail. They are the same grant because
 * they are the same account — the mailbox scanned is the one signed in with.
 *
 * `access_type=offline` with `prompt=consent` is what makes a refresh token come
 * back. Google issues one only on an explicit consent, and returns it exactly
 * once, in the callback — never on a later sign-in that silently reuses an
 * existing grant. Forcing the consent screen every time is the cost of always
 * having a usable token to store, and it is why a returning user still sees the
 * Google prompt.
 */
export async function signInWithGoogle(formData: FormData) {
  const supabase = await createAuthClient();

  // Re-checked here rather than trusted from the form: the hidden field is as
  // editable as anything else the browser sends.
  const next = safeNext(String(formData.get("next") ?? ""));

  const origin = (await headers()).get("origin") ?? "";
  const callback = new URL("/auth/callback", origin);
  callback.searchParams.set("next", next);

  const { data, error } = await supabase.auth.signInWithOAuth({
    provider: "google",
    options: {
      redirectTo: callback.toString(),
      scopes: GMAIL_SCOPE,
      queryParams: { access_type: "offline", prompt: "consent" },
    },
  });

  if (error || !data.url) {
    const reason = error?.message ?? "Google sign-in could not be started.";
    redirect(`/login?error=${encodeURIComponent(reason)}`);
  }

  redirect(data.url);
}
