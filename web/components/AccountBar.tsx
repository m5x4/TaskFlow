import { signOut } from "@/app/actions";

/** Who you are signed in as, and the way out. */
export function AccountBar({ email }: { email: string }) {
  return (
    <div className="mb-4 flex items-center justify-end gap-3 text-xs">
      <span className="muted truncate" title={email}>
        {email}
      </span>
      <form action={signOut}>
        <button type="submit" className="btn px-2 py-1 text-xs">
          Sign out
        </button>
      </form>
    </div>
  );
}
