# Provider capabilities

What Relay 0.5.0 can do with each provider, and how that was tested. 2026-12-29.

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
| [Azure OpenAI](providers/azure-openai.md) | Fixture | Fixture | Fixture | Fixture | Fixture | Fixture | Fixture | Implemented | – |
| [Amazon Bedrock](providers/bedrock.md) | Fixture | Fixture | Fixture | Fixture | ? | Fixture | Fixture | – | – |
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
each fact, and can be less: for example, the catalogued OpenAI models differ in the reasoning efforts they take.

## Endpoints, images and reasoning

| Provider | `/v1/chat/completions` | `/v1/responses` | Images | `reasoning.effort` |
| --- | --- | --- | --- | --- |
| OpenAI | native; the Responses API for models whose tools need it | **native** | Fixture | Fixture, values per model |
| Anthropic | translated | translated | Fixture | – |
| Google Gemini | translated | translated, without tools | Fixture | – |
| Ollama | translated, **Live** | translated, **Live** | **Live**, text first | – |
| OpenAI-compatible | native | translated; native if switched on | Implemented, off until switched on | with the native API |
| Azure OpenAI | native | translated; native for models marked for it | Implemented, per model | with the native API |
| Groq, Mistral, DeepSeek, Together AI, OpenRouter, Amazon Bedrock, vLLM, LM Studio | native | translated | – | – |
| Simulated providers | native | native and translated | accepted; they answer that they cannot see | yes |

*Native*: the provider's API of the same kind is called. *Translated*: Relay converts request, answer and stream, and
refuses what cannot be expressed. Streaming, structured output and tools work on both endpoints as far as the first table
says, with the exceptions here. "–" for images means that Relay does not send them, even where the vendor has models that take them:
Relay has not been checked against that vendor's format and prices.

More: [the Responses API](guides/responses-api.md), [images](guides/images.md).

## Combinations

| | JSON schema while streaming | JSON schema with tools |
| --- | --- | --- |
| Groq | refused | refused |
| Gemini | yes | refused |
| Others with JSON schema | yes | yes |

## Not supported with any provider

Audio, video, files, image generation, stored responses and conversations, built-in tools such as web search, batches, and
running tools.
