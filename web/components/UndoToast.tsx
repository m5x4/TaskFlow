"use client";

import { useEffect, useRef, useState } from "react";

export type DeletedTask = { id: string; title: string; deletedAt: string };

const UNDO_NOTICE_MS = 5000;

export function UndoToast({ task, pending, restoring, onUndo, onDismiss }: {
  task: DeletedTask;
  pending: boolean;
  restoring: boolean;
  onUndo: (task: DeletedTask) => void;
  onDismiss: (id: string, deletedAt: string) => void;
}) {
  const [hovered, setHovered] = useState(false);
  const [focused, setFocused] = useState(false);
  const remaining = useRef(UNDO_NOTICE_MS);
  const paused = hovered || focused || pending;

  useEffect(() => {
    if (paused) return;
    const started = performance.now();
    const timer = setTimeout(() => onDismiss(task.id, task.deletedAt), remaining.current);
    return () => {
      clearTimeout(timer);
      remaining.current = Math.max(0, remaining.current - (performance.now() - started));
    };
  }, [paused, task.id, task.deletedAt, onDismiss]);

  return (
    <div role="status"
      className="panel pointer-events-auto flex items-center gap-3 p-3 text-sm shadow-lg"
      onPointerEnter={(event) => { if (event.pointerType !== "touch") setHovered(true); }}
      onPointerLeave={() => setHovered(false)}
      onFocusCapture={() => setFocused(true)}
      onBlurCapture={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setFocused(false);
      }}>
      <div className="min-w-0 flex-1">
        <p className="text-xs font-medium">Task deleted</p>
        <p className="muted mt-0.5 line-clamp-2 break-words text-xs">{task.title}</p>
      </div>
      <button type="button"
        className="shrink-0 rounded px-1 py-2 text-xs font-semibold text-[#2f6fed] hover:underline focus-visible:ring-2 focus-visible:ring-[#2f6fed]/40 focus-visible:outline-none disabled:opacity-50"
        disabled={pending} aria-label={`Undo deletion of ${task.title}`}
        onClick={() => onUndo(task)}>
        {restoring ? "Restoring…" : "Undo"}
      </button>
      <button type="button" aria-label="Dismiss deletion notification" disabled={pending}
        className="muted flex h-7 w-7 shrink-0 items-center justify-center rounded hover:bg-black/5 focus-visible:ring-2 focus-visible:ring-[#2f6fed]/40 focus-visible:outline-none disabled:opacity-50 dark:hover:bg-white/5"
        onClick={() => onDismiss(task.id, task.deletedAt)}>
        <svg aria-hidden="true" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round">
          <path d="m6 6 12 12M18 6 6 18" />
        </svg>
      </button>
    </div>
  );
}
