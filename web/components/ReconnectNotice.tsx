import Link from "next/link";

/**
 * Shown when the board cannot be filled because Gmail access is missing.
 *
 * Two causes, one remedy. `connected: false` means no grant was ever stored —
 * sign-in happened but the Gmail permission did not. `connected: true` means
 * there was one and Google stopped honouring it, which the worker records by
 * setting `needs_reconsent` after a refresh comes back `invalid_grant`.
 *
 * Worth surfacing prominently: a scan that cannot authenticate produces no
 * error the user would otherwise see, just a board that quietly stops growing.
 */
export function ReconnectNotice({ connected }: { connected: boolean }) {
  return (
    <div
      role="status"
      className="panel border-[#e0c48c] bg-[#fdf8ee] p-4
                 dark:border-[#5b4a25] dark:bg-[#251f13]"
    >
      <h2 className="text-sm font-semibold">
        {connected ? "Gmail needs reconnecting" : "Gmail is not connected"}
      </h2>
      <p className="muted mt-1 text-xs">
        {connected
          ? "Gmail permission is missing or no longer valid. Reconnect and select the permission to view your email messages and settings. Access is read-only."
          : "TaskFlow cannot read your mail yet, so there is nothing to turn into tasks."}
      </p>
      <Link href="/connect" className="btn-primary mt-3 inline-block">
        {connected ? "Reconnect Gmail" : "Connect Gmail"}
      </Link>
    </div>
  );
}
