"use client";

import { useEffect, useRef, useState, useTransition } from "react";
import { saveScanCheckpoint } from "@/app/actions";
import { checkpointInputValue } from "@/lib/checkpoint";

export function ScanCheckpoint({ checkpointAt, enabled, onSaved }: {
  checkpointAt: string | null;
  enabled: boolean;
  onSaved: (value: string) => void;
}) {
  const [value, setValue] = useState(() => checkpointInputValue(checkpointAt));
  const [pending, startTransition] = useTransition();
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  const dirty = useRef(false);

  useEffect(() => {
    if (!dirty.current) setValue(checkpointInputValue(checkpointAt));
  }, [checkpointAt]);

  return (
    <form className="mt-3 border-t border-[#e3e6ea] pt-3 dark:border-[#262c36]"
      onSubmit={(event) => {
        event.preventDefault();
        setError(null);
        setSaved(false);
        startTransition(async () => {
          try {
            const result = await saveScanCheckpoint(value);
            if (result.error || !result.checkpointAt) {
              setError(result.error ?? "Could not save checkpoint.");
              return;
            }
            dirty.current = false;
            setValue(checkpointInputValue(result.checkpointAt));
            onSaved(result.checkpointAt);
            setSaved(true);
          } catch {
            setError("Could not save checkpoint. Please try again.");
          }
        });
      }}>
      <label htmlFor="scan-checkpoint" className="mb-1 block text-xs font-medium">Scan emails since (Singapore time)</label>
      <div className="flex flex-wrap items-center gap-2">
        <input id="scan-checkpoint" type="datetime-local" step="1" required
          value={value} disabled={pending || !enabled} className="field max-w-full"
          onChange={(event) => {
            dirty.current = true;
            setSaved(false);
            setError(null);
            setValue(event.target.value);
          }} />
        <button type="submit" className="btn disabled:opacity-60" disabled={pending || !enabled || !value}>
          {pending ? "Saving…" : "Save checkpoint"}
        </button>
      </div>
      <p className="muted mt-1 text-xs">
        The last successful full scan is saved as the default. Choose an earlier date to include older mail from your approved senders. Already processed emails are skipped.
      </p>
      {saved && <p role="status" className="mt-2 text-xs">Checkpoint saved for your next scan. Press Scan now to start.</p>}
      {error && <p role="alert" className="mt-2 text-xs text-red-700 dark:text-red-400">{error}</p>}
    </form>
  );
}
