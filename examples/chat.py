"""One request, one stream, and what they cost. Needs RELAY_API_KEY."""

from relay_sdk import BudgetExceededError, RateLimitError, Relay

messages = [{"role": "user", "content": "Why do retries need a budget? One sentence."}]

with Relay() as client:
    print("Models:", ", ".join(m.id for m in client.models()))
    try:
        answer = client.chat("relay/auto", messages, max_tokens=200)
        print(answer.content)
        print(
            f"{answer.provider}/{answer.model}, {answer.usage.total_tokens} tokens, ${answer.cost}"
        )

        for chunk in client.stream("relay/auto", messages, max_tokens=200):
            print(chunk.content, end="", flush=True)
            if chunk.response:
                r = chunk.response
                print(f"\nfirst token after {r.ttft_ms} ms, {r.latency_ms} ms in total, ${r.cost}")
    except RateLimitError as e:
        print(f"Slow down: try again in {e.retry_after} s")
    except BudgetExceededError as e:
        print("Out of budget:", e.message)
