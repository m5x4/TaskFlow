"use client";

import Link from "next/link";

import { TASK_DRAG_TYPE } from "@/lib/dnd";
import { relativeTime, senderName, type Task } from "@/lib/types";

import {
  CategoryBadge,
  ImpactBadge,
  LowConfidenceBadge,
  StatusBadge,
  UrgencyBadge,
} from "./Badges";

/*
 * All text here comes from email, which is untrusted. React escapes it by
 * default; nothing in this app uses dangerouslySetInnerHTML, so a task titled
 * `<img onerror=...>` renders as those literal characters.
 *
 * Card actions are siblings of the link so they never navigate to the detail
 * page or start the link's drag gesture.
 */

export function TaskCard({
  task,
  now,
  dragging,
  onDragStart,
  onDragEnd,
  onNudge,
  onDelete,
  onDone,
}: {
  task: Task;
  now: number;
  dragging: boolean;
  onDragStart: (id: string) => void;
  onDragEnd: () => void;
  /** Keyboard equivalent of a drop: one column left or right. */
  onNudge: (id: string, delta: -1 | 1) => void;
  onDelete: (id: string) => void;
  onDone: (id: string) => void;
}) {
  const fileCount = task.task_files?.length ?? 0;
  const canComplete = task.status === "open" || task.status === "in_progress";

  return (
    <article className={`panel group relative transition-shadow hover:shadow-md ${dragging ? "opacity-40" : ""}`}>
      <Link
        href={`/task/${task.id}`}
        draggable
        onDragStart={(event) => {
          event.dataTransfer.setData(TASK_DRAG_TYPE, task.id);
          // Anchors put their href on the drag by default, which would drop a URL
          // into any text field it passed over. The title is the honest payload.
          event.dataTransfer.setData("text/plain", task.title);
          event.dataTransfer.effectAllowed = "move";
          onDragStart(task.id);
        }}
        onDragEnd={onDragEnd}
        onKeyDown={(event) => {
          // Shift+arrow is the keyboard route to the same move. Plain arrows
          // scroll the page and Alt/Cmd+arrow is browser history, so neither is
          // available to take.
          if (!event.shiftKey || event.altKey || event.metaKey || event.ctrlKey) {
            return;
          }
          if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
          event.preventDefault();
          onNudge(task.id, event.key === "ArrowRight" ? 1 : -1);
        }}
        className="block cursor-grab rounded-xl p-3 active:cursor-grabbing
                   focus:ring-2 focus:ring-[#2f6fed]/40 focus:outline-none"
      >
        <p className={`${canComplete ? "pr-16" : "pr-7"} text-sm leading-snug font-medium`}>{task.title}</p>

        <div className="mt-2 flex flex-wrap gap-1">
          <CategoryBadge value={task.category} />
          <UrgencyBadge value={task.urgency} />
          <ImpactBadge value={task.impact} />
          <LowConfidenceBadge value={task.confidence} />
          {task.status !== "open" && <StatusBadge value={task.status} />}
        </div>

        <div className="muted mt-2 flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px]">
          {task.emails && (
            <>
              <span className="truncate">{senderName(task.emails.sender)}</span>
              <span aria-hidden>·</span>
            </>
          )}
          <span>{relativeTime(task.created_at, now)}</span>
          {fileCount > 0 && (
            <>
              <span aria-hidden>·</span>
              <span>
                {fileCount} file{fileCount === 1 ? "" : "s"}
              </span>
            </>
          )}
          {task.due_date && (
            <>
              <span aria-hidden>·</span>
              <span>due {task.due_date}</span>
            </>
          )}
        </div>
      </Link>
      <div className="absolute top-1.5 right-1.5 flex items-center gap-0.5">
        {canComplete && (
          <button type="button" draggable={false}
            aria-label={`Mark ${task.title} as done`} title="Mark as done"
            onClick={() => onDone(task.id)}
            className="muted pointer-events-none flex h-8 w-8 cursor-pointer items-center justify-center rounded-md opacity-0 transition-opacity
                       group-hover:pointer-events-auto group-hover:opacity-100 focus-visible:pointer-events-auto focus-visible:opacity-100
                       hover:bg-green-50 hover:text-green-700 focus:ring-2 focus:ring-[#2f6fed]/40 focus:outline-none
                       dark:hover:bg-green-950/40 dark:hover:text-green-400">
            <svg aria-hidden="true" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
              <path d="m5 12 4 4L19 6" />
            </svg>
          </button>
        )}
        <button type="button" draggable={false}
          aria-label={`Delete ${task.title}`} title="Delete task"
          onClick={() => onDelete(task.id)}
          className="muted pointer-events-none flex h-8 w-8 cursor-pointer items-center justify-center rounded-md opacity-0 transition-opacity
                     group-hover:pointer-events-auto group-hover:opacity-100 focus-visible:pointer-events-auto focus-visible:opacity-100
                     hover:bg-red-50 hover:text-red-700 focus:ring-2 focus:ring-[#2f6fed]/40 focus:outline-none
                     dark:hover:bg-red-950/40 dark:hover:text-red-400">
          <svg aria-hidden="true" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round">
            <path d="m6 6 12 12M18 6 6 18" />
          </svg>
        </button>
      </div>
    </article>
  );
}
