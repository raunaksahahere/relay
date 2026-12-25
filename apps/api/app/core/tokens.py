"""Token estimation used before a provider reports real usage.

No tokenizer is bundled: every vendor uses a different one and they change between
models. Two bytes per token over-counts ordinary text for current tokenizers, which is
the safe direction for reservations, quotas and context-window checks.
"""

from collections.abc import Iterable

BYTES_PER_TOKEN = 2
MESSAGE_OVERHEAD = 8


def estimate_text(text: str) -> int:
    return -(-len(text.encode("utf-8", "surrogatepass")) // BYTES_PER_TOKEN)


def estimate_messages(contents: Iterable[str]) -> int:
    return sum(estimate_text(c) + MESSAGE_OVERHEAD for c in contents) + MESSAGE_OVERHEAD
