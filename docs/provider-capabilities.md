# Provider capabilities

What Relay 0.3.0 can do with each provider, and how that was tested. 2026-12-28.

| Provider | Chat | Streaming | Tools | Forced tool | Parallel tools | JSON mode | JSON schema | Embeddings | Model list |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| [OpenAI](providers/openai.md) | Fixture | Fixture | Fixture | Fixture | Fixture | Fixture | Fixture | Fixture | Fixture |
| [Anthropic](providers/anthropic.md) | Fixture | Fixture | Fixture | Fixture | Fixture | – | Fixture | – | Fixture |
| [Google Gemini](providers/gemini.md) | Fixture | Fixture | Fixture | Fixture | ? | Fixture | Fixture | Fixture | Fixture |
| [Groq](providers/groq.md) | Fixture | Fixture | Fixture | Fixture | Fixture | Fixture | Fixture | – | Fixture |
| [Mistral](providers/mistral.md) | Fixture | Fixture | Fixture | Fixture | Fixture | Fixture | Fixture | Fixture | Fixture |
| [DeepSeek](providers/deepseek.md) | Fixture | Fixture | Fixture | Fixture | ? | Fixture | – | – | Fixture |
| [Together AI](providers/together.md) | Fixture | Fixture | Fixture | ? | ? | Fixture | Fixture | Implemented | Implemented |
| [OpenRouter](providers/openrouter.md) | Fixture | Fixture | Fixture | Fixture | ? | Fixture | Fixture | Fixture | Fixture |
| [Ollama](providers/ollama.md) | **Live** | **Live** | **Live** | – | ? | Fixture | **Live** | Fixture | **Live** |
| [vLLM](providers/vllm.md) | Fixture | Fixture | Fixture | Fixture | Fixture | Fixture | Fixture | Fixture | Fixture |
| [LM Studio](providers/lm-studio.md) | Fixture | Fixture | Fixture | ? | ? | ? | Fixture | Fixture | Fixture |
| [OpenAI-compatible](providers/openai-compatible.md) | Local | Local | Local | Fixture | ? | Fixture | Local | Local | Local |

| Word | Meaning |
| --- | --- |
| **Live** | Live provider tested: a real server answered in this check |
| Local | Local integration tested: a running Relay stack called Relay's simulated model server over HTTP |
| Fixture | Fixture tested: a local server replayed the provider's documented format. It shows that Relay follows the documentation, not that the service does |
| Implemented | The code exists and shares a tested path, but no test names this combination |
| – | Unsupported: the provider or Relay cannot do it. The request is refused, or goes to another model |
| ? | Unknown: not documented by the provider. Relay treats it as unsupported until you override it |

**No hosted provider has been tested live.** No API keys were available. Do one billed test request
after you add a provider ([guide](guides/adding-a-provider.md)).

The table is about providers. What one *model* can do is on its page in Relay, with the source of
each fact, and can be less: for example, only one catalogued OpenAI model takes tools.

## Combinations

| | JSON schema while streaming | JSON schema with tools |
| --- | --- | --- |
| Groq | refused | refused |
| Gemini | yes | refused |
| Others with JSON schema | yes | yes |

## Not supported with any provider

Images, audio, video, files, the Responses API, batches, and running tools.
