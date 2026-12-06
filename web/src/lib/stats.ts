export function median(values: number[]): number {
  if (values.length === 0) throw new Error("no values");
  const s = [...values].sort((a, b) => a - b);
  const mid = Math.floor(s.length / 2);
  return s.length % 2 ? s[mid] : (s[mid - 1] + s[mid]) / 2;
}

/** Linear-interpolated percentile, matching the server's definition. */
export function percentile(values: number[], pct: number): number {
  if (values.length === 0) throw new Error("no values");
  const s = [...values].sort((a, b) => a - b);
  const k = (s.length - 1) * pct;
  const lo = Math.floor(k);
  const hi = Math.min(lo + 1, s.length - 1);
  return s[lo] + (s[hi] - s[lo]) * (k - lo);
}

export interface Summary {
  n: number;
  median_ms?: number;
  p95_ms?: number | null;
  status?: string;
  p95_note?: string | null;
}

export function formatSummary(s: Summary | undefined): string {
  if (!s || s.n === 0) return "not measured";
  const p95 = s.p95_ms != null ? `, p95 ${Math.round(s.p95_ms)} ms` : "";
  return `median ${Math.round(s.median_ms ?? 0)} ms${p95} (n=${s.n})`;
}
