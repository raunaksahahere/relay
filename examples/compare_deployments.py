"""The same prompt to several deployments at once, with time and cost of each.

    uv run python ../../examples/compare_deployments.py openai-sim/sim-gpt-small ollama-sim/sim-llama

Every answer is a request of its own, charged and recorded separately.
"""

import asyncio
import sys

from relay_sdk import AsyncRelay, RelayError

PROMPT = [{"role": "user", "content": "In one sentence: what does a circuit breaker do?"}]


async def ask(client: AsyncRelay, model: str) -> str:
    try:
        answer = await client.chat(model, PROMPT, max_tokens=80, cache="bypass")
    except RelayError as error:
        return f"{model}\n  failed: {error}"
    return f"{model}\n  {answer.latency_ms:.0f} ms, ${answer.cost} ({answer.cost_status})\n  {answer.content}"


async def main(models: list[str]) -> None:
    async with AsyncRelay() as client:
        for line in await asyncio.gather(*(ask(client, m) for m in models)):
            print(line)


asyncio.run(main(sys.argv[1:] or ["openai-sim/sim-gpt-small", "anthropic-sim/sim-claude-small"]))
