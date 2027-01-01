"use client";

import Link from "next/link";
import type { ReactNode } from "react";

import { CodeBlock } from "@/components/common";
import { useConfig } from "@/hooks/use-session";
import { curl, javascriptSnippet, pythonSnippet } from "@/lib/snippets";

const C = ({ children }: { children: ReactNode }) => <code className="rounded bg-accent px-1 py-0.5 font-mono text-[0.85em]">{children}</code>;

function Table({ head, rows }: { head: string[]; rows: ReactNode[][] }) {
  return (
    <div className="overflow-x-auto rounded-lg border" tabIndex={0} role="region" aria-label="Table">
      <table className="w-full text-sm">
        <thead><tr className="border-b text-left text-xs text-muted-foreground">{head.map((h) => <th key={h} className="px-3 py-2 font-medium">{h}</th>)}</tr></thead>
        <tbody>{rows.map((r, i) => <tr key={i} className="border-b last:border-0">{r.map((c, j) => <td key={j} className="px-3 py-2 align-top">{c}</td>)}</tr>)}</tbody>
      </table>
    </div>
  );
}

const ERRORS: [number, string, string, string][] = [
  [400, "invalid_request", "A field is missing or malformed", "Fix the request"],
  [400, "unsupported_parameter", "Relay does not support this field, and says so instead of ignoring it", "Remove it"],
  [400, "no_compatible_model", "No model in the policy can serve this request, for example because of its length", "Change the request or the policy"],
  [400, "provider_rejected_request", "The provider refused the request as invalid", "Fix the request"],
  [400, "content_policy_violation", "The provider refused the content", "Do not retry elsewhere"],
  [401, "invalid_api_key", "The key is missing, unknown, expired or revoked", "Check the key"],
  [402, "budget_exceeded", "The highest possible cost does not fit in a budget", "Raise the budget or lower max_tokens"],
  [403, "model_not_allowed", "The key may not use this model", "Use another key or model"],
  [403, "scope_missing", "The key lacks the scope for this endpoint", "Use a key with that scope"],
  [403, "project_not_allowed", "The project has a budget, and this key does not belong to it", "Use a key made for the project"],
  [404, "model_not_found", "No such alias or model in your team", "List the models"],
  [413, "request_too_large", "The body is over the size limit", "Send less"],
  [429, "rate_limit_exceeded", "A requests or tokens limit is used up", "Wait for Retry-After"],
  [429, "request_exceeds_token_limit", "The request alone is larger than the token limit", "Waiting does not help: lower max_tokens"],
  [502, "provider_error", "Every permitted attempt failed", "Retry later"],
  [503, "provider_rate_limited", "All providers are refusing for now", "Wait for Retry-After"],
  [503, "no_eligible_provider", "All providers are down, disabled or have an open circuit", "Retry later"],
  [503, "rate_limiter_unavailable", "Redis cannot be reached, so limits cannot be checked", "Retry later"],
  [503, "accounting_unavailable", "PostgreSQL cannot be reached, so costs cannot be recorded. Keys fail with auth_unavailable", "Retry later"],
  [504, "provider_timeout", "The last provider tried did not answer in time", "It may still have charged for the request"],
  [504, "deadline_exceeded", "The policy deadline passed before an attempt succeeded", "Raise the deadline or allow fewer attempts"],
];

export function DocsPage() {
  const config = useConfig();
  const baseUrl = config.data?.public_api_url ?? "http://localhost:8000";
  const hello = { baseUrl, model: "relay/auto", messages: [{ role: "user", content: "Say hello" }] };
  const sections: { id: string; title: string; body: ReactNode }[] = [
    { id: "quickstart", title: "Quickstart", body: <>
      <ol className="list-decimal space-y-1.5 pl-5"><li>Create an <Link href="/app/keys">API key</Link> and copy it; it is shown once.</li><li>Enable a <Link href="/app/providers">provider</Link>. The demo team already has simulated ones.</li><li>Send a request to <C>relay/auto</C>:</li></ol>
      <CodeBlock title="Terminal" code={curl(hello)} />
    </> },
    { id: "authentication", title: "Authentication", body: <>
      <p>Send the key as a bearer token. Keys belong to a team and can be limited to certain models, scopes and an expiry date. Relay stores only a keyed hash.</p>
      <p>To replace a key without downtime, rotate it with a grace period: both keys work until it ends.</p>
    </> },
    { id: "api", title: "API reference", body: <>
      <Table head={["Endpoint", "Purpose"]} rows={[[<C key="1">POST /v1/chat/completions</C>, "Chat, streamed or not"], [<C key="7">POST /v1/responses</C>, "The same models through the Responses API, streamed or not"], [<C key="8">POST /v1/messages</C>, <>Anthropic&apos;s Messages API, with <C>/v1/messages/count_tokens</C></>], [<C key="6">POST /v1/embeddings</C>, <>Vectors. The key needs the <C>embeddings</C> scope</>], [<C key="2">GET /v1/models</C>, "Models and aliases this key may use"], [<C key="3">GET /health/live</C>, "The process is up"], [<C key="5">GET /health/gateway</C>, "The gateway can serve requests"], [<C key="4">GET /health/ready</C>, "The dashboard API can reach PostgreSQL and Redis"]]} />
      <p>Supported fields of a chat request. Anything else is rejected with <C>unsupported_parameter</C>, so nothing is dropped silently.</p>
      <Table head={["Field", "Notes"]} rows={[[<C key="m">model</C>, <>An alias such as <C>relay/auto</C>, or <C>provider/model</C></>], [<C key="s">messages</C>, <>Roles system, developer, user, assistant, tool. User messages may hold <a href="#images">images</a></>], [<C key="tl">tools</C>, <>Functions the model may ask for, with <C>tool_choice</C> and <C>parallel_tool_calls</C></>], [<C key="rf">response_format</C>, <><C>text</C>, <C>json_object</C> or <C>json_schema</C></>], [<C key="t">temperature</C>, "0 to 2. Models without it are skipped by routing"], [<C key="x">max_tokens</C>, <>Also accepted as <C>max_completion_tokens</C>. Set it: it bounds the budget reservation</>], [<C key="st">stop</C>, "Up to four sequences"], [<C key="str">stream</C>, <>With <C>stream_options.include_usage</C></>], [<C key="n">n</C>, "Only 1"], [<C key="r">relay.strategy</C>, "Overrides the strategy of an alias for this request"], [<C key="c">relay.cache</C>, <><C>default</C>, <C>use</C> or <C>bypass</C></>]]} />
      <p>Answers carry <C>X-Relay-Request-Id</C>, <C>X-Relay-Provider</C>, <C>X-Relay-Model</C>, <C>X-Relay-Fallback-Count</C>, <C>X-Relay-Cache</C>, <C>X-Relay-Latency-Ms</C>, <C>X-RateLimit-Limit</C> and <C>X-RateLimit-Remaining</C>. The body has a <C>relay</C> object with cost and timing; OpenAI clients ignore it.</p>
    </> },
    { id: "python", title: "Python", body: <><p>The official OpenAI SDK works unchanged:</p><CodeBlock title="openai" code={pythonSnippet(hello)} /><p>Relay&apos;s own client in <C>packages/python-sdk</C> adds typed cost and provider fields:</p><CodeBlock title="relay_sdk" code={`from relay_sdk import Relay\n\nwith Relay(api_key="...", base_url="${baseUrl}") as client:\n    answer = client.chat(model="relay/auto", messages=[{"role": "user", "content": "Say hello"}])\n    print(answer.content, answer.provider, answer.cost)`} /></> },
    { id: "javascript", title: "JavaScript", body: <><CodeBlock title="openai" code={javascriptSnippet(hello)} /><p>Call Relay from a server. A key in browser code is public.</p></> },
    { id: "streaming", title: "Streaming", body: <>
      <CodeBlock title="openai for Python" code={pythonSnippet({ ...hello, stream: true })} />
      <p>Relay can switch providers until the first piece of text is sent. After that it cannot: a second model would not continue the same answer. If the provider fails midway, the stream ends with an <C>error</C> event with the code <C>stream_interrupted</C> and without <C>[DONE]</C>. Treat a stream without <C>[DONE]</C> as incomplete.</p>
      <p>Closing the connection cancels the provider call.</p>
    </> },
    { id: "responses", title: "Responses API", body: <>
      <CodeBlock title="openai for Python" code={pythonSnippet({ ...hello, endpoint: "responses", input: [{ role: "user", content: "Say hello" }], stream: true })} />
      <p>Relay uses the provider&apos;s own Responses API where the model has one, and translates to its other API where it does not. <C>X-Relay-Upstream-Api</C> says which. Routing, limits, budgets and fallback are the same as for chat.</p>
      <Table head={["Works", "Refused, with the reason"]} rows={[["Text, images, instructions, function tools and their results", <><C>previous_response_id</C>, <C>conversation</C>, <C>background</C> and <C>store: true</C>: Relay keeps no responses</>], [<>JSON and JSON schema through <C>text.format</C></>, "Hosted tools such as web search, code interpreter and MCP"], [<><C>reasoning.effort</C>, on models that have it</>, "Files, audio and image links"]]} />
      <p>Send the whole conversation each time: append the <C>output</C> items of the last answer to your next <C>input</C>. Encrypted reasoning can only be read by the model that wrote it, so a request that carries it stays with that model.</p>
      <p>A stream is a series of named events that ends with <C>response.completed</C>, <C>response.incomplete</C> or <C>response.failed</C>. There is no <C>[DONE]</C>. Without one of the three the answer is incomplete.</p>
    </> },
    { id: "messages", title: "Messages API and coding agents", body: <>
      <CodeBlock title="anthropic for Python" code={`from anthropic import Anthropic\n\nclient = Anthropic(base_url="${baseUrl}", api_key="relay_sk_...")\nanswer = client.messages.create(\n    model="anthropic-sim/sim-claude-small", max_tokens=100,\n    messages=[{"role": "user", "content": "Say hello"}],\n)`} />
      <p>For Anthropic models Relay passes requests and answers on unchanged. For others it translates where nothing is lost, and refuses the rest with the reason.</p>
      <p><C>relay launch claude --model …</C> starts Claude Code, Codex, OpenCode or pi through Relay, with a key of its own and a budget. <C>--preview</C> shows the settings first. Your own configuration of the agent is never changed. This was tested with simulated programs, not with the real agents.</p>
    </> },
    { id: "images", title: "Images", body: <>
      <CodeBlock title="openai for Python" code={pythonSnippet({ ...hello, messages: [{ role: "user", content: [{ type: "text", text: "What is this?" }, { type: "image_url", image_url: { url: "data:image/png;base64,YOUR_IMAGE" } }] }] })} />
      <p>Both chat and Responses take PNG and JPEG images as data URLs: by default up to 10 per request, 5 MB each and 14 MB together. Relay never fetches a link, so send the image itself.</p>
      <p>Only models marked for image input are used, also on fallback. Relay reads the size and type of an image and does not store, log or cache it. The provider that answers receives it, and its own terms apply.</p>
      <p>A budget reserves the most an image can cost on that model. Without a known upper limit, a model with a price takes no images.</p>
    </> },
    { id: "tools", title: "Tools and structured output", body: <>
      <p>Send <C>tools</C> as with OpenAI. Relay returns the calls the model asks for and never runs them: run them yourself, append the answer and one <C>tool</C> message per call, and ask again. Arguments are written by a model, so check them.</p>
      <p><C>response_format</C> asks for a JSON object or for a JSON schema. Relay passes it to the provider and does not check the answer.</p>
      <p>Only models marked as capable are used, also on fallback. <Link href="/app/providers">The Providers page</Link> shows what each can do; a model you add starts with tools and structured output off.</p>
    </> },
    { id: "embeddings", title: "Embeddings", body: <>
      <CodeBlock title="openai for Python" code={`vectors = client.embeddings.create(model="openai-sim/sim-embed", input=["first", "second"])`} />
      <p>Vectors of different models cannot be compared, so an alias never changes the embedding model on fallback. Only input tokens are billed.</p>
    </> },
    { id: "prompts", title: "Prompt templates", body: <>
      <p>A <Link href="/app/prompts">prompt</Link> is written once and run by name. Published versions never change; a label such as <C>production</C> says which one is used, and can go back.</p>
      <CodeBlock title="Body of a request" code={`{\n  "model": "relay/auto",\n  "max_tokens": 200,\n  "relay": {"prompt": {"name": "support", "label": "production", "variables": {"question": "Where is my order?"}}}\n}`} />
      <p>The answer names the version in <C>X-Relay-Prompt</C>. Values are put in once and never read as a template.</p>
    </> },
    { id: "sessions", title: "Sessions and projects", body: <>
      <p>Three optional headers group requests: <C>X-Relay-Session-Id</C>, <C>X-Relay-Project</C> and <C>X-Relay-End-User</C>. See them under <Link href="/app/sessions">Sessions</Link> and in Analytics. End users are stored as a keyed digest, never as sent.</p>
      <p>Headers are labels, not proof. To hold a project to its own <Link href="/app/budgets">budget</Link>, make keys that belong to it.</p>
    </> },
    { id: "controls", title: "Guardrails, tools and policy files", body: <>
      <p><Link href="/app/guardrails">Guardrails</Link> look for patterns in requests and answers. They do not understand text, so start with a preview. While a rule that redacts or blocks answers is enforced, streams arrive in one piece.</p>
      <p><Link href="/app/tools">Tools</Link> of servers that the operator approved are granted one by one. Keys need the scope <C>tools</C>. Treat what a tool returns as text from a stranger.</p>
      <p>A <Link href="/app/policy">policy file</Link> holds routing, guardrails, limits and budgets. An import shows what it changes before it does.</p>
    </> },
    { id: "errors", title: "Error codes", body: <><p>Errors have the OpenAI shape: <C>{'{"error": {"message", "type", "param", "code"}}'}</C>.</p><Table head={["Status", "Code", "Meaning", "What to do"]} rows={ERRORS.map(([s, c, m, d]) => [s, <C key={c}>{c}</C>, m, d])} /></> },
    { id: "rate-limits", title: "Rate limits", body: <><p>Limits are token buckets that refill continuously, for the team and for each key. A request has to pass both. Tokens are counted as estimated input plus <C>max_tokens</C> first and corrected when the real usage is known.</p><p>A <C>429</C> with <C>Retry-After</C> says how long to wait; the OpenAI SDK does so by itself. Cached answers count as requests too.</p></> },
    { id: "routing", title: "Routing", body: <><p>A <Link href="/app/routing">policy</Link> is an alias with a list of models and a strategy. Relay first drops models that cannot serve the request, then orders the rest:</p><Table head={["Strategy", "Starts with"]} rows={[["Priority", "The first in the list"], ["Lowest cost", "The lowest estimate for this request"], ["Lowest latency", "The fastest in recent traffic"], ["Balanced", "The best weighted score of cost, latency, errors and availability"], ["Weighted round robin", "Each in proportion to its weight"]]} /></> },
    { id: "fallback", title: "Retries and fallback", body: <>
      <Table head={["Failure", "Same provider again?", "Next provider?"]} rows={[["Server error, connection refused", "Yes, with backoff", "Yes"], ["Provider rate limit", "Yes, after the wait it asks for, if short", "Yes"], ["Timeout, connection lost", "No: it may have done the work", "Yes, unless the policy says no"], ["Wrong credentials", "No", "Yes"], ["Invalid request, content policy", "No", "No"], ["Failure after streaming began", "No", "No"]]} />
      <p>After repeated failures the circuit of a provider opens and it is skipped. When the open period ends, single probes decide whether it closes. Try all of it in the <Link href="/app/lab">Failover Lab</Link>.</p>
    </> },
    { id: "costs", title: "Costs and budgets", body: <>
      <p>Before a call, Relay reserves the highest price it could have: estimated input plus <C>max_tokens</C> of output. Afterwards it charges the usage the provider reports and releases the rest. A budget is refused when the reservation does not fit, so parallel requests cannot overspend it together.</p>
      <Table head={["Charge", "Meaning"]} rows={[["Metered", "Calculated from usage the provider reported"], ["Estimated", "A stream broke off; calculated from what arrived"], ["Unknown", "After a timeout the provider may have charged; the full reservation is kept"]]} />
      <p>Answers from the exact cache cost nothing. One from the semantic cache costs its lookup. Estimated savings are shown apart and never subtracted from spending.</p>
      <p><Link href="/app/analytics?view=costs">Analytics, Costs</Link> shows what was spent on what, why it changed, and a forecast from past days. Often there is none: with a short, sparse or freshly changed history the page says so and shows what was spent instead. The forecast knows no seasons.</p>
    </> },
    { id: "simulations", title: "Simulations", body: <>
      <p>Before you change a policy, <Link href="/app/routing?view=simulations">simulate</Link> it: Relay replays the decisions of past requests under the new one. No provider is called and nothing live changes.</p>
      <p>Costs are estimates that assume every model uses the same tokens. Requests the new policy could not serve are counted as lost, not as saved. You can add what it would cost if other models wrote less or more. Nothing is said about the quality of answers.</p>
    </> },
    { id: "semantic-cache", title: "Semantic cache (experimental)", body: <>
      <p>This feature is experimental and off by default. An administrator can allow stored answers for similar questions under <Link href="/app/settings">Settings, Cache</Link>. A request takes part only if it asks to:</p>
      <CodeBlock title="Body of a request" code={`{\n  "model": "relay/faq",\n  "temperature": 0,\n  "messages": [{"role": "user", "content": "How do I reset a password?"}],\n  "relay": {"semantic_cache": true}\n}`} />
      <p><C>X-Relay-Semantic-Cache</C> says what happened: <C>hit</C>, <C>would_hit</C> while observing, <C>miss</C>, <C>abstain</C>, <C>bypass</C> or <C>skipped</C>. Only single questions in plain English without tools, sessions or streaming are looked up, and each lookup is billed.</p>
      <p>A stored answer can be the wrong one. Similarity alone is not enough, so the words that matter must agree too, and nearly all paraphrases are missed: in a test with one embedding model it found none of 161. It matched none of 250 lookalikes wrongly, which does not prove that it never will, and no person reviewed the labels of that test.</p>
      <p>How much it finds depends on your questions, and lookups can cost more than they save. Observe first, compare the matches with the fresh answers, and serve only if they were right. Turn it off if little matches, and use it for public questions with lasting answers.</p>
    </> },
    { id: "operations", title: "Operations", body: <>
      <p>Requests run in the gateway, a service of its own. If the dashboard API is down, <C>/v1</C> keeps answering. If the gateway is down, <C>/v1</C>, the Playground and the Failover Lab answer <C>503</C> and the dashboard keeps working.</p>
      <Table head={["Task", "How"]} rows={[["Change configuration", "Save it here. It applies to the next request on every gateway, and so does revoking a key. Nothing restarts"], ["Back up", <>Dump PostgreSQL and keep <C>.env</C> with the dump: without its keys, API keys and provider credentials cannot be used</>], ["Upgrade", <>Back up, update the checkout, then <C>make up</C>. Existing keys, budgets and history are kept</>], ["Roll back the engine", <>Set <C>RELAY_GATEWAY_ENGINE=python</C> in <C>.env</C> and run <C>make up</C>. Both engines share all data</>]]} />
    </> },
    { id: "providers", title: "Providers", body: <>
      <p>Add one under <Link href="/app/providers/new">Providers, Add provider</Link>: OpenAI, Anthropic, Gemini, Groq, Mistral, DeepSeek, OpenRouter, Together, Azure OpenAI, Amazon Bedrock, Ollama, vLLM, LM Studio, or any other server that speaks the OpenAI protocol. Relay checks the address, the key and the model list first. That is free; sending a real request is a separate button.</p>
      <p>You can add the same provider several times, for example with two keys or regions. Each one has its own name, such as <C>groq-eu</C>, and its models are asked for as <C>groq-eu/model</C>.</p>
      <p>What a model can do and what it costs come from the provider, its documentation or you, and the page says which. A model without a price cannot be used, so spending is never counted as zero by mistake. To compare answers side by side, use <Link href="/app/playground">Compare in the Playground</Link>.</p>
    </> },
    { id: "ollama", title: "Ollama setup", body: <>
      <ol className="list-decimal space-y-1.5 pl-5"><li>Start Ollama and pull a model: <C>ollama pull qwen3:4b</C></li><li>Open <Link href="/app/providers">Providers</Link>, open Ollama and set its URL on the Configuration tab.</li><li>On the Models tab, look for new models and add the ones you want. Then enable the provider.</li></ol>
      <p>If Relay runs in Docker and Ollama on the host, use <C>http://host.docker.internal:11434</C>. Ollama listens on 127.0.0.1 only by default, which containers cannot reach; start it with <C>OLLAMA_HOST=0.0.0.0</C> and keep the port closed to the outside.</p>
    </> },
    { id: "troubleshooting", title: "Troubleshooting", body: <Table head={["Symptom", "Likely cause"]} rows={[["402 while money is left", "The reservation, not the likely cost, must fit. Set a realistic max_tokens"], ["503 no_eligible_provider", "Open the request in the logs: the routing tab says why each model was excluded"], ["503 service_unreachable or gateway_unavailable", "The gateway is not running or cannot reach PostgreSQL or Redis; /health/gateway names which"], ["A provider stays “down”", "Test it on the Providers page; the message comes from the provider"], ["429 right after start", "A burst smaller than your parallelism; raise the burst"], ["Cache never hits", "Only temperature 0 is cached by default, or requests with relay.cache set to use"]]} /> },
  ];
  return (
    <div className="mx-auto flex max-w-6xl gap-14 px-5 py-10">
      <nav aria-label="Documentation sections" className="sticky top-10 hidden h-fit w-44 shrink-0 text-sm lg:block"><ul className="space-y-1.5">{sections.map((s) => <li key={s.id}><a href={`#${s.id}`} className="text-muted-foreground hover:text-foreground">{s.title}</a></li>)}</ul></nav>
      <main className="min-w-0 flex-1"><h1 className="text-3xl font-semibold tracking-tight">Documentation</h1>
        {sections.map((s) => <section key={s.id} id={s.id} className="max-w-3xl scroll-mt-6 space-y-4 pt-12 leading-relaxed [&_li_a]:text-primary [&_li_a]:underline [&_p_a]:text-primary [&_p_a]:underline"><h2 className="text-xl font-semibold tracking-tight">{s.title}</h2>{s.body}</section>)}
      </main>
    </div>
  );
}
