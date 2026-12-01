/** A wire time (ISO-8601) in the viewer's zone and words; one that can't be read, as it came. */
export function localTime(iso: string, timeStyle: "short" | "medium" = "short"): string {
  const at = new Date(iso);
  if (Number.isNaN(at.getTime())) return iso;
  return at.toLocaleString([], { dateStyle: "medium", timeStyle });
}
