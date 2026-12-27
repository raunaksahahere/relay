/** Shapes returned by the dashboard API (apps/api/app/api/dashboard). */

export type Role = "OWNER" | "ADMIN" | "DEVELOPER" | "VIEWER";
export type Permission =
  | "view" | "use_playground" | "manage_keys" | "use_lab" | "manage_alerts" | "view_content"
  | "manage_config" | "manage_members" | "view_audit" | "manage_team";
export type Severity = "info" | "warning" | "critical";
export type BreakerState = "closed" | "half_open" | "open";
export type Strategy = "priority" | "lowest_cost" | "lowest_latency" | "balanced" | "weighted_round_robin";
export type RangeKey = "15m" | "1h" | "24h" | "7d" | "30d" | "custom";

export interface PublicConfig {
  environment: string;
  demo_mode: boolean;
  lab_enabled: boolean;
  registration_enabled: boolean;
  public_api_url: string;
  github_url: string | null;
  trace_ui_url: string | null;
}

export interface Me {
  user: {
    id: string; email: string; name: string; is_demo: boolean;
    preferences: { theme?: string; notify_severity?: Severity | "none" };
  };
  csrf_token: string;
  teams: { id: string; name: string; slug: string; is_demo: boolean; role: Role }[];
}

export interface Team {
  id: string; name: string; slug: string; is_demo: boolean; role: Role; permissions: Permission[];
  log_retention_days: number; log_content: boolean; local_only: boolean;
  cache_enabled: boolean; cache_ttl_seconds: number; created_at: string;
}

export interface Totals {
  requests: number; success_rate: number | null; p50_ms: number | null; p95_ms: number | null;
  cost_micro: number; input_tokens: number; output_tokens: number;
  cache_hit_rate: number | null; fallback_rate: number | null; estimated_saved_micro: number;
}

export interface Overview {
  current: Totals; previous: Totals; active_providers: number; enabled_providers: number;
  tightest_budget: { name: string; period: string; used_percent: number } | null;
  open_alerts: number; generated_requests: number; simulated_requests: number;
  window: { start: string; end: string; bucket_seconds: number };
}

export interface Point {
  t: number; requests: number; success: number; failed: number; refused: number; fallbacks: number;
  p50_ms: number | null; p95_ms: number | null; p99_ms: number | null;
  cost_micro: number; input_tokens: number; output_tokens: number;
}

interface Spend { cost_micro: number; input_tokens: number; output_tokens: number; charges: number }

export interface Breakdown {
  cost_by_provider: (Spend & { provider: string })[];
  cost_by_model: (Spend & { provider: string; model: string })[];
  cost_by_key: { name: string; cost_micro: number; tokens: number }[];
  cost_by_status: (Spend & { cost_status: string })[];
  providers: { provider: string; attempts: number; failed: number; p50_ms: number | null; p95_ms: number | null }[];
  requests_by_provider: { provider: string; requests: number }[];
  errors: { error_code: string; count: number }[];
  attempt_errors: { provider: string; error_class: string; count: number }[];
  fallback: { total: number; succeeded: number; success_rate: number | null };
}

export interface LiveProvider {
  slug: string; name: string; health: string; breaker: BreakerState;
  availability: number | null; latency_ms: number | null;
}

export interface RequestRow {
  id: string; created_at: string; source: string; simulated: boolean; api_key_name: string | null;
  requested_model: string; provider: string | null; model: string | null; status: string;
  http_status: number | null; error_code: string | null; stream: boolean;
  latency_ms: number | null; ttft_ms: number | null; input_tokens: number; output_tokens: number;
  cost_micro: number; cost_status: string; attempt_count: number; fallback_count: number; cache_status: string;
}

export interface Candidate {
  provider: string; model: string; rank: number | null; excluded: string | null; detail: string;
  estimated_micro: number; score: number | null; parts: Record<string, number>;
  breaker: BreakerState; health: string; latency_ms: number | null; error_rate: number | null;
  availability: number | null; samples: number;
}

export interface Decision {
  alias: string; strategy: string; weights: Record<string, number> | null;
  candidates: Candidate[]; selected: string | null; notes: string[]; warnings?: string[];
}

export interface TimelineStep {
  t: number; stage: string; status: "ok" | "warn" | "error"; message: string;
  provider?: string; attempt?: number; took_ms?: number; state?: BreakerState; [key: string]: unknown;
}

export interface Attempt {
  attempt_no: number; provider: string; model: string; status: string;
  error_class: string | null; error_message: string | null; http_status: number | null;
  is_fallback: boolean; is_probe: boolean; started_ms: number; latency_ms: number;
  ttft_ms: number | null; backoff_ms: number; input_tokens: number; output_tokens: number;
  cost_micro: number; cost_status: string;
}

export interface RequestDetail extends RequestRow {
  error_message: string | null; strategy: string | null; saved_micro: number; overhead_ms: number | null;
  finish_reason: string | null; routing: Partial<Decision>; timeline: TimelineStep[];
  params: Record<string, unknown>; trace_id: string | null; completed_at: string | null;
  content_logged: boolean;
  /** Chat requests store messages and the answer; embeddings requests store their input. */
  content: { messages?: ContentMessage[]; completion?: string; tool_calls?: ToolCall[]; input?: string[] } | null;
  attempts: Attempt[];
  ledger: {
    attempt_no: number; provider: string; model: string; estimated_micro: number; cost_micro: number;
    cost_status: string; price_version: number; input_tokens: number; output_tokens: number;
  }[];
}

export interface ToolCall { id: string; type: "function"; function: { name: string; arguments: string } }

export interface ContentMessage { role: string; content: string | null; tool_calls?: ToolCall[]; tool_call_id?: string }

export interface Price {
  version: number; input_micro_per_mtok: number; output_micro_per_mtok: number;
  long_context_threshold: number | null; long_input_micro_per_mtok: number | null;
  long_output_micro_per_mtok: number | null; source: string;
}

export interface Model {
  id: string; upstream_id: string; display_name: string; context_window: number; max_output_tokens: number;
  supports_streaming: boolean; supports_temperature: boolean; supports_stop: boolean;
  kind: "chat" | "embedding"; supports_tools: boolean; supports_tool_choice: boolean;
  supports_json_mode: boolean; supports_json_schema: boolean;
  quality_tier: number; enabled: boolean; price: Price | null;
}

export interface Provider {
  id: string; slug: string; name: string; kind: "openai" | "anthropic" | "ollama" | "mock";
  simulated: boolean; is_local: boolean; enabled: boolean; base_url: string | null;
  credential_hint: string | null; needs_credential: boolean; priority: number; weight: number;
  timeout_ms: number; max_concurrency: number; breaker_threshold: number; breaker_open_ms: number;
  breaker_probes: number; status: string; breaker: BreakerState; last_check: string | null;
  last_check_message: string | null; requests_24h: number; error_rate_24h: number | null;
  avg_latency_ms_24h: number | null; models: Model[];
}

export interface Incident {
  id: string; kind: "health" | "circuit"; from: string; to: string; message: string; created_at: string;
}

export interface Policy {
  id: string; alias: string; description: string; strategy: Strategy; weights: Record<string, number>;
  max_retries: number; max_fallbacks: number; deadline_ms: number; attempt_timeout_ms: number;
  fallback_on_timeout: boolean; local_only: boolean; enabled: boolean; updated_at: string;
  rules: { model_id: string; weight: number }[];
}

export interface Budget {
  id: string; name: string; period: "daily" | "monthly"; api_key_id: string | null; api_key_name: string | null;
  limit_micro: number; spent_micro: number; reserved_micro: number; remaining_micro: number;
  unconfirmed_micro: number; used_percent: number; warn_percents: number[]; hard_limit: boolean;
  enabled: boolean; period_start: string; period_end: string;
}

export interface Rejection {
  id: string; created_at: string; requested_model: string; error_code: string; message: string; source: string;
}

interface LimitUsage { per_minute: number; burst: number; available: number }

export interface RateLimit {
  id: string; api_key_id: string | null; api_key_name: string | null;
  rpm: number | null; tpm: number | null; rpm_burst: number | null; tpm_burst: number | null;
  requests: LimitUsage | null; tokens: LimitUsage | null;
}

export interface ApiKey {
  id: string; name: string; masked: string; status: "active" | "retiring" | "expired" | "revoked";
  scopes: string[]; allowed_models: string[]; created_at: string; last_used_at: string | null;
  expires_at: string | null; revoked_at: string | null;
  requests_30d: number; cost_micro_30d: number; tokens_30d: number;
}

export interface Alert {
  id: string; kind: string; severity: Severity; title: string; description: string; source: string;
  status: "open" | "acknowledged" | "resolved"; occurrences: number; first_seen_at: string;
  last_seen_at: string; acknowledged_at: string | null; resolved_at: string | null;
}

export interface AlertRule {
  id: string; kind: string; severity: Severity; threshold: number; window_minutes: number;
  min_requests: number; cooldown_minutes: number; enabled: boolean;
}

export interface Member { id: string; name: string; email: string; role: Role; created_at: string }
export interface Invitation {
  id: string; email: string; role: Role; created_at: string; expires_at: string; expired: boolean;
}
export interface AuditEntry {
  id: string; action: string; actor: string; target_type: string; target_id: string;
  details: Record<string, unknown>; ip: string; created_at: string;
}

export interface LabProvider {
  id: string; slug: string; name: string; model: string; breaker: BreakerState; breaker_retry_in_ms: number;
  latency_ms: number | null; error_rate: number | null; fault: string | null; priority: number;
}

export interface LabState {
  lab_team_id: string; simulated: true; providers: LabProvider[];
  traffic: { rps: number; until: number } | null; budget_limit_micro: number | null; rpm: number | null;
  policy: { strategy: string; deadline_ms: number; attempt_timeout_ms: number; max_retries: number };
  scenarios: { id: string; title: string; description: string; requests: number }[];
}

export type LabEvent =
  | ({ type: "step"; request_id: string } & TimelineStep)
  | { type: "note"; at: number; message: string; kind?: string; provider?: string; scenario?: string }
  | { type: "request"; request_id: string; status: string; [key: string]: unknown };
