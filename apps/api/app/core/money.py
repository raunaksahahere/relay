"""Integer money. One unit is a microdollar (1e-6 USD); floats never enter billing."""

from dataclasses import dataclass
from decimal import Decimal

MICRO = 1_000_000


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
    # An upper bound entered by an administrator, so charges based on it are estimates.
    is_maximum: bool = False

    def cost(self, input_tokens: int, output_tokens: int, cached_tokens: int = 0) -> int:
        """Cost in microdollars, rounded up so sub-microdollar usage is never lost.

        cached_tokens are part of input_tokens."""
        rate_in, rate_out = self.input_micro, self.output_micro
        if self.long_context_threshold is not None and input_tokens > self.long_context_threshold:
            rate_in = self.long_input_micro if self.long_input_micro is not None else rate_in
            rate_out = self.long_output_micro if self.long_output_micro is not None else rate_out
        # No cached rate is known for long prompts, so those pay the full one.
        rate_cached = self.cached_micro if rate_in == self.input_micro else None
        cached = min(max(cached_tokens, 0), max(input_tokens, 0))
        total = (
            (input_tokens - cached) * rate_in
            + cached * (rate_in if rate_cached is None else rate_cached)
            + output_tokens * rate_out
        )
        return -(-total // MICRO)


def micro_to_usd(micro: int) -> str:
    """Exact decimal string, e.g. 1234567 -> '1.234567'."""
    return f"{Decimal(micro) / MICRO:.6f}"


def usd_to_micro(value: Decimal | str) -> int:
    return int((Decimal(value) * MICRO).to_integral_value())
