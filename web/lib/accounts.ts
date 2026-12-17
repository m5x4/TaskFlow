import "server-only";

import { getSupabase } from "./supabase";
import { encryptToken } from "./tokenCrypto";
import type { ApprovedSender } from "./whitelist";

export async function fetchApprovedSenders(uid: string): Promise<ApprovedSender[]> {
  const { data, error } = await getSupabase().from("sender_whitelist")
    .select("email, added_at, backfill_before").eq("user_id", uid).order("email");
  if (error) throw new Error(`Could not load approved senders: ${error.message}`);
  return data ?? [];
}

/**
 * The gmail_accounts table — stored Gmail grants.
 *
 * Written by the sign-in callback, read by the board to decide whether to show
 * a reconnect prompt, and read by the Python worker to actually fetch mail.
 *
 * Always through the secret-key client. The table has RLS enabled with no
 * policies and will never get any: an encrypted refresh token is not something
 * a browser session should be able to read even in principle.
 */

export type GmailAccount = {
  user_id: string;
  email: string;
  needs_reconsent: boolean;
  scan_enabled: boolean;
  scan_requested_at: string | null;
  scan_checkpoint_at: string | null;
};

const ACCOUNT_SELECT =
  "user_id, email, needs_reconsent, scan_enabled, scan_requested_at, scan_checkpoint_at";

export async function fetchGmailAccount(
  uid: string,
): Promise<GmailAccount | null> {
  const supabase = getSupabase();
  const { data, error } = await supabase
    .from("gmail_accounts")
    .select(ACCOUNT_SELECT)
    .eq("user_id", uid)
    .maybeSingle();

  if (error) throw new Error(`Could not load Gmail account: ${error.message}`);
  return (data as GmailAccount) ?? null;
}

/**
 * Store a fresh Gmail grant.
 *
 * Encrypting here rather than in the callback keeps the one place a plaintext
 * refresh token is handled down to a single function.
 *
 * `needs_reconsent` is cleared because a new grant is precisely what that flag
 * was asking for. `scan_requested_at` is deliberately not touched: a scan
 * someone asked for before their token lapsed is still a scan they want.
 */
export async function persistProviderToken(
  uid: string,
  email: string,
  refreshToken: string,
): Promise<void> {
  const supabase = getSupabase();
  const { error } = await supabase.from("gmail_accounts").upsert(
    {
      user_id: uid,
      email,
      refresh_token_enc: encryptToken(refreshToken),
      needs_reconsent: false,
    },
    { onConflict: "user_id" },
  );

  if (error) throw new Error(`Could not store Gmail access: ${error.message}`);
}

/**
 * Queue a scan for this user.
 *
 * The worker polls for this timestamp; it is not a direct call. The board and
 * the scanner no longer have to share a machine, which is what makes the app
 * deployable — see README > Scheduling.
 */
export async function requestScan(uid: string): Promise<void> {
  const supabase = getSupabase();
  const { error } = await supabase
    .from("gmail_accounts")
    .update({ scan_requested_at: new Date().toISOString() })
    .eq("user_id", uid);

  if (error) throw new Error(`Could not request a scan: ${error.message}`);
}
