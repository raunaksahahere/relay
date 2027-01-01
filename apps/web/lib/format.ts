/** Display formatting. Money arrives as integer microdollars and stays exact until here. */

export function money(micro: number | null | undefined): string {
  if (micro == null) return "–";
  const usd = micro / 1_000_000;
  if (micro === 0) return "$0.00";
  const abs = Math.abs(usd);
  // Small amounts keep enough digits to stay distinguishable from zero.
  const digits = abs >= 1 ? 2 : abs >= 0.01 ? 4 : 6;
  return new Intl.NumberFormat("en-US", {
    style: "currency",
    currency: "USD",
    minimumFractionDigits: 2,
    maximumFractionDigits: digits,
  }).format(usd);
}

export function count(value: number | null | undefined): string {
  if (value == null) return "–";
  return value >= 100_000
    ? new Intl.NumberFormat("en-US", { notation: "compact", maximumFractionDigits: 1 }).format(value)
    : new Intl.NumberFormat("en-US").format(value);
}

export function percent(ratio: number | null | undefined, digits = 1): string {
  if (ratio == null) return "–";
  const value = ratio * 100;
  // 99.98% must not be shown as 100%.
  if (value < 100 && Number(value.toFixed(digits)) === 100) return `${value.toFixed(2)}%`;
  return `${value.toFixed(value === 0 || value === 100 ? 0 : digits)}%`;
}

export function duration(ms: number | null | undefined): string {
  if (ms == null) return "–";
  if (ms === 0) return "0 ms";
  if (ms < 10) return `${ms.toFixed(1)} ms`;
  if (ms < 1000) return `${Math.round(ms)} ms`;
  if (ms < 60_000) return `${(ms / 1000).toFixed(2)} s`;
  return `${Math.floor(ms / 60_000)}m ${Math.round((ms % 60_000) / 1000)}s`;
}

export function dateTime(iso: string | null | undefined): string {
  if (!iso) return "–";
  return new Intl.DateTimeFormat("en-GB", {
    day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit", second: "2-digit",
  }).format(new Date(iso));
}

export function date(iso: string | null | undefined): string {
  if (!iso) return "–";
  // A day without a time is a day in UTC, and stays that day west of it.
  const timeZone = iso.length === 10 ? "UTC" : undefined;
  return new Intl.DateTimeFormat("en-GB", { day: "2-digit", month: "short", year: "numeric", timeZone }).format(new Date(iso));
}

export function ago(iso: string | null | undefined, now = Date.now()): string {
  if (!iso) return "never";
  const seconds = Math.round((now - new Date(iso).getTime()) / 1000);
  const future = seconds < -5;
  const s = Math.abs(seconds);
  if (s < 60) return future ? "in under a minute" : "just now";
  const [value, unit] = s < 3600 ? [Math.round(s / 60), "m"] : s < 86_400 ? [Math.round(s / 3600), "h"] : [Math.round(s / 86_400), "d"];
  return future ? `in ${value}${unit}` : `${value}${unit} ago`;
}

const WORDS: Record<string, string> = {
  p50: "P50", p95: "P95", api: "API", http: "HTTP", rpm: "RPM", tpm: "TPM",
};

export const plural = (n: number, noun: string) => `${count(n)} ${noun}${n === 1 ? "" : "s"}`;

/** rate_limited -> Rate limited */
export function label(code: string | null | undefined): string {
  if (!code) return "–";
  const text = code.toLowerCase().split(/[_\s]+/).map((w) => WORDS[w] ?? w).join(" ");
  return text.charAt(0).toUpperCase() + text.slice(1);
}
