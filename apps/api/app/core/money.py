"""Integer money. One unit is a microdollar (1e-6 USD); floats never enter billing."""

from dataclasses import dataclass
from decimal import Decimal

MICRO = 1_000_000
# No provider that charges for cache writes caches a prompt shorter than this.
SHORTEST_CACHED = 1024


@dataclass(frozen=True, slots=True)
class Price:
    """Prices are microdollars per million tokens, i.e. $0.10/MTok == 100_000."""

    version: int
    input_micro: int
    output_micro: int
    long_context_threshold: int | None = None
    long_input_micro: int | None = None
    long_output_micro: int | None = None
    cached_micro: int | None = None
    # What writing input to the provider's cache costs, as a percentage of the input price.
    cache_write_percent: int = 100
    # An upper bound entered by an administrator, so charges based on it are estimates.
    is_maximum: bool = False

    def cost(self, input_tokens: int, output_tokens: int) -> int:
        """The most these tokens can cost. A provider may write the whole prompt to its cache."""
        written = input_tokens if input_tokens >= SHORTEST_CACHED else 0
        return self.charge(input_tokens, output_tokens, 0, written)

    def charge(
        self, input_tokens: int, output_tokens: int, cached_tokens: int, written_tokens: int
    ) -> int:
        """Cost in microdollars, rounded up so sub-microdollar usage is never lost.

        cached_tokens and written_tokens are parts of input_tokens."""
        rate_in, rate_out = self.input_micro, self.output_micro
        if self.long_context_threshold is not None and input_tokens > self.long_context_threshold:
            rate_in = self.long_input_micro if self.long_input_micro is not None else rate_in
            rate_out = self.long_output_micro if self.long_output_micro is not None else rate_out
        # No cached rate is known for long prompts, so those pay the full one.
        rate_cached = self.cached_micro if rate_in == self.input_micro else None
        cached = min(max(cached_tokens, 0), max(input_tokens, 0))
        written = min(max(written_tokens, 0), max(input_tokens - cached, 0))
        total = 100 * (
            (input_tokens - cached) * rate_in
            + cached * (rate_in if rate_cached is None else rate_cached)
            + output_tokens * rate_out
        )
        total += written * rate_in * (self.cache_write_percent - 100)
        return -(-total // (100 * MICRO))


def micro_to_usd(micro: int) -> str:
    """Exact decimal string, e.g. 1234567 -> '1.234567'."""
    return f"{Decimal(micro) / MICRO:.6f}"


def usd_to_micro(value: Decimal | str) -> int:
    return int((Decimal(value) * MICRO).to_integral_value())
