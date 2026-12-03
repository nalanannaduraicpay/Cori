import { useEffect, useRef } from "react";

/** The API's timestamps are UTC without a zone marker. */
export function parseUtc(ts: string | null | undefined): Date | null {
  if (!ts) return null;
  return new Date(/[zZ]|[+-]\d\d:\d\d$/.test(ts) ? ts : `${ts.replace(" ", "T")}Z`);
}

/** "12 s ago", "4 min ago", ... measured against the server's clock so a skewed PC clock cannot mislead. */
export function ago(ts: string | null | undefined, serverNow: string | null | undefined): string {
  const t = parseUtc(ts);
  if (!t) return "never";
  const now = parseUtc(serverNow) ?? new Date();
  const s = Math.max(0, Math.round((now.getTime() - t.getTime()) / 1000));
  if (s < 60) return `${s} s ago`;
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  return `${Math.floor(s / 86400)} d ago`;
}

export function localTime(ts: string | null | undefined): string {
  const t = parseUtc(ts);
  return t ? t.toLocaleString() : "";
}

export function secondsBetween(a: string | null | undefined, b: string | null | undefined): number | null {
  const x = parseUtc(a);
  const y = parseUtc(b);
  return x && y ? Math.round((y.getTime() - x.getTime()) / 1000) : null;
}

/** Durations are stored to the second, so anything shorter shows as "< 1 s". */
export function duration(a: string | null | undefined, b: string | null | undefined): string {
  const s = secondsBetween(a, b);
  if (s === null) return "";
  return s < 1 ? "< 1 s" : s < 60 ? `${s} s` : `${Math.floor(s / 60)} min ${s % 60} s`;
}

export function pct(x: number | null | undefined): string {
  return x === null || x === undefined ? "–" : `${Math.round(x * 1000) / 10}%`;
}

export function decisionLabel(d: string | null | undefined): string {
  return d === "AUTO_APPROVE" ? "Auto-approve" : d === "AP_REVIEW" ? "AP review" : "–";
}

export function shortRun(runId: string): string {
  return runId.replace(/^upload-/, "").slice(0, 8);
}

/** Calls fn now and every `ms` while the page is visible. */
export function usePolling(fn: () => void, ms: number) {
  const saved = useRef(fn);
  saved.current = fn;
  useEffect(() => {
    const tick = () => {
      if (document.visibilityState === "visible") saved.current();
    };
    tick();
    const id = window.setInterval(tick, ms);
    document.addEventListener("visibilitychange", tick);
    return () => {
      window.clearInterval(id);
      document.removeEventListener("visibilitychange", tick);
    };
  }, [ms]);
}
