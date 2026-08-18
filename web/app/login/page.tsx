import { signInWithGoogle } from "./actions";
import { SetupNotice } from "@/components/SetupNotice";
import { getUser, isAuthConfigured, safeNext } from "@/lib/auth";
import { redirect } from "next/navigation";

export const dynamic = "force-dynamic";

export const metadata = { title: "Sign in · TaskFlow" };

export default async function LoginPage({
  searchParams,
}: {
  searchParams: Promise<{ error?: string; next?: string }>;
}) {
  if (!isAuthConfigured) {
    return (
      <SetupNotice
        title="Sign-in is not configured"
        detail="TaskFlow signs you in with Google, which needs the Supabase Auth keys."
        steps={[
          "Enable the Google provider in Supabase → Authentication → Providers",
          "Add SUPABASE_PUBLISHABLE_KEY to web/.env.local (SUPABASE_URL is already needed for the board)",
          "Restart the dev server",
        ]}
      />
    );
  }

  const params = await searchParams;
  if (await getUser()) redirect("/");

  return (
    <main className="mx-auto flex min-h-screen max-w-md flex-col justify-center px-4">
      <div className="panel p-6">
        <h1 className="text-lg font-semibold">TaskFlow</h1>
        <p className="muted mt-2 text-sm">
          Website tasks pulled out of your inbox, sorted by urgency and impact.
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
          <input type="hidden" name="next" value={safeNext(params.next)} />
          <button type="submit" className="btn-primary w-full">
            Continue with Google
          </button>
        </form>

        <p className="muted mt-4 text-xs leading-relaxed">
          TaskFlow reads your mail to find work requests, and asks for read-only
          Gmail access to do it. It never sends mail, and never changes anything
          in your mailbox. You can revoke access at any time from your Google
          account.
        </p>
      </div>
    </main>
  );
}
