"""Dated reference rates, not an invoice or account-specific price discovery."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

CATALOG_VERSION = "2026-11-14"


@dataclass(frozen=True)
class PriceReference:
    input_usd: str
    output_usd: str
    threshold: int | None = None
    long_input_usd: str | None = None
    long_output_usd: str | None = None
    introductory_until: date | None = None
    subsequent_input_usd: str | None = None
    subsequent_output_usd: str | None = None

    def rates(self, input_tokens: int, *, today: date | None = None) -> tuple[Decimal, Decimal]:
        if input_tokens < 0:
            raise ValueError("Token count cannot be negative")
        if self.introductory_until and (today or date.today()) > self.introductory_until:
            return Decimal(self.subsequent_input_usd), Decimal(self.subsequent_output_usd)
        if self.threshold is not None and input_tokens > self.threshold:
            return Decimal(self.long_input_usd), Decimal(self.long_output_usd)
        return Decimal(self.input_usd), Decimal(self.output_usd)


_GEMINI_FRONTIER = PriceReference("2", "10", introductory_until=date(2026, 11, 30),
    subsequent_input_usd="4", subsequent_output_usd="20")

PRICES = {
    "mistral-small-latest": PriceReference("0.15", "0.60"),
    "mistral-medium-3-5": PriceReference("1.50", "7.50"),
    "mistral-large-4-0": PriceReference("0.70", "2.10"),
    "claude-sonnet-5-5": PriceReference("2", "10"),
    "claude-opus-5-5": PriceReference("4", "20"),
    "claude-fable-5-2": PriceReference("8", "40"),
    "gemini-4-hydrogen": PriceReference("1.50", "7.50"),
    "gemini-4-argon": _GEMINI_FRONTIER,
    "gemini-4-carbon": _GEMINI_FRONTIER,
    "gpt-6-astra": PriceReference("10", "50", threshold=272_000, long_input_usd="20", long_output_usd="75"),
    "gpt-6.1-terra": PriceReference("1", "5", threshold=272_000, long_input_usd="2", long_output_usd="7.50"),
    "gpt-6.1-sol": PriceReference("2", "10", threshold=272_000, long_input_usd="4", long_output_usd="15"),
}


def pricing_caption(model: str, budget: int, *, today: date | None = None) -> str:
    reference = PRICES.get(model)
    if reference is None:
        return "Legacy model: verify current pricing and availability with the provider."
    input_rate, output_rate = reference.rates(0, today=today)
    text = f"Reference USD per 1M tokens: input ${input_rate}, output ${output_rate}."
    if reference.threshold is not None:
        text += (f" Above {reference.threshold:,} input tokens, the entire request uses "
                 f"${reference.long_input_usd} input / ${reference.long_output_usd} output rates.")
        if budget > reference.threshold:
            text += " This budget permits crossing that threshold."
    if reference.introductory_until and (today or date.today()) <= reference.introductory_until:
        text += f" Introductory rates end {reference.introductory_until.isoformat()}."
    return text + " Excludes caching discounts, service-tier changes and taxes; provider billing is authoritative."
