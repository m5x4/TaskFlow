-- Keep a tombstone so later emails cannot recreate a deleted task, and so the
-- board can offer Undo without losing its source, notes or file suggestions.
alter table tasks add column if not exists deleted_at timestamptz;

notify pgrst, 'reload schema';
