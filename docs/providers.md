# Providers

Open **Providers → Add provider**, choose one, enter its key or address, run the free check and pick
models. The [guide](guides/adding-a-provider.md) goes through it.

| Hosted, needs an API key | Self-hosted | Anything else |
| --- | --- | --- |
| [OpenAI](providers/openai.md), [Anthropic](providers/anthropic.md), [Google Gemini](providers/gemini.md), [Groq](providers/groq.md), [Mistral](providers/mistral.md), [DeepSeek](providers/deepseek.md), [Together AI](providers/together.md), [OpenRouter](providers/openrouter.md) | [Ollama](providers/ollama.md), [vLLM](providers/vllm.md), [LM Studio](providers/lm-studio.md) | [OpenAI-compatible endpoint](providers/openai-compatible.md) |

What has been tested, and against what, is in [provider capabilities](provider-capabilities.md).
**No hosted provider has been tested live**: no API keys were available.

## Words

| | |
| --- | --- |
| Preset | A provider Relay knows: its address, sign-in, differences and documented models |
| Deployment | One connection of your team: a preset, an address, a key, limits and models. You can have several of the same preset, for example two accounts or regions |
| Deployment ID | The name clients use: `<deployment ID>/<model>`. Fixed once created |

## Capabilities

Each model says what it can do, and where that knowledge comes from. Routing skips a model for a
request it cannot serve, and **unknown means no**. When sources disagree, the first wins:

1. **Admin**: you set it on the model.
2. **Live**: seen in a real request to this deployment.
3. **Discovery**: the provider's model list.
4. **Documentation**: the provider's published documentation.
5. **Fixture**, then **unknown**.

Change a value under **Models → Edit**. **Undo** goes back to what the other sources say.

## Simulated providers

The demo, the tests and the Failover Lab use providers that run inside Relay and answer by rule.
Every answer is marked simulated. Turn them off with `RELAY_MOCK_PROVIDERS_ENABLED=false`.

## Python engine

The previous engine (`RELAY_GATEWAY_ENGINE=python`) serves OpenAI, Anthropic, Ollama and simulated
deployments only. It skips the others with the reason `engine_unsupported`. See
[what that means for a rollback](deployment.md#switching-engines).
