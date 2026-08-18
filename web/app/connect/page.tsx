import { signInWithGoogle } from "../login/actions";
import { getUser } from "@/lib/auth";
import { redirect } from "next/navigation";

export const dynamic = "force-dynamic";

export const metadata = { title: "Connect Gmail · TaskFlow" };

/**
 * Signed in, but TaskFlow cannot read the mailbox.
 *
 * Two ways to land here. Consent went through without granting Gmail access, or
 * Google reused an existing grant and returned no refresh token while none was
 * stored — see app/auth/callback/route.ts. Either way the fix is the same trip
 * back through consent, which `prompt=consent` guarantees will issue a token.
 *
 * Kept separate from /login because the failure is different and so is the
 * remedy: being told to sign in when you already are is the kind of dead end
 * that makes people close the tab.
 */
export default async function ConnectPage({
  searchParams,
}: {
  searchParams: Promise<{ error?: string }>;
}) {
  const user = await getUser();
  if (!user) redirect("/login");

  const params = await searchParams;

  return (
    <main className="mx-auto flex min-h-screen max-w-md flex-col justify-center px-4">
      <div className="panel p-6">
        <h1 className="text-lg font-semibold">Connect your Gmail</h1>
        <p className="muted mt-2 text-sm">
          You are signed in as {user.email}, but TaskFlow does not have
          permission to read your mail — so there is nothing for it to turn into
          tasks.
        </p>

        {params.error && (
          <p
            role="alert"
            className="mt-4 rounded-md border border-[#e5b3b3] bg-[#fdf3f3] px-3 py-2
                       text-sm text-[#8c2d2d] dark:border-[#5c2b2b] dark:bg-[#2a1717]
                       dark:text-[#f0b4b4]"
          >
            {params.error}
          </p>
        )}

        <form action={signInWithGoogle} className="mt-6">
          <input type="hidden" name="next" value="/" />
          <button type="submit" className="btn-primary w-full">
            Grant Gmail access
          </button>
        </form>

        <p className="muted mt-4 text-xs leading-relaxed">
          Google will ask again, and this time the permission screen needs the
          Gmail box ticked. Access is read-only.
        </p>
      </div>
    </main>
  );
}
