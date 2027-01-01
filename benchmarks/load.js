// One load shape per run, chosen by environment variables. Prints a JSON summary.
import http from "k6/http";
import { Counter, Trend } from "k6/metrics";

const E = __ENV;
const status = {
  ok: new Counter("ok"),
  limited: new Counter("limited"),
  budget: new Counter("budget"),
  other: new Counter("other"),
};
const ok = new Trend("ok_ms", true);
const fell = new Trend("fallback_ms", true); // requests a second provider had to save
const ttft = new Trend("ttft_ms", true); // streams: headers are sent with the first text
const cached = new Counter("cached");
const matched = new Trend("matched_ms", true); // by what the semantic cache said
const unmatched = new Trend("unmatched_ms", true);
const unexpected = new Counter("unexpected"); // semantic cache results other than EXPECT

export const options = {
  discardResponseBodies: true,
  summaryTrendStats: ["avg", "med", "p(95)", "p(99)", "max", "count"],
  scenarios: {
    main: E.RATE
      ? { executor: "constant-arrival-rate", rate: Number(E.RATE), timeUnit: "1s", duration: E.DURATION, preAllocatedVUs: 100, maxVUs: 300 }
      : { executor: "constant-vus", vus: Number(E.VUS), duration: E.DURATION },
  },
};

// Bodies with images are too long for an environment variable.
const body = E.BODY_FILE ? open(E.BODY_FILE) : E.BODY || JSON.stringify({
  model: E.MODEL || "relay/auto",
  messages: [{ role: "user", content: "What does a gateway do?" }],
  max_tokens: 60,
  relay: { cache: E.CACHE || "bypass" },
  ...(E.STREAM ? { stream: true } : {}),
});
const params = { headers: { Authorization: `Bearer ${E.KEY}`, "Content-Type": "application/json", ...JSON.parse(E.HEADERS || "{}") }, timeout: "30s" };

// VARY names a word of the body that is another one in every request, made of letters only.
const letters = (n) => (n < 26 ? "" : letters(Math.floor(n / 26))) + String.fromCharCode(97 + (n % 26));

export default function () {
  // REPEAT is the share of requests that ask the same question again. The rest ask new ones.
  const again = E.REPEAT && Math.random() < Number(E.REPEAT);
  const own = again ? body.replace(E.VARY, "gateway") : E.VARY ? body.replace(E.VARY, `zq${letters(__VU * 1000003 + __ITER)}${letters(Date.now())}`) : body;
  const r = http.post(E.TARGET + (E.ROUTE || "/v1/chat/completions"), own, params);
  const kind = { 200: "ok", 429: "limited", 402: "budget" }[r.status] || "other";
  status[kind].add(1);
  if (kind !== "ok") return;
  ok.add(r.timings.duration);
  if (E.STREAM) ttft.add(r.timings.waiting);
  if (Number(r.headers["X-Relay-Fallback-Count"] || 0) > 0) fell.add(r.timings.duration);
  if ((r.headers["X-Relay-Cache"] || "") === "hit") cached.add(1);
  const looked = r.headers["X-Relay-Semantic-Cache"];
  if (looked) (looked === "hit" ? matched : unmatched).add(r.timings.duration);
  if (E.EXPECT && !E.EXPECT.split("|").includes(looked)) unexpected.add(1);
}

export function handleSummary(data) {
  const n = (name) => (data.metrics[name] ? data.metrics[name].values.count : 0);
  const trend = (name) => {
    const v = data.metrics[name] && data.metrics[name].values;
    return v && v.count ? { count: v.count, avg: v.avg, p50: v.med, p95: v["p(95)"], p99: v["p(99)"], max: v.max } : null;
  };
  return {
    stdout: JSON.stringify({
      seconds: data.state.testRunDurationMs / 1000,
      ok: n("ok"), limited: n("limited"), budget: n("budget"), other: n("other"),
      cached: n("cached"), unexpected: n("unexpected"), ms: trend("ok_ms"), fallback_ms: trend("fallback_ms"), matched_ms: trend("matched_ms"), unmatched_ms: trend("unmatched_ms"), ttft_ms: trend("ttft_ms"),
    }),
  };
}
