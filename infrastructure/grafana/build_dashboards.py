#!/usr/bin/env python3
"""Generates dashboards/*.json. Edit the definitions here, then run this file."""

import json
from pathlib import Path

OUT = Path(__file__).parent / "dashboards"
R = "[$__rate_interval]"
GREEN, AMBER, RED, BLUE = "#34D399", "#FBBF24", "#F87171", "#60A5FA"


def quantile(q, metric, by=""):
    group = f"le, {by}" if by else "le"
    return f"histogram_quantile({q}, sum by ({group}) (rate({metric}_bucket{R})))"


def panel(title, targets, kind="timeseries", unit="short", w=12, h=8, stack=False, desc="",
          thresholds=None, mappings=None, maximum=None, colors=None):
    custom = {"lineWidth": 2, "fillOpacity": 25 if stack else 8, "showPoints": "never",
              "stacking": {"mode": "normal" if stack else "none"}}
    steps = [{"color": GREEN, "value": None}, *({"color": c, "value": v} for v, c in thresholds or [])]
    defaults = {"unit": unit, "min": 0, "thresholds": {"mode": "absolute", "steps": steps},
                "mappings": mappings or []}
    if kind == "timeseries":
        defaults["custom"] = custom
    if maximum is not None:
        defaults["max"] = maximum
    overrides = [{"matcher": {"id": "byName", "options": name},
                  "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": c}}]}
                 for name, c in (colors or {}).items()]
    options = {
        "timeseries": {"legend": {"displayMode": "list", "placement": "bottom"},
                       "tooltip": {"mode": "multi", "sort": "desc"}},
        "stat": {"reduceOptions": {"calcs": ["lastNotNull"]}, "colorMode": "value",
                 "graphMode": "area"},
        "bargauge": {"reduceOptions": {"calcs": ["lastNotNull"]}, "orientation": "horizontal",
                     "displayMode": "basic"},
        "state-timeline": {"showValue": "never", "legend": {"displayMode": "list"}},
    }[kind]
    return {
        "title": title, "type": kind, "description": desc, "options": options, "w": w, "h": h,
        "datasource": {"type": "prometheus", "uid": "prometheus"},
        "fieldConfig": {"defaults": defaults, "overrides": overrides},
        "targets": [{"refId": chr(65 + i), "expr": e, "legendFormat": legend,
                     "instant": kind == "bargauge"}
                    for i, (e, legend) in enumerate(targets)],
    }


def stat(title, expr, unit="short", **kw):
    return panel(title, [(expr, title)], "stat", unit, w=6, h=4, **kw)


def percentiles(metric):
    return [(quantile(q, metric), f"P{int(q * 100)}") for q in (0.5, 0.95, 0.99)]


def ratio(a, b):
    return f"(sum(rate({a}{R})) or vector(0)) / (sum(rate({b}{R})) > 0)"


SUCCESS = ratio('relay_requests_total{status="success"}',
                'relay_requests_total{status=~"success|error|interrupted"}')

CIRCUIT = [{"type": "value", "options": {
    "0": {"text": "closed", "color": GREEN}, "1": {"text": "half-open", "color": AMBER},
    "2": {"text": "open", "color": RED}}}]

DASHBOARDS = {
    "gateway-overview": ("Gateway overview", [
        stat("Requests / s", f"sum(rate(relay_requests_total{R}))", "reqps"),
        stat("Success rate", SUCCESS, "percentunit",
             desc="success / (success + error + interrupted)"),
        stat("P95 latency", quantile(0.95, "relay_request_duration_seconds"), "s"),
        stat("In-flight requests", "sum(relay_active_requests)"),
        panel("Requests by status", [(f"sum by (status) (rate(relay_requests_total{R}))", "{{status}}")],
              unit="reqps", stack=True, colors={"success": GREEN, "error": RED, "interrupted": AMBER}),
        panel("Request latency", percentiles("relay_request_duration_seconds"), unit="s"),
        panel("Gateway overhead", percentiles("relay_gateway_overhead_seconds"), unit="s",
              desc="Request time not spent waiting on a provider"),
        panel("Requests by source", [(f"sum by (source) (rate(relay_requests_total{R}))", "{{source}}")],
              unit="reqps", stack=True, desc="lab is simulated Failover Lab traffic"),
        panel("Requests by API", [(
            f"sum by (endpoint, upstream_api) (rate(relay_api_requests_total{R}))",
            "{{endpoint}} → {{upstream_api}}")], unit="reqps", stack=True,
            desc="The API that was called, and the provider's API behind it. Different names mean Relay "
                 "translated; none means that no provider was called."),
        panel("Requests with images", [(f"sum by (endpoint, status) (rate(relay_image_requests_total{R}))",
                                        "{{endpoint}} {{status}}")], unit="reqps", stack=True),
    ]),
    "provider-reliability": ("Provider reliability", [
        panel("Last health check", [("max by (team, provider) (relay_provider_up)", "{{team}} / {{provider}}")],
              "state-timeline", w=24, mappings=[{"type": "value", "options": {
                  "0": {"text": "down", "color": RED}, "1": {"text": "healthy", "color": GREEN}}}]),
        panel("Attempt success rate", [(
            f'sum by (provider) (rate(relay_provider_requests_total{{status="success"}}{R})) / '
            f"sum by (provider) (rate(relay_provider_requests_total{R}))", "{{provider}}")],
            unit="percentunit", maximum=1),
        panel("Errors by class", [(f"sum by (provider, error_class) (rate(relay_provider_errors_total{R}))",
                                   "{{provider}} {{error_class}}")], unit="ops", stack=True),
        panel("Attempts by provider", [(f"sum by (provider) (rate(relay_provider_requests_total{R}))",
                                        "{{provider}}")], unit="ops", stack=True),
        panel("Retries", [(f"sum by (provider, error_class) (rate(relay_retries_total{R}))",
                           "{{provider}} {{error_class}}")], unit="ops"),
    ]),
    "provider-comparison": ("Provider comparison", [
        panel("Attempts, last hour", [("round(sum by (provider) (increase(relay_provider_requests_total[1h])))",
                                       "{{provider}}")], "bargauge",
              desc="The sample behind the other panels. A deployment with few attempts says little."),
        panel("Success rate, last hour", [(
            'sum by (provider) (increase(relay_provider_requests_total{status="success"}[1h])) / '
            "(sum by (provider) (increase(relay_provider_requests_total[1h])) > 0)", "{{provider}}")],
            "bargauge", unit="percentunit", maximum=1),
        panel("Median attempt time", [(quantile(0.5, "relay_provider_latency_seconds", "provider"),
                                       "{{provider}}")], unit="s",
              desc="Mixed workloads. Compare equal ones on the Analytics page of Relay."),
        panel("Median time to first token", [(quantile(0.5, "relay_time_to_first_token_seconds", "provider"),
                                              "{{provider}}")], unit="s"),
        panel("Output tokens per attempt second", [(
            f'sum by (provider) (rate(relay_tokens_total{{direction="output"}}{R})) / '
            f"(sum by (provider) (rate(relay_provider_latency_seconds_sum{R})) > 0)", "{{provider}}")],
            desc="Output tokens over the whole attempt time, waiting included"),
        panel("Cost per successful attempt", [(
            f"sum by (provider) (rate(relay_cost_usd_total{R})) / "
            f'(sum by (provider) (rate(relay_provider_requests_total{{status="success"}}{R})) > 0)',
            "{{provider}}")], unit="currencyUSD"),
        panel("Refused by the provider's rate limit", [(
            f'sum by (provider) (rate(relay_provider_errors_total{{error_class="rate_limited"}}{R}))',
            "{{provider}}")], unit="ops"),
        panel("Attempts by model", [(f"sum by (provider, model) (rate(relay_provider_requests_total{R}))",
                                     "{{provider}}/{{model}}")], unit="ops", stack=True,
              desc="Names beyond the first 500 in a process are counted as other"),
    ]),
    "latency-throughput": ("Latency and throughput", [
        panel("Throughput", [(f"sum(rate(relay_requests_total{R}))", "requests")], unit="reqps"),
        panel("End-to-end latency", percentiles("relay_request_duration_seconds"), unit="s"),
        panel("Provider P95 latency", [(quantile(0.95, "relay_provider_latency_seconds", "provider"),
                                        "{{provider}}")], unit="s"),
        panel("Time to first token P95", [(quantile(0.95, "relay_time_to_first_token_seconds", "provider"),
                                           "{{provider}}")], unit="s"),
        panel("Gateway overhead", percentiles("relay_gateway_overhead_seconds"), unit="s"),
        panel("In-flight requests", [("sum(relay_active_requests)", "in flight")]),
    ]),
    "tokens-cost": ("Token usage and cost", [
        stat("Cost, last hour", "sum(increase(relay_cost_usd_total[1h]))", "currencyUSD",
             desc="Monitoring only. The usage ledger in PostgreSQL is authoritative."),
        stat("Tokens, last hour", "sum(increase(relay_tokens_total[1h]))"),
        stat("Unconfirmed cost, last hour",
             'sum(increase(relay_cost_usd_total{cost_status!="metered"}[1h])) or vector(0)', "currencyUSD",
             desc="Charges estimated or assumed because the provider reported no usage"),
        stat("Budget rejections, last hour", "sum(increase(relay_budget_rejections_total[1h])) or vector(0)"),
        panel("Cost per hour by provider", [(f"sum by (provider) (rate(relay_cost_usd_total{R})) * 3600",
                                             "{{provider}}")], unit="currencyUSD", stack=True),
        panel("Cost per hour by model", [(f"sum by (model) (rate(relay_cost_usd_total{R})) * 3600",
                                          "{{model}}")], unit="currencyUSD", stack=True),
        panel("Tokens per second", [(f"sum by (direction) (rate(relay_tokens_total{R}))", "{{direction}}")],
              stack=True, desc="Output includes reasoning"),
        panel("Reasoning share of output tokens", [(
            f"sum by (model) (rate(relay_reasoning_tokens_total{R})) / "
            f'(sum by (model) (rate(relay_tokens_total{{direction="output"}}{R})) > 0)', "{{model}}")],
            unit="percentunit", maximum=1, desc="Part of the output tokens, not in addition to them"),
        panel("Images sent to providers", [(f"sum by (provider) (rate(relay_images_sent_total{R}))",
                                            "{{provider}}")], unit="ops", stack=True,
              desc="Counted once per attempt, so a fallback counts again"),
        panel("Tokens by model, last hour", [("sum by (model) (increase(relay_tokens_total[1h]))", "{{model}}")],
              "bargauge"),
    ]),
    "failover-breakers": ("Failover and circuit breakers", [
        panel("Circuit state by provider", [("max by (provider) (relay_circuit_breaker_state)", "{{provider}}")],
              "state-timeline", w=24, h=6, mappings=CIRCUIT, desc="The worst state in any team"),
        panel("Circuits that are not closed", [("max by (team, provider) (relay_circuit_breaker_state) > 0",
                                                "{{team}} / {{provider}}")], "state-timeline", w=24, h=6,
              mappings=CIRCUIT, desc="Empty while every circuit is closed"),
        panel("Fallbacks", [(f"sum by (from_provider, to_provider) (rate(relay_fallbacks_total{R}))",
                             "{{from_provider}} → {{to_provider}}")], unit="ops", stack=True),
        panel("Circuit transitions", [(
            "sum by (provider, to_state) (increase(relay_circuit_breaker_transitions_total[1m]))",
            "{{provider}} → {{to_state}}")]),
        panel("Fallback rate", [(ratio("relay_fallbacks_total", "relay_requests_total"), "fallbacks / request")],
              unit="percentunit"),
        panel("Retries", [(f"sum by (provider) (rate(relay_retries_total{R}))", "{{provider}}")], unit="ops"),
    ]),
    "limits-caching": ("Rate limiting and caching", [
        stat("Rate-limited / s", f"sum(rate(relay_rate_limited_requests_total{R})) or vector(0)", "reqps"),
        stat("Cache hit rate", f"sum(rate(relay_cache_hits_total{R})) / (sum(rate(relay_cache_hits_total{R})) "
             f"+ sum(rate(relay_cache_misses_total{R})) > 0)", "percentunit"),
        stat("Cache hits, last hour", "sum(increase(relay_cache_hits_total[1h]))"),
        stat("Budget rejections, last hour", "sum(increase(relay_budget_rejections_total[1h])) or vector(0)"),
        panel("Rate-limited requests by scope", [(
            f"sum by (scope) (rate(relay_rate_limited_requests_total{R}))", "{{scope}}")], unit="reqps", stack=True),
        panel("Cache lookups", [(f"sum(rate(relay_cache_hits_total{R}))", "hits"),
                                (f"sum(rate(relay_cache_misses_total{R}))", "misses")], unit="ops",
              stack=True, colors={"hits": GREEN, "misses": BLUE}),
        panel("Semantic cache", [(f"sum by (result) (rate(relay_semantic_cache_total{R}))", "{{result}}")],
              unit="ops", stack=True),
        panel("Semantic cache: time to embed a question", [(
            f"histogram_quantile(0.95, sum by (le) (rate(relay_semantic_cache_embedding_seconds_bucket{R})))",
            "p95")], unit="s"),
    ]),
}


def layout(panels):
    x = y = row = 0
    for i, p in enumerate(panels, 1):
        w, h = p.pop("w"), p.pop("h")
        if x + w > 24:
            x, y, row = 0, y + row, 0
        p |= {"id": i, "gridPos": {"x": x, "y": y, "w": w, "h": h}}
        x, row = x + w, max(row, h)
    return panels


if __name__ == "__main__":
    OUT.mkdir(exist_ok=True)
    for uid, (title, panels) in DASHBOARDS.items():
        board = {
            "uid": f"relay-{uid}", "title": f"Relay / {title}", "tags": ["relay"], "editable": False,
            "schemaVersion": 41, "refresh": "5s", "time": {"from": "now-30m", "to": "now"},
            "links": [{"type": "dashboards", "tags": ["relay"], "title": "Relay", "asDropdown": True}],
            "panels": layout(panels),
        }
        (OUT / f"{uid}.json").write_text(json.dumps(board, indent=1, ensure_ascii=False) + "\n")
