import assert from "node:assert/strict";
import { test } from "node:test";

import {
  activeSegment, durationLabel, fmtDate, fmtTime, listRoute, mergePatch, overlapsAd, parseHash, parseItunesDuration,
  parseParamValue, persistentEventSource, timelineBlocks,
} from "../web/lib.js";

test("fmtTime formats ms as m:ss and h:mm:ss", () => {
  assert.equal(fmtTime(0), "0:00");
  assert.equal(fmtTime(65_000), "1:05");
  assert.equal(fmtTime(3_725_000), "1:02:05");
});

test("fmtDate formats ISO dates as DD.MM.YYYY and short DD.MM.", () => {
  assert.equal(fmtDate("2026-03-21T12:00:00+00:00"), "21.03.2026");
  assert.equal(fmtDate("2026-03-21T12:00:00+00:00", true), "21.03.");
  assert.equal(fmtDate(null), "");
});

test("activeSegment is the last segment starting at or before ms", () => {
  const segs = [{ start: 1000, end: 2000 }, { start: 2000, end: 3000 }, { start: 4000, end: 5000 }];
  assert.equal(activeSegment(segs, 500), -1); // before the first line
  assert.equal(activeSegment(segs, 1000), 0);
  assert.equal(activeSegment(segs, 2000), 1);
  assert.equal(activeSegment(segs, 3500), 1); // gap keeps the previous line
  assert.equal(activeSegment(segs, 9000), 2);
  assert.equal(activeSegment([], 1000), -1);
});

test("overlapsAd returns the first overlapping ad or null", () => {
  const ads = [{ start_ms: 1000, end_ms: 2000, sponsor: "A" }, { start_ms: 5000, end_ms: 6000, sponsor: "B" }];
  assert.equal(overlapsAd({ start: 1500, end: 2500 }, ads).sponsor, "A");
  assert.equal(overlapsAd({ start: 2000, end: 3000 }, ads), null); // touching edge is not overlap
  assert.equal(overlapsAd({ start: 4000, end: 5001 }, ads).sponsor, "B");
});

test("timelineBlocks converts ad ranges to percentages", () => {
  assert.deepEqual(timelineBlocks([{ start_ms: 1000, end_ms: 2000 }], 10_000), [{ left: "10%", width: "10%" }]);
  assert.deepEqual(timelineBlocks([{ start_ms: 1000, end_ms: 2000 }], 0), []);
});

test("mergePatch returns changed leaves and null for removed keys", () => {
  const before = { a: 1, m: { p: { t: 0.2, top: 0.9 }, keep: "x" }, list: [1] };
  const after = { a: 1, m: { p: { t: 0.3 }, keep: "x" }, list: [1, 2] };
  assert.deepEqual(mergePatch(before, after), { m: { p: { t: 0.3, top: null } }, list: [1, 2] });
  assert.deepEqual(mergePatch(before, structuredClone(before)), {});
  assert.deepEqual(mergePatch({ a: { b: 1 } }, {}), { a: null });
  assert.deepEqual(mergePatch({}, { a: { b: 1 } }), { a: { b: 1 } });
});

test("parseHash maps hashes to views", () => {
  assert.deepEqual(parseHash(""), { view: "overview", param: null });
  assert.deepEqual(parseHash("#/"), { view: "overview", param: null });
  assert.deepEqual(parseHash("#/feed/tech-weekly"), { view: "feed", param: "tech-weekly" });
  assert.deepEqual(parseHash("#/skipped"), { view: "skipped", param: null });
  assert.deepEqual(parseHash("#/episodes/" + encodeURIComponent("http://x/ep/1")), { view: "episode", param: "http://x/ep/1" });
  assert.deepEqual(parseHash("#/settings"), { view: "settings", param: null });
  assert.deepEqual(parseHash("#/nonsense"), { view: "overview", param: null });
});

test("listRoute keeps the last list filter while a detail or full view is open", () => {
  const feed = { view: "feed", param: "tech-weekly" };
  assert.deepEqual(listRoute(feed, { view: "overview", param: null }), feed);
  assert.deepEqual(listRoute({ view: "skipped", param: null }, feed), { view: "skipped", param: null });
  assert.deepEqual(listRoute({ view: "overview", param: null }, feed), { view: "overview", param: null });
  assert.deepEqual(listRoute({ view: "episode", param: "g" }, feed), feed);
  assert.deepEqual(listRoute({ view: "settings", param: null }, feed), feed);
});

test("parseParamValue parses JSON with raw-string fallback", () => {
  assert.equal(parseParamValue("0.2"), 0.2);
  assert.equal(parseParamValue("true"), true);
  assert.deepEqual(parseParamValue('{"effort":"high"}'), { effort: "high" });
  assert.equal(parseParamValue("high"), "high");
});

test("persistentEventSource re-creates the stream only after the browser gives up", () => {
  const opened = [];
  const timers = [];
  const states = [];
  const open = () => { const es = { readyState: 0, close() { this.readyState = 2; } }; opened.push(es); return es; };
  persistentEventSource(open, {
    onOpen: () => states.push("up"), onDown: () => states.push("down"), setTimer: (fn) => timers.push(fn),
  });
  assert.equal(opened.length, 1);
  opened[0].onerror();                 // CONNECTING: the browser retries by itself
  assert.equal(timers.length, 0);
  opened[0].readyState = 2;            // CLOSED, e.g. a 502 from the proxy during a restart
  opened[0].onerror();
  assert.equal(timers.length, 1);
  timers[0]();
  assert.equal(opened.length, 2);
  opened[1].onopen();
  assert.deepEqual(states, ["down", "down", "up"]);
});

test("parseItunesDuration reads seconds, m:ss and h:mm:ss into ms", () => {
  assert.equal(parseItunesDuration("3245"), 3_245_000);
  assert.equal(parseItunesDuration("54:05"), 3_245_000);
  assert.equal(parseItunesDuration("1:00:00"), 3_600_000);
  assert.equal(parseItunesDuration(" 90 "), 90_000);
});

test("parseItunesDuration rejects missing or malformed values", () => {
  for (const bad of [null, undefined, "", "abc", "1:xx", "1:2:3:4", "-5"]) {
    assert.equal(parseItunesDuration(bad), null, String(bad));
  }
});

test("durationLabel shows the real cut length once the episode is complete", () => {
  assert.equal(durationLabel(3_600_000, 300_000, "complete", "3245"), "1:00:00 → 54:05");
});

test("durationLabel shows one length for a complete episode copied without cuts", () => {
  assert.equal(durationLabel(3_600_000, 0, "complete", "3600"), "1:00:00");
  assert.equal(durationLabel(3_600_000, 20_000, "complete", "3600"), "1:00:00");  // sub-threshold ads only
});

test("durationLabel estimates the cut length before the episode is complete", () => {
  assert.equal(durationLabel(3_600_000, 300_000, "processed", "01:00:00"), "1:00:00 → ≈55:00");
  assert.equal(durationLabel(3_600_000, 0, "transcribed", "01:00:00"), "1:00:00");
});

test("durationLabel falls back to the estimate when the stored duration is unusable", () => {
  assert.equal(durationLabel(3_600_000, 300_000, "complete", null), "1:00:00 → ≈55:00");
});

test("durationLabel is empty without a known original length", () => {
  assert.equal(durationLabel(0, 0, "complete", "3245"), "");
});

test("durationLabel compares the cut with the transcribed audio, not a fresh download", () => {
  // DAI: the browser's copy of the source is 64:10, the transcribed audio was 62:00, nothing cut
  assert.equal(durationLabel(3_850_000, 0, "complete", "3720", 3720), "1:02:00");
  // real cut, regardless of the browser's copy
  assert.equal(durationLabel(3_850_000, 300_000, "complete", "3245", 3600), "1:00:00 → 54:05");
  // the estimate uses the transcribed length too
  assert.equal(durationLabel(3_850_000, 300_000, "processed", "01:00:00", 3600), "1:00:00 → ≈55:00");
});

test("durationLabel never shows a cut that is not shorter", () => {
  // metadata unknown, transcript ends at 58:00 before 2 min of music; output is 60:00
  assert.equal(durationLabel(3_480_000, 0, "complete", "3600", null), "1:00:00");
});
