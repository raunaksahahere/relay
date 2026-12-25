"""Many requests at once, and where each of them was answered. Needs RELAY_API_KEY."""

import asyncio
from collections import Counter

from relay_sdk import AsyncRelay, RelayError


async def main() -> None:
    async with AsyncRelay() as client:
        calls = [
            client.chat("relay/auto", [{"role": "user", "content": f"Question {i}"}], max_tokens=50)
            for i in range(20)
        ]
        results = await asyncio.gather(*calls, return_exceptions=True)
    answers = [r for r in results if not isinstance(r, BaseException)]
    failures = [r for r in results if isinstance(r, RelayError)]
    print("Answered by:", dict(Counter(a.provider for a in answers)))
    print("Total cost: $", sum(a.cost for a in answers), sep="")
    print("Failed:", [str(f) for f in failures])


asyncio.run(main())
