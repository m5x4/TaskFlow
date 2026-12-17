import { NextResponse, type NextRequest } from "next/server";

import { fetchGmailAccount, persistProviderToken } from "@/lib/accounts";
import { createAuthClient, safeNext } from "@/lib/auth";
import { verifyGmailGrant } from "@/lib/gmailGrant";

/**
 * Where Google sends the user back.
 *
 * This route is the only moment a Gmail refresh token exists anywhere in this
 * app. Supabase returns `provider_refresh_token` on the session it mints from
 * the authorization code and then forgets it — it is not stored, and it is not
 * on any later session. Miss it here and the only way to get another is to send
 * the user back through consent.
 *
 * So the order matters: exchange the code, take the token, store it encrypted,
 * and only then let the user through to the board.
 */
export async function GET(request: NextRequest) {
  const { searchParams, origin } = request.nextUrl;

  const code = searchParams.get("code");
  // Path only. This value came back through Google, so a redirect built from it
  // must not be able to leave this origin.
  const next = safeNext(searchParams.get("next"));

  // Google reports a refused or failed consent here rather than by not calling.
  const oauthError = searchParams.get("error_description") ?? searchParams.get("error");
  if (oauthError) {
    return NextResponse.redirect(
      `${origin}/login?error=${encodeURIComponent(oauthError)}`,
    );
  }

  if (!code) {
    return NextResponse.redirect(
      `${origin}/login?error=${encodeURIComponent("No authorization code was returned.")}`,
    );
  }

  const supabase = await createAuthClient();
  const { data, error } = await supabase.auth.exchangeCodeForSession(code);

  if (error || !data.session?.user) {
    const reason = error?.message ?? "Could not complete sign-in.";
    return NextResponse.redirect(
      `${origin}/login?error=${encodeURIComponent(reason)}`,
    );
  }

  const { user, provider_refresh_token: refreshToken } = data.session;
  const email = user.email ?? "";

  if (refreshToken) {
    try {
      // Google can issue a sign-in token even when the Gmail checkbox was
      // declined. Do not replace a working grant with that limited token.
      await verifyGmailGrant(data.session.provider_token);
      await persistProviderToken(user.id, email, refreshToken);
    } catch (cause) {
      // Signed in but the token did not stick — a missing or wrong
      // GMAIL_TOKEN_ENC_KEY, most likely. Say so instead of dropping the user
      // on a board that will never fill up.
      const reason = cause instanceof Error ? cause.message : String(cause);
      return NextResponse.redirect(
        `${origin}/connect?error=${encodeURIComponent(reason)}`,
      );
    }
    return NextResponse.redirect(`${origin}${next}`);
  }

  // No refresh token in the response. Expected when Google reused an existing
  // grant instead of prompting — harmless if a token is already stored, and the
  // whole problem if not.
  const existing = await fetchGmailAccount(user.id);
  if (existing && !existing.needs_reconsent) {
    return NextResponse.redirect(`${origin}${next}`);
  }

  return NextResponse.redirect(`${origin}/connect`);
}
