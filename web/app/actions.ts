"use server";

import { revalidatePath } from "next/cache";

import { redirect } from "next/navigation";

import { fetchGmailAccount, requestScan } from "@/lib/accounts";
import { createAuthClient, requireUser } from "@/lib/auth";
import { fetchLastScan } from "@/lib/queries";
import { getSupabase } from "@/lib/supabase";
import {
  BUCKETS,
  CATEGORIES,
  IMPACTS,
  STATUSES,
  URGENCIES,
  isScanActive,
  priorityForBucket,
  type Bucket,
  type Category,
  type Impact,
  type ScanRun,
  type Status,
  type Urgency,
} from "@/lib/types";

/**
 * Mutations.
 *
 * Server Actions accept whatever the network sends, so every value is checked
 * against its allowed set before it reaches the database rather than trusting
 * the form that produced it. The same goes for who is asking: the owner is read
 * from the session on the server, never from the payload, because a form field
 * saying whose task this is would be a field an attacker gets to fill in.
 *
 * Each write sets manually_edited, which is what stops a later scan from
 * overwriting a human decision (see the ON CONFLICT clause in db.py).
 */

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function requireId(value: FormDataEntryValue | null): string {
  const id = String(value ?? "");
  if (!UUID.test(id)) throw new Error("Invalid task id");
  return id;
}

function requireOneOf<T extends string>(
  value: FormDataEntryValue | null,
  allowed: readonly T[],
  label: string,
): T {
  const candidate = String(value ?? "") as T;
  if (!allowed.includes(candidate)) {
    throw new Error(`Invalid ${label}`);
  }
  return candidate;
}

/**
 * The single write path for task edits.
 *
 * Scoped by user_id as well as id, and the result is read back rather than
 * trusted. Both halves matter: the secret key bypasses row level security, so
 * without the user_id filter any signed-in person could edit any task by
 * guessing a uuid — and an `update` that matches nothing is not an error in
 * PostgREST, it succeeds having changed zero rows. Selecting the id back is how
 * "that task is not yours" is told apart from "that worked".
 */
async function applyUpdate(
  uid: string,
  id: string,
  patch: Record<string, unknown>,
) {
  const supabase = getSupabase();
  const { data, error } = await supabase
    .from("tasks")
    .update({ ...patch, manually_edited: true })
    .eq("id", id)
    .eq("user_id", uid)
    .select("id");

  if (error) throw new Error(error.message);
  if (!data || data.length === 0) {
    throw new Error("That task does not exist, or is not yours.");
  }

  revalidatePath("/");
  revalidatePath(`/task/${id}`);
}

export async function updateStatus(formData: FormData) {
  const { id: uid } = await requireUser();
  const id = requireId(formData.get("id"));
  const status = requireOneOf<Status>(formData.get("status"), STATUSES, "status");
  await applyUpdate(uid, id, { status });
}

export async function updatePriority(formData: FormData) {
  const { id: uid } = await requireUser();
  const id = requireId(formData.get("id"));
  const urgency = requireOneOf<Urgency>(formData.get("urgency"), URGENCIES, "urgency");
  const impact = requireOneOf<Impact>(formData.get("impact"), IMPACTS, "impact");
  await applyUpdate(uid, id, { urgency, impact });
}

export async function updateCategory(formData: FormData) {
  const { id: uid } = await requireUser();
  const id = requireId(formData.get("id"));
  const category = requireOneOf<Category>(
    formData.get("category"),
    CATEGORIES,
    "category",
  );
  await applyUpdate(uid, id, { category });
}

export async function updateNotes(formData: FormData) {
  const { id: uid } = await requireUser();
  const id = requireId(formData.get("id"));
  // Bounded so a stray paste cannot write an unbounded blob.
  const notes = String(formData.get("notes") ?? "").slice(0, 5000);
  await applyUpdate(uid, id, { notes });
}

export type MoveResult = { moved: true } | { moved: false; reason: string };

/**
 * Move a task into a priority column — the write behind a card drop.
 *
 * `priority_bucket` is a generated column, so there is nothing to write to it
 * directly: the drop has to be expressed as the urgency/impact pair that
 * generates the target bucket, which is what `priorityForBucket` picks.
 *
 * The current pair is read here rather than sent by the browser. The board is a
 * snapshot — a scan or another tab can have changed the row since it rendered —
 * and preserving the axis the drop does not touch is only meaningful if it
 * preserves the row of record, not what the page happened to show. That read is
 * scoped to the owner too, or it would answer questions about other people's
 * tasks for anyone willing to guess a uuid.
 *
 * Unlike the form actions this one returns its failures instead of throwing:
 * the caller is a drag gesture holding an optimistic card, and it needs to be
 * told to put it back.
 */
export async function moveTaskToBucket(
  id: string,
  bucket: Bucket,
): Promise<MoveResult> {
  if (!UUID.test(id)) return { moved: false, reason: "Invalid task id" };
  if (!BUCKETS.some((b) => b.key === bucket)) {
    return { moved: false, reason: "Invalid column" };
  }

  try {
    const { id: uid } = await requireUser();
    const supabase = getSupabase();
    const { data, error } = await supabase
      .from("tasks")
      .select("urgency, impact, priority_bucket")
      .eq("id", id)
      .eq("user_id", uid)
      .maybeSingle();

    if (error) throw new Error(error.message);
    if (!data) return { moved: false, reason: "That task no longer exists." };

    const current = data as { urgency: Urgency; impact: Impact; priority_bucket: Bucket };

    // Already there — a drop back onto the same column, or a race with another
    // write that got there first. Nothing to do, and no reason to stamp
    // manually_edited for it.
    if (current.priority_bucket === bucket) return { moved: true };

    await applyUpdate(uid, id, priorityForBucket(bucket, current));
    return { moved: true };
  } catch (error) {
    return {
      moved: false,
      reason: error instanceof Error ? error.message : String(error),
    };
  }
}

export async function dismissTask(formData: FormData) {
  const { id: uid } = await requireUser();
  const id = requireId(formData.get("id"));
  await applyUpdate(uid, id, { status: "wont_do" });
}

/**
 * Scanning.
 *
 * Pressing the button queues a request; a worker elsewhere picks it up. It used
 * to spawn the Python CLI directly, which worked only while the board and the
 * scanner shared a machine — and stopped being possible the moment each user
 * had their own mailbox to scan, since a hosted board has no local scanner and
 * no local token.
 *
 * Everything else about the feature was already built for this: progress
 * travels through scan_runs, and ScanPanel polls the database rather than a
 * process. Only the trigger had to change.
 */

export type ScanTrigger =
  | { started: true }
  | { started: false; reason: string };

export async function startScan(): Promise<ScanTrigger> {
  const { id: uid } = await requireUser();

  // Refusing while a scan is in flight is not politeness — two scanners racing
  // can advance the watermark past mail neither has processed, which is the bug
  // that stranded 23 emails in August 2026. The lock is per user now: one
  // person's scan has no bearing on anyone else's.
  const current = await fetchLastScan(uid);
  if (isScanActive(current)) {
    return { started: false, reason: "A scan is already running." };
  }

  const account = await fetchGmailAccount(uid);
  if (!account) {
    return { started: false, reason: "Connect your Gmail account first." };
  }
  if (account.needs_reconsent) {
    return {
      started: false,
      reason: "Gmail access has expired. Reconnect to scan again.",
    };
  }

  try {
    await requestScan(uid);
  } catch (error) {
    return {
      started: false,
      reason: error instanceof Error ? error.message : String(error),
    };
  }

  return { started: true };
}

/**
 * Progress for the client to poll.
 *
 * lib/supabase.ts imports `server-only`, so a Client Component cannot query the
 * database directly — polling has to come back through the server. That is the
 * intended shape, not a workaround: the secret key never reaches the browser.
 */
export async function getScanStatus(): Promise<{
  run: ScanRun | null;
  active: boolean;
}> {
  const { id: uid } = await requireUser();
  const run = await fetchLastScan(uid);
  return { run, active: isScanActive(run) };
}

/** Pull fresh task rows onto the board once a scan finishes. */
export async function refreshBoard() {
  revalidatePath("/");
}

export async function signOut() {
  const supabase = await createAuthClient();
  await supabase.auth.signOut();
  redirect("/login");
}
