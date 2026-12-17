/** Date picker values are always in Singapore time, independent of the browser. */
export function checkpointInputValue(iso: string | null): string {
  if (!iso) return "";
  const date = new Date(iso);
  if (!Number.isFinite(date.getTime())) return "";
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Singapore", year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
  }).formatToParts(date);
  const part = (type: Intl.DateTimeFormatPartTypes) => parts.find((p) => p.type === type)?.value;
  return `${part("year")}-${part("month")}-${part("day")}T${part("hour")}:${part("minute")}:${part("second")}`;
}

export function parseCheckpointInput(value: string, now = Date.now()): string {
  if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?$/.test(value)) {
    throw new Error("Choose a valid scan date and time.");
  }
  const local = value.length === 16 ? `${value}:00` : value;
  const desired = Date.parse(`${local}Z`);
  if (!Number.isFinite(desired)) throw new Error("Choose a valid scan date and time.");
  let epoch = desired;
  // Resolve the Singapore offset for the selected date, including old mail.
  for (let i = 0; i < 2; i++) {
    epoch -= Date.parse(`${checkpointInputValue(new Date(epoch).toISOString())}Z`) - desired;
  }
  const date = new Date(epoch);
  if (checkpointInputValue(date.toISOString()) !== local || epoch < 0) {
    throw new Error("Choose a valid scan date and time.");
  }
  if (epoch > now) throw new Error("The scan checkpoint cannot be in the future.");
  return date.toISOString();
}
