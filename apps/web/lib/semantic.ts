import { label, money } from "@/lib/format";
import type { RequestDetail } from "@/types/api";

/** Why the semantic cache did or did not answer. The gateway's words, for people. */
export const SEMANTIC_REASONS: Record<string, string> = {
  off_for_this_gateway: "switched off for this gateway", not_enabled_for_model: "no semantic cache is on for this alias", lab: "not used in the lab",
  bypassed_by_request: "the request asked to bypass caches", other_endpoint: "only Chat Completions are eligible", streaming: "streamed answers are not eligible",
  not_deterministic: "only temperature 0 is eligible", tools_or_format: "tools and structured output are not eligible", session: "part of a session", experiment: "part of a prompt experiment",
  guardrail_finding: "a guardrail found something", not_single_turn: "not a single question", not_plain_text: "not plain text", empty: "the question is empty", too_long: "the question is too long",
  language: "only plain English can be judged", time_dependent: "the answer depends on the time", personal: "a personal question", refers_elsewhere: "refers to something outside the question",
  may_identify_someone: "contains a long number that may identify someone", key_without_project: "the API key belongs to no project",
  embedding_model_unavailable: "the embedding model is not available", embedding_model_not_local: "the embedding model is not local", embedding_price_unknown: "the embedding model has no price",
  no_time_left: "no time was left", store_unavailable: "the store was not reachable", embedding_circuit_open: "the embedding provider's circuit was open", embedding_at_limit: "the embedding provider was at its limit",
  embedding_quota_used_up: "the embedding quota was used up", budget_exceeded: "a budget had no room for the lookup", embedding_too_slow: "the embedding took too long", embedding_failed: "the embedding failed",
  embedding_unusable: "the embedding was not usable", cancelled: "the client disconnected", nothing_stored: "nothing comparable was stored", below_threshold: "nothing was similar enough",
  decisive_words_differ: "a similar question differs in a name, number, unit, negation or other decisive word", ambiguous: "similar questions had different answers", model_not_eligible_now: "the model that answered may not be used now",
};

const RESULTS: Record<string, string> = { hit: "Answered from a similar question", would_hit: "A similar question matched, not used", miss: "No match", abstain: "Declined", bypass: "Not eligible", skipped: "Lookup skipped" };

export const semanticReason = (reason: string) => SEMANTIC_REASONS[reason] ?? label(reason).toLowerCase();

export function semanticText(s: NonNullable<RequestDetail["semantic_cache"]>): string {
  const parts = [RESULTS[s.result] ?? label(s.result)];
  if (s.reason) parts[0] += `: ${semanticReason(s.reason)}`;
  if (s.similarity != null) parts.push(`similarity ${s.similarity.toFixed(3)}`);
  if (s.result === "hit") parts.push(`about ${money(s.saved_micro)} not spent`);
  return parts.join(", ");
}
