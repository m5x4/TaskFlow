import { createServerClient } from "@supabase/ssr";
import { NextResponse, type NextRequest } from "next/server";

/**
 * Session refresh and the front door.
 *
 * Two jobs, and the first is the one that is easy to miss: Supabase access
 * tokens are short-lived, and only a response can carry the rotated cookie back
 * to the browser. Server Components cannot set cookies, so without this
 * middleware a session would quietly expire mid-visit and the board would start
 * redirecting to sign-in for no reason the user can see.
 *
 * The second is turning away unauthenticated requests. That is a convenience,
 * not the security boundary — `requireUser()` in lib/auth.ts is, because it runs
 * inside every page and Server Action rather than only on matched routes.
 */

// Unprefixed: this runs on the server, so the publishable key never needs to
// reach a browser bundle. See the note in lib/auth.ts.
const url = process.env.SUPABASE_URL ?? process.env.NEXT_PUBLIC_SUPABASE_URL;
const publishableKey =
  process.env.SUPABASE_PUBLISHABLE_KEY ??
  process.env.NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY ??
  process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY;

/** Reachable without a session. Everything else needs one. */
const PUBLIC_PATHS = ["/login", "/auth", "/connect"];

export async function middleware(request: NextRequest) {
  // No auth configured — during `next build` in CI, or a fresh checkout that
  // has not been set up yet. Let the request through so the pages can render
  // their own setup notice instead of bouncing to a sign-in that cannot work.
  if (!url || !publishableKey) return NextResponse.next();

  let response = NextResponse.next({ request });

  const supabase = createServerClient(url, publishableKey, {
    cookies: {
      getAll() {
        return request.cookies.getAll();
      },
      setAll(list) {
        // Written to both: the request so this render sees the fresh token, and
        // the response so the browser keeps it for the next one.
        for (const { name, value } of list) {
          request.cookies.set(name, value);
        }
        response = NextResponse.next({ request });
        for (const { name, value, options } of list) {
          response.cookies.set(name, value, options);
        }
      },
    },
  });

  // Refreshes the token as a side effect. Do not remove even though the result
  // is only used for the redirect below.
  const {
    data: { user },
  } = await supabase.auth.getUser();

  const { pathname } = request.nextUrl;
  const isPublic = PUBLIC_PATHS.some(
    (p) => pathname === p || pathname.startsWith(`${p}/`),
  );

  if (!user && !isPublic) {
    const target = request.nextUrl.clone();
    target.pathname = "/login";
    target.search = "";
    // Where they were headed, so sign-in can put them back. Kept as a path
    // only, and validated on the way out in the callback — an open redirect
    // here would let a crafted link bounce someone off this origin.
    if (pathname !== "/") target.searchParams.set("next", pathname);
    return NextResponse.redirect(target);
  }

  return response;
}

export const config = {
  matcher: [
    /*
     * Everything except Next's own assets and static files. Auth routes are
     * matched deliberately — /auth/callback needs the cookie plumbing above to
     * persist the session it just exchanged.
     */
    "/((?!_next/static|_next/image|favicon.ico|.*\\.(?:svg|png|jpg|jpeg|gif|webp)$).*)",
  ],
};
