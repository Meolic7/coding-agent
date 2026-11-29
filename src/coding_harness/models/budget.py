"""Conservative pre-dispatch reservations using explicit capacity and dated price profiles."""

import hashlib
import json
from datetime import date
from decimal import Decimal

from coding_harness.context.tokens import text_tokens
from coding_harness.contracts.errors import HarnessError
from coding_harness.contracts.interfaces import StateStore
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
from coding_harness.state.accounting import maximum_cost, parent_follow_up_room


def validate_profile_price(profile: ModelBudgetProfile) -> None:
    price = profile.price
    if price is not None and not (
        date.fromisoformat(price.valid_from)
        <= utc_now().date()
        <= date.fromisoformat(price.valid_until)
    ):
        raise invalid("MODEL_PRICE_NOT_CURRENT")


def validate_profile_budget(profile: ModelBudgetProfile, budget: Budget) -> None:
    """Validate a public reservation profile without constructing a provider or reading secrets."""
    validate_profile_price(profile)
    if budget.max_total_tokens is None:
        raise invalid("MODEL_TOKEN_BUDGET_REQUIRED")
    code = None
    if (
        profile.max_input_tokens is None
        and profile.input_reservation + profile.max_output_tokens > budget.max_total_tokens
    ):
        code = "MODEL_TOKEN_BUDGET"
    if budget.max_cost_usd is not None:
        inputs, outputs = (
            (1, 1)
            if profile.max_input_tokens is not None
            else (profile.input_reservation, profile.max_output_tokens)
        )
        cost = maximum_cost(profile, inputs, outputs)
        if cost is None:
            raise invalid("MODEL_PRICE_REQUIRED")
        if Decimal(cost) > Decimal(budget.max_cost_usd):
            code = "MODEL_COST_BUDGET"
    if code is not None:
        raise HarnessError(
            ErrorInfo(code=code, layer="budget", message="Insufficient model reservation budget")
        )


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
            max_input_tokens=settings.config.max_input_tokens,
            output_token_field=settings.config.output_token_field,
            price=price,
        )
        self._validate_price()

    def _validate_price(self) -> None:
        validate_profile_price(self.profile)

    def validate_budget(self, budget: Budget) -> None:
        validate_profile_budget(self.profile, budget)

    def prepare(self, request: ModelRequest) -> ModelReservation:
        self._validate_price()
        body = request_body(request, self.settings)
        return ModelReservation(profile=self.profile, prompt_hash=hashlib.sha256(body).hexdigest())

    def plan_turn(
        self, request: ModelRequest, store: StateStore, estimate: int | None
    ) -> tuple[ModelRequest, ModelReservation]:
        if self.profile.max_input_tokens is None:
            return request, self.prepare(request)
        self._validate_price()
        if estimate is None:
            body = json.loads(request_body(request, self.settings))
            estimate = 64 + text_tokens(
                json.dumps([body["messages"], body.get("tools", [])], ensure_ascii=False)
            )
        limit = store.read_run(request.run_id).budget.max_total_tokens
        if limit is None:
            raise invalid("MODEL_TOKEN_BUDGET_REQUIRED")
        remaining = limit - sum(r.accounted_tokens for r in store.model_requests(request.run_id))
        bound = None
        if self.settings.config.conservative_balance_guard:
            bound = self._input_bound(request)
        output_limit = min(self.profile.max_output_tokens, remaining - max(estimate, bound or 0))
        if estimate > self.profile.input_reservation:
            raise HarnessError(
                ErrorInfo(
                    code="CONTEXT_BUDGET_EXCEEDED",
                    layer="budget",
                    message=f"Input requires {estimate} tokens, above the configured cap",
                )
            )
        if output_limit < 1:
            diagnostic = f"Estimated input {estimate} tokens, balance {remaining} tokens"
            if bound is not None and bound > estimate:
                diagnostic = (
                    f"Input reservation {bound} tokens (conservative wire bound, "
                    f"estimated input {estimate}), balance {remaining} tokens"
                )
            raise HarnessError(
                ErrorInfo(
                    code="MODEL_TOKEN_BUDGET",
                    layer="budget",
                    message=diagnostic,
                )
            )
        request = request.model_copy(update={"output_limit": output_limit})
        body = request_body(request, self.settings)
        return request, ModelReservation(
            profile=self.profile,
            prompt_hash=hashlib.sha256(body).hexdigest(),
            estimated_input=estimate,
            output_limit=output_limit,
            input_upper_bound=bound,
        )

    def _input_bound(self, request: ModelRequest) -> int:
        return len(request_body(request, self.settings)) + 4096 + 64 * len(request.messages)

    def plan_helper_turn(
        self, request: ModelRequest, store: StateStore
    ) -> tuple[ModelRequest, ModelReservation]:
        self._validate_price()
        records = store.model_requests(request.run_id)
        total = store.read_run(request.run_id).budget.max_total_tokens
        if total is None:
            raise invalid("MODEL_TOKEN_BUDGET_REQUIRED")
        remaining = total - sum(r.accounted_tokens for r in records)
        room = sum(parent_follow_up_room(self.profile, records))
        # A byte-based upper estimate keeps two simultaneous helper requests conservative.
        # Their provider receipts release the excess after each turn.
        body = json.loads(request_body(request, self.settings))
        estimate = 64 + text_tokens(
            json.dumps([body["messages"], body.get("tools", [])], ensure_ascii=False)
        )
        bound = self._input_bound(request)
        if estimate > self.profile.input_reservation:
            raise HarnessError(
                ErrorInfo(
                    code="CONTEXT_BUDGET_EXCEEDED",
                    layer="budget",
                    message="Helper context exceeds the per-request input cap",
                )
            )
        output = min(2048, self.profile.max_output_tokens, remaining - room - max(bound, estimate))
        if output < 1:
            raise HarnessError(
                ErrorInfo(
                    code="MODEL_TOKEN_BUDGET",
                    layer="budget",
                    message="Remaining budget is reserved for the parent",
                )
            )
        request = request.model_copy(update={"output_limit": output})
        return request, ModelReservation(
            profile=self.profile,
            prompt_hash=hashlib.sha256(request_body(request, self.settings)).hexdigest(),
            estimated_input=estimate,
            output_limit=output,
            input_upper_bound=bound,
        )
