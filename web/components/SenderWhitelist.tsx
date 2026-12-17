"use client";

import { useState, useTransition } from "react";
import { useRouter } from "next/navigation";
import { addApprovedSenders, removeApprovedSender, scanSenderHistory, type SenderResult } from "@/app/actions";
import { MAX_SENDERS, type ApprovedSender } from "@/lib/whitelist";

export function SenderWhitelist({ senders, connected }: { senders: ApprovedSender[]; connected: boolean }) {
  const [pending, startTransition] = useTransition();
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const router = useRouter();

  function mutate(action: () => Promise<SenderResult>, message: string, onSuccess?: () => void) {
    setError(null);
    setNotice(null);
    startTransition(async () => {
      try {
        const result = await action();
        if (result.error) { setError(result.error); return; }
        setNotice(message);
        onSuccess?.();
        router.refresh();
      } catch {
        setError("Could not save changes. Please try again.");
      }
    });
  }

  return (
    <section className="panel mb-4 p-4" aria-labelledby="senders-heading">
      <h2 id="senders-heading" className="text-sm font-semibold">Senders to scan</h2>
      <p className="muted mt-1 text-xs">
        {senders.length ? `Scanning emails from ${senders.length} approved sender${senders.length === 1 ? "" : "s"}.` : "Scanning is paused. Add a sender to start scanning."}
        {" "}Only these exact email addresses are sent to Gemini. Existing tasks stay when you remove a sender.
      </p>
      <form className="mt-3" onSubmit={(event) => {
        event.preventDefault();
        const form = event.currentTarget;
        const data = new FormData(form);
        mutate(() => addApprovedSenders(data), "Senders saved. Scanning will use the updated list.", () => form.reset());
      }}>
        <label htmlFor="sender-emails" className="mb-1 block text-xs font-medium">Email addresses</label>
        <textarea id="sender-emails" name="emails" className="field w-full" rows={2}
          required maxLength={26000} disabled={pending || !connected}
          placeholder="client@example.com, teammate@example.com" />
        <p className="muted mt-1 text-xs">Separate addresses with commas, spaces, or new lines. {senders.length}/{MAX_SENDERS} senders.</p>
        <div className="mt-3 flex flex-wrap items-center justify-between gap-3">
          <label className="flex items-center gap-2 text-xs">
            <input type="checkbox" name="backfill" disabled={pending || !connected} />
            Also scan the past 3 days for new senders
          </label>
          <button className="btn-primary disabled:opacity-60" disabled={pending || !connected} type="submit">
            {pending ? "Saving…" : "Add senders"}
          </button>
        </div>
      </form>
      {!connected && <p className="muted mt-2 text-xs">Connect Gmail to manage your sender list.</p>}
      {senders.length > 0 && (
        <ul className="mt-4 divide-y divide-[#e3e6ea] dark:divide-[#262c36]">
          {senders.map((sender) => (
            <li key={sender.email} className="flex flex-wrap items-center justify-between gap-2 py-2 text-xs">
              <div className="min-w-0 break-all">
                <span>{sender.email}</span>
                {sender.backfill_before && <span className="muted ml-2">Past 3 days queued</span>}
              </div>
              <div className="flex shrink-0 gap-3">
                <button type="button" className="hover:underline disabled:opacity-50" disabled={pending || Boolean(sender.backfill_before)}
                  aria-label={`Scan past 3 days for ${sender.email}`}
                  onClick={() => mutate(() => scanSenderHistory(sender.email), "Past 3 days queued. Already processed emails will be skipped.")}>
                  Scan past 3 days
                </button>
                <button type="button" className="text-red-700 hover:underline disabled:opacity-50 dark:text-red-400" disabled={pending}
                  aria-label={`Remove ${sender.email}`}
                  onClick={() => mutate(() => removeApprovedSender(sender.email), "Sender removed. This takes effect on the next scan.")}>
                  Remove
                </button>
              </div>
            </li>
          ))}
        </ul>
      )}
      <p className="muted mt-3 text-xs">New senders start from when you add them unless you select the past 3 days. Changes apply to the next scan. Daily scan limits still apply.</p>
      {error && <p role="alert" className="mt-2 text-xs text-red-700 dark:text-red-400">{error}</p>}
      {notice && <p role="status" className="mt-2 text-xs">{notice}</p>}
    </section>
  );
}
