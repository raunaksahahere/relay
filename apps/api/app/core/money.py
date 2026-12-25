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

    def cost(self, input_tokens: int, output_tokens: int) -> int:
        """Cost in microdollars, rounded up so sub-microdollar usage is never lost."""
        rate_in, rate_out = self.input_micro, self.output_micro
        if self.long_context_threshold is not None and input_tokens > self.long_context_threshold:
            rate_in = self.long_input_micro if self.long_input_micro is not None else rate_in
            rate_out = self.long_output_micro if self.long_output_micro is not None else rate_out
        total = input_tokens * rate_in + output_tokens * rate_out
        return -(-total // MICRO)


def micro_to_usd(micro: int) -> str:
    """Exact decimal string, e.g. 1234567 -> '1.234567'."""
    return f"{Decimal(micro) / MICRO:.6f}"


def usd_to_micro(value: Decimal | str) -> int:
    return int((Decimal(value) * MICRO).to_integral_value())
