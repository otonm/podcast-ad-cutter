// Pure helpers for the GUI — no DOM, no fetch. Tested by gui/tests/lib.test.js (node --test).

const pad = (n) => String(n).padStart(2, "0");

/** Milliseconds → "m:ss", or "h:mm:ss" from one hour up. */
export function fmtTime(ms) {
  const total = Math.max(0, Math.floor((ms ?? 0) / 1000));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  return h ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`;
}

/** itunes:duration ("3245", "54:05" or "1:00:00") → milliseconds, or null when unusable. */
export function parseItunesDuration(text) {
  const parts = String(text ?? "").trim().split(":");
  if (parts.length > 3 || parts.some((p) => !/^\d+(\.\d+)?$/.test(p))) return null;
  return Math.round(parts.reduce((total, p) => total * 60 + Number(p), 0) * 1000);
}

/**
 * Episode length label: the original length, then the cut length — the real one (from the
 * stored itunes:duration) once the episode is complete, an "≈" estimate from the ads before.
 *
 * The original is the transcribed audio's probed length (`audioDurationS`) when known: a
 * fresh download of the source (`fallbackMs`) can differ when ads are inserted dynamically.
 * A cut that is not at least 1 s shorter is shown as a single length.
 */
export function durationLabel(fallbackMs, adTotalMs, state, itunesDuration, audioDurationS = null) {
  const originalMs = audioDurationS ? Math.round(audioDurationS * 1000) : fallbackMs;
  if (!originalMs) return "";
  const cutMs = state === "complete" ? parseItunesDuration(itunesDuration) : null;
  if (cutMs !== null) {
    return cutMs > originalMs - 1000 ? fmtTime(cutMs) : `${fmtTime(originalMs)} → ${fmtTime(cutMs)}`;
  }
  return adTotalMs ? `${fmtTime(originalMs)} → ≈${fmtTime(originalMs - adTotalMs)}` : fmtTime(originalMs);
}

/** ISO date → "DD.MM.YYYY" (local time, like the output file names), or "DD.MM." when short. */
export function fmtDate(iso, short = false) {
  if (!iso) return "";
  const d = new Date(iso);
  const day = `${pad(d.getDate())}.${pad(d.getMonth() + 1)}.`;
  return short ? day : `${day}${d.getFullYear()}`;
}

/** Index of the transcript segment playing at ms (last one starting at or before it), or -1. */
export function activeSegment(segs, ms) {
  return segs.findLastIndex((s) => s.start <= ms);
}

/** First ad segment overlapping a transcript segment, or null. Edges that only touch do not overlap. */
export function overlapsAd(seg, ads) {
  return ads.find((a) => seg.start < a.end_ms && a.start_ms < seg.end) ?? null;
}

/** Ad segments → CSS percentage boxes on a timeline of durationMs. */
export function timelineBlocks(ads, durationMs) {
  if (!durationMs) return [];
  const pct = (v) => `${+((v / durationMs) * 100).toFixed(3)}%`;
  return ads.map((a) => ({ left: pct(a.start_ms), width: pct(a.end_ms - a.start_ms) }));
}

const isObj = (v) => v !== null && typeof v === "object" && !Array.isArray(v);

/** Minimal JSON Merge Patch (RFC 7396) turning `before` into `after`; removed keys become null. */
export function mergePatch(before, after) {
  const patch = {};
  for (const key of Object.keys(before)) {
    if (!(key in after)) patch[key] = null;
  }
  for (const [key, val] of Object.entries(after)) {
    const old = before[key];
    if (isObj(old) && isObj(val)) {
      const sub = mergePatch(old, val);
      if (Object.keys(sub).length) patch[key] = sub;
    } else if (JSON.stringify(old) !== JSON.stringify(val)) {
      patch[key] = val;
    }
  }
  return patch;
}

const FULL_VIEWS = new Set(["feeds", "settings", "logs"]);

/** location.hash → { view, param }. Unknown hashes fall back to the overview. */
export function parseHash(hash) {
  const [, first = "", ...rest] = (hash || "").replace(/^#/, "").split("/");
  const param = rest.length ? decodeURIComponent(rest.join("/")) : null;
  if (first === "feed" && param) return { view: "feed", param };
  if (first === "episodes" && param) return { view: "episode", param };
  if (first === "skipped") return { view: "skipped", param: null };
  if (FULL_VIEWS.has(first)) return { view: first, param: null };
  return { view: "overview", param: null };
}

/** The route the episode list is filtered by: list routes replace it, detail and full views keep `prev`. */
export function listRoute(route, prev) {
  return ["overview", "feed", "skipped"].includes(route.view) ? route : prev;
}

/** Settings params editor value: JSON when it parses, else the raw string. */
export function parseParamValue(text) {
  try {
    return JSON.parse(text);
  } catch {
    return text;
  }
}

const CLOSED = 2; // EventSource.CLOSED

/**
 * Open an event stream that survives the browser giving up. EventSource retries by itself on
 * network errors, but a non-200 reply (e.g. the proxy's 502 while the backend restarts) closes it
 * for good — then `open()` is called again after retryMs. `open` must attach its own listeners.
 */
export function persistentEventSource(open, { onOpen, onDown, retryMs = 3000, setTimer = setTimeout }) {
  const connect = () => {
    const es = open();
    es.onopen = onOpen;
    es.onerror = () => {
      onDown();
      if (es.readyState === CLOSED) {
        es.close();
        setTimer(connect, retryMs);
      }
    };
  };
  connect();
}
