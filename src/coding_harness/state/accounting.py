"""Exact decimal budget accounting. Estimates never masquerade as provider invoices."""

from decimal import Decimal, localcontext

from coding_harness.contracts.types import ModelBudgetProfile, ModelRequestRecord, Usage


def money(value: Decimal) -> str:
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def maximum_cost(profile: ModelBudgetProfile, inputs: int, outputs: int) -> str | None:
    price = profile.price
    if price is None:
        return None
    with localcontext() as context:
        context.prec = 60
        rate = max(
            Decimal(price.input_per_million),
            Decimal(price.cached_input_per_million or price.input_per_million),
        )
        return money((inputs * rate + outputs * Decimal(price.output_per_million)) / 1000000)


def priced_usage(profile: ModelBudgetProfile, usage: Usage) -> Usage:
    price = profile.price
    cost = None
    if price is not None and usage.input_tokens is not None and usage.output_tokens is not None:
        cached = usage.cached_input_tokens
        if price.cached_input_per_million is None:
            cached = 0  # This explicit rate profile applies the input rate to all input tokens.
        if cached is not None and 0 <= cached <= usage.input_tokens:
            with localcontext() as context:
                context.prec = 60
                cost = money(
                    (
                        (usage.input_tokens - cached) * Decimal(price.input_per_million)
                        + cached
                        * Decimal(price.cached_input_per_million or price.input_per_million)
                        + usage.output_tokens * Decimal(price.output_per_million)
                    )
                    / 1000000
                )
    return usage.model_copy(
        update={
            "cost": float(cost) if cost is not None else None,
            "cost_usd": cost,
            "cost_source": "configured_price" if cost is not None else "unknown",
            "price_revision": price.revision if price is not None else None,
        }
    )


def settle(
    record: ModelRequestRecord, usage: Usage, *, completed: bool, error_code: str | None = None
) -> ModelRequestRecord:
    profile = record.reservation.profile
    reported = priced_usage(profile, usage)
    known_tokens = (
        usage.input_tokens + usage.output_tokens
        if usage.input_tokens is not None and usage.output_tokens is not None
        else None
    )
    metered = usage.source == "provider" and (completed or error_code == "MODEL_STOP_LENGTH")
    accounted_tokens = (
        known_tokens
        if metered and known_tokens is not None
        else max(record.reservation.tokens, (usage.input_tokens or 0) + (usage.output_tokens or 0))
    )
    with localcontext() as context:
        context.prec = 60
        accounted_cost: str | None
        if metered and reported.cost_usd is not None:
            accounted_cost = reported.cost_usd
        else:
            worst = maximum_cost(
                profile,
                max(record.reservation.inputs, usage.input_tokens or 0),
                max(record.reservation.outputs, usage.output_tokens or 0),
            )
            accounted_cost = (
                money(
                    max(
                        Decimal(record.accounted_cost_usd or "0"),
                        Decimal(worst or "0"),
                    )
                )
                if worst is not None
                else None
            )
    return record.model_copy(
        update={
            "status": "SETTLED" if completed else "FAILED",
            "usage": reported,
            "accounted_tokens": accounted_tokens,
            "accounted_cost_usd": accounted_cost,
            "error_code": error_code,
        }
    )
