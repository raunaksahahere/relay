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
  log_retention_days: number; log_content: boolean; local_only: boolean; mcp_enabled: boolean;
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
  requests_by_endpoint: { endpoint: string; upstream_api: string | null; requests: number; with_images: number; reasoning_tokens: number }[];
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
  session_id: string | null; project: string | null; end_user: string | null;
  prompt_id: string | null; prompt_version: number | null;
}

export interface Candidate {
  provider: string; model: string; rank: number | null; excluded: string | null; detail: string;
  estimated_micro: number; score: number | null; parts: Record<string, number>;
  breaker: BreakerState; health: string; latency_ms: number | null; error_rate: number | null;
  availability: number | null; samples: number;
  /** Absent on requests recorded before v0.3.0. */
  deployment?: string; protocol?: string; preset?: string;
  capabilities?: Record<string, { available: boolean; source: string }>;
  /** Named when it is not the provider's ordinary API. */
  upstream_api?: string; image_tokens?: number; image_estimate?: "documented" | "bound";
}

export interface Decision {
  alias: string; strategy: string; weights: Record<string, number> | null;
  candidates: Candidate[]; selected: string | null; notes: string[]; warnings?: string[]; required?: string[];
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
  cost_micro: number; cost_status: string; cached_input_tokens: number; upstream_provider: string | null;
}

export interface RequestDetail extends RequestRow {
  prompt: { id: string; name: string; version: number; label: string | null } | null;
  error_message: string | null; strategy: string | null; saved_micro: number; overhead_ms: number | null;
  finish_reason: string | null; routing: Partial<Decision>; timeline: TimelineStep[];
  params: Record<string, unknown>; trace_id: string | null; completed_at: string | null;
  semantic_cache: { result: string; reason: string | null; similarity: number | null; saved_micro: number; same_words: boolean | null } | null;
  content_logged: boolean; guardrails: GuardrailFinding[];
  /** Chat requests store messages and the answer; embeddings requests store their input. */
  content: { messages?: ContentMessage[]; completion?: string; tool_calls?: ToolCall[]; input?: string[] } | null;
  attempts: Attempt[];
  ledger: {
    attempt_no: number; provider: string; model: string; estimated_micro: number; cost_micro: number;
    cost_status: string; price_version: number; input_tokens: number; output_tokens: number;
    cached_input_tokens: number; reported_micro: number | null;
  }[];
}

export interface ToolCall {
  id: string; type: "function"; function: { name: string; arguments: string };
  /** Private state some providers need back with the call, such as Gemini's thought signatures. */
  extra_content?: Record<string, unknown>;
}

export type ContentPart = { type: "text"; text: string } | { type: "image_url"; image_url: { url: string; detail?: string } };
export interface ContentMessage { role: string; content: string | null; tool_calls?: ToolCall[]; tool_call_id?: string }

export type PriceBasis = "list" | "custom" | "maximum" | "free";

export interface Price {
  version: number; input_micro_per_mtok: number; output_micro_per_mtok: number;
  cached_input_micro_per_mtok: number | null;
  long_context_threshold: number | null; long_input_micro_per_mtok: number | null;
  long_output_micro_per_mtok: number | null; source: string; basis: PriceBasis;
  effective_from: string; created_at: string;
}
export type OfferedPrice = Pick<Price, "input_micro_per_mtok" | "output_micro_per_mtok" | "cached_input_micro_per_mtok" | "source" | "basis">;

export type Flag =
  | "supports_streaming" | "supports_temperature" | "supports_stop" | "supports_tools"
  | "supports_streaming_tools" | "supports_tool_choice" | "supports_parallel_tools"
  | "supports_json_mode" | "supports_json_schema" | "supports_strict" | "supports_dimensions"
  | "supports_vision" | "supports_responses" | "supports_responses_tools";
export type Effort = "none" | "low" | "medium" | "high" | "xhigh" | "max";
/** The most input tokens an image can cost, and what the model accepts. */
export type ImageRule = (
  | { method: "patches"; size: number; max: number; percent?: number }
  | { method: "fixed"; tokens: number }
) & { basis?: "documented" | "bound"; details?: string[]; max_images?: number; max_side?: number };
export type Capabilities = Record<Flag, boolean> & {
  context_window: number; max_output_tokens: number; embedding_dimensions: number | null;
  reasoning_efforts: Effort[]; image_rule: ImageRule | null;
};
export type CapabilitySource = "admin" | "live" | "discovery" | "documentation" | "fixture" | "unknown";
export type CapabilitySources = Partial<Record<keyof Capabilities, { source: CapabilitySource; at: string | null }>>;
export type ModelState = "discovered" | "configured" | "enabled" | "disabled" | "unavailable" | "deprecated";

export interface Model extends Capabilities {
  id: string; upstream_id: string; provider_model: string | null; display_name: string;
  kind: "chat" | "embedding"; quality_tier: number; enabled: boolean; state: ModelState;
  lifecycle: string; lifecycle_note: string; capability_sources: CapabilitySources;
  price: Price | null; next_price: Price | null;
  /** Active keys that may name this model directly: those limited to no model, and those that list it. */
  unrestricted_keys: number; named_keys: number;
}

export type Auth = "bearer" | "api-key" | "x-api-key" | "x-goog-api-key" | "none";
export interface Options {
  path_prefix?: "" | "/v1"; token_limit?: "max_tokens" | "max_completion_tokens"; stream_usage?: boolean;
  parallel_tool_calls?: boolean; strict_tools?: boolean; schema_with_stream?: boolean; schema_with_tools?: boolean;
  forced_choice?: "required" | "any"; dimensions?: "dimensions" | "output_dimension"; responses?: boolean; image_parts?: boolean;
}

export interface Preset {
  id: string; name: string; category: "hosted" | "self_hosted" | "custom"; protocol: string; auth: Auth[];
  base_url: string | null; endpoints: string[]; tunable: boolean; docs: string; key_url: string | null; setup: string;
  limitations: string[] | null; profile: Required<Options>; unavailable: string; embeddings: boolean;
}
export interface PresetList { read_on: string; custom_endpoints: "allowlist" | "public"; presets: Preset[] }

export interface Provider {
  id: string; slug: string; name: string; kind: "openai" | "anthropic" | "gemini" | "ollama" | "mock";
  preset: string; provider_name: string; auth: Auth; options: Options; tunable: boolean; engine_supported: boolean;
  simulated: boolean; is_local: boolean; enabled: boolean; base_url: string | null;
  credential_hint: string | null; needs_credential: boolean; priority: number; weight: number;
  timeout_ms: number; connect_timeout_ms: number; max_retries: number | null; max_concurrency: number; rpm: number | null; tpm: number | null;
  health_interval_seconds: number | null; discovery_interval_minutes: number | null;
  discovery: { status: "never" | "ok" | "failed"; error: string; attempted_at: string | null; discovered_at: string | null; available: number };
  breaker_threshold: number; breaker_open_ms: number;
  breaker_probes: number; status: string; diagnosis: { status: string; message: string; remedy: string };
  breaker: BreakerState; last_check: string | null;
  last_check_message: string | null; requests_24h: number; error_rate_24h: number | null;
  avg_latency_ms_24h: number | null; p50_latency_ms_24h: number | null; p95_latency_ms_24h: number | null;
  cost_micro_24h: number; models: Model[];
}

/** A model the provider lists, and how it would be set up. */
export interface Offer {
  id: string; name: string; kind: "chat" | "embedding"; importable: boolean; capabilities: Capabilities;
  sources: CapabilitySources; price: OfferedPrice | null; lifecycle: string; note: string; documented: boolean;
  warnings: string[];
}
export interface ListedOffer extends Offer { state: ModelState; configured: boolean; first_seen_at: string; missing_since: string | null }

export interface CheckReport {
  ok: boolean; status: string; message: string; remedy: string; latency_ms: number; billable: false;
  steps: { name: string; state: "passed" | "failed" | "skipped"; detail: string }[];
}

interface Affected { id: string; model: string; enabled: boolean; policies: string[] }
export interface DiscoveryChanges {
  status: string; error: string; attempted_at: string | null; discovered_at: string | null;
  new: { id: string; name: string | null; kind: string | null }[];
  missing: (Affected & { state: ModelState; note: string; impact: string })[];
  changed: (Affected & {
    fields: { field: string; current: unknown; proposed: unknown; applies: boolean; impact: string }[];
    price: { current: Price | null; proposed: OfferedPrice; applies: boolean } | null;
  })[];
}

export interface Diagnostics {
  warnings: { code: string; message: string; fix: string }[];
  error_kinds: { kind: string; count: number; last_at: string; remedy: string }[];
  recent_errors: { request_id: string; model: string; kind: string; message: string; http_status: number | null; created_at: string }[];
}

export interface ProviderActivity {
  id: string; action: string; actor: string; target_id: string; details: Record<string, unknown>; created_at: string;
}

export interface Incident {
  id: string; kind: "health" | "circuit"; from: string; to: string; message: string; created_at: string;
}

export interface Conditions {
  min_input_tokens?: number; max_input_tokens?: number; stream?: boolean; tools?: boolean; images?: boolean; json?: boolean; projects?: string[];
}
export interface Policy {
  id: string; alias: string; description: string; strategy: Strategy; weights: Record<string, number>;
  max_retries: number; max_fallbacks: number; deadline_ms: number; attempt_timeout_ms: number;
  fallback_on_timeout: boolean; local_only: boolean; enabled: boolean; updated_at: string;
  rules: { model_id: string; weight: number; conditions: Conditions }[];
}

export interface Budget {
  id: string; name: string; period: "daily" | "monthly"; api_key_id: string | null; api_key_name: string | null;
  project: string | null; per_end_user: boolean; end_users: number; end_user: string | null;
  limit_micro: number; spent_micro: number; reserved_micro: number; remaining_micro: number;
  unconfirmed_micro: number; used_percent: number; warn_percents: number[]; hard_limit: boolean;
  enabled: boolean; period_start: string; period_end: string;
}

export interface Rejection {
  id: string; created_at: string; requested_model: string; error_code: string; message: string; source: string;
}

export interface Guardrail {
  id: string; name: string; kind: "patterns" | "words" | "tools" | "content"; stage: "input" | "output" | "both";
  action: "flag" | "redact" | "block"; mode: "off" | "preview" | "enforce"; updated_at: string;
  settings: { patterns?: string[]; words?: string[]; allowed?: string[]; max_characters?: number; links?: boolean; images?: boolean };
  /** Requests of the last days by outcome. */
  seen: Record<string, number>;
}
export interface GuardrailTrial { found: Record<string, number>; outcome: string | null; text: string | null }
/** What one rule found in a request. Never the text. */
export interface GuardrailFinding { rule: string; kind: string; stage: "input" | "output"; outcome: string; found: Record<string, number> }

export interface PolicyChange {
  section: "aliases" | "guardrails" | "limits" | "budgets"; name: string; change: "add" | "update" | "remove";
  fields: Record<string, { from: unknown; to: unknown }>;
  /** A restriction would become weaker or go away. */
  loosens: boolean;
}
export interface PolicyPreview { base_version: number; changes: PolicyChange[]; problems: string[]; warnings: string[] }
export interface PolicyRevision { number: number; note: string; created_at: string; created_by: string | null }

export interface ToolServer { id: string; name: string; kind: "mcp" | "searxng" | "documents" }
export interface OfferedTool { name: string; description: string; input_schema: Record<string, unknown>; digest: string }
export interface ToolGrant extends OfferedTool {
  id: string; server: string; calls_per_day: number; created_at: string; available: boolean;
  usage: { calls: number; today: number; failed: number; bytes: number; latency_ms: number | null };
}
export interface ToolCallRecord {
  id: string; server: string; tool: string; api_key_name: string | null; status: "running" | "success" | "error";
  error_code: string | null; latency_ms: number | null; bytes_in: number; bytes_out: number; pages: number | null; created_at: string;
}

interface LimitUsage { per_minute: number; burst: number; available: number }

export interface RateLimit {
  id: string; api_key_id: string | null; api_key_name: string | null;
  rpm: number | null; tpm: number | null; rpm_burst: number | null; tpm_burst: number | null;
  requests: LimitUsage | null; tokens: LimitUsage | null;
}

export interface ApiKey {
  id: string; name: string; masked: string; status: "active" | "retiring" | "expired" | "revoked";
  scopes: string[]; allowed_models: string[]; project: string | null; end_user: string | null; parent_id: string | null;
  created_at: string; last_used_at: string | null;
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
