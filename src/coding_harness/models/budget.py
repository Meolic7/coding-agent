"""Conservative pre-dispatch reservations using explicit capacity and dated price profiles."""

import hashlib
from datetime import date
from decimal import Decimal

from coding_harness.contracts.errors import HarnessError
from coding_harness.contracts.types import (
    Budget,
    ErrorInfo,
    ModelBudgetProfile,
    ModelPrice,
    ModelRequest,
    ModelReservation,
    content_hash,
    utc_now,
)
from coding_harness.models.configuration import ResolvedModel, invalid
from coding_harness.models.openai_compatible import request_body
from coding_harness.state.accounting import maximum_cost


class ModelBudgetPlanner:
    def __init__(self, settings: ResolvedModel, price: ModelPrice | None) -> None:
        if price is not None and price.model != settings.model:
            raise invalid("MODEL_PRICE_MISMATCH")
        self.settings = settings
        self.profile = ModelBudgetProfile(
            model=settings.model,
            endpoint_hash=content_hash(settings.base_url),
            configuration_hash=settings.identity_hash,
            context_window_tokens=settings.config.context_window_tokens,
            max_output_tokens=settings.config.max_output_tokens,
            output_token_field=settings.config.output_token_field,
            price=price,
        )
        self._validate_price()

    def _validate_price(self) -> None:
        price = self.profile.price
        if price is not None and not (
            date.fromisoformat(price.valid_from)
            <= utc_now().date()
            <= date.fromisoformat(price.valid_until)
        ):
            raise invalid("MODEL_PRICE_NOT_CURRENT")

    def validate_budget(self, budget: Budget) -> None:
        self._validate_price()
        if budget.max_total_tokens is None:
            raise invalid("MODEL_TOKEN_BUDGET_REQUIRED")
        profile = self.profile
        code = None
        if profile.context_window_tokens + profile.max_output_tokens > budget.max_total_tokens:
            code = "MODEL_TOKEN_BUDGET"
        if budget.max_cost_usd is not None:
            cost = maximum_cost(profile, profile.context_window_tokens, profile.max_output_tokens)
            if cost is None:
                raise invalid("MODEL_PRICE_REQUIRED")
            if Decimal(cost) > Decimal(budget.max_cost_usd):
                code = "MODEL_COST_BUDGET"
        if code is not None:
            raise HarnessError(
                ErrorInfo(
                    code=code, layer="budget", message="Insufficient model reservation budget"
                )
            )

    def prepare(self, request: ModelRequest) -> ModelReservation:
        self._validate_price()
        body = request_body(request, self.settings)
        return ModelReservation(profile=self.profile, prompt_hash=hashlib.sha256(body).hexdigest())
