"""Conservative pre-dispatch reservations using explicit capacity and dated price profiles."""

import hashlib
import json
from datetime import date
from decimal import Decimal, localcontext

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
from coding_harness.state.accounting import (
    affordable_output_tokens,
    maximum_cost,
    money,
    parent_follow_up_room,
)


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
            provider=settings.config.provider,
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
                json.dumps(
                    [body.get("system", ""), body["messages"], body.get("tools", [])]
                    if "system" in body
                    else [body["messages"], body.get("tools", [])],
                    ensure_ascii=False,
                )
            )
        budget = store.read_run(request.run_id).budget
        limit = budget.max_total_tokens
        if limit is None:
            raise invalid("MODEL_TOKEN_BUDGET_REQUIRED")
        records = store.model_requests(request.run_id)
        remaining = limit - sum(r.accounted_tokens for r in records)
        bound = None
        if self.settings.config.conservative_balance_guard:
            bound = self._input_bound(request, store)
        reserved_inputs = max(estimate, bound or 0)
        output_limit = min(self.profile.max_output_tokens, remaining - reserved_inputs)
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
        if budget.max_cost_usd is not None:
            if self.profile.price is None:
                raise invalid("MODEL_PRICE_REQUIRED")
            with localcontext() as context:
                context.prec = 60
                spent_cost = sum(
                    (Decimal(r.accounted_cost_usd or "0") for r in records), Decimal(0)
                )
                remaining_cost = Decimal(budget.max_cost_usd) - spent_cost
            cost_output = affordable_output_tokens(self.profile, reserved_inputs, remaining_cost)
            if cost_output is not None:
                if cost_output < 1:
                    bal = money(max(Decimal(0), remaining_cost))
                    raise HarnessError(
                        ErrorInfo(
                            code="MODEL_COST_BUDGET",
                            layer="budget",
                            message=(
                                f"Input reservation {reserved_inputs} tokens exceeds remaining "
                                f"cost budget ${bal}"
                            ),
                        )
                    )
                output_limit = min(output_limit, cost_output)
        request = request.model_copy(update={"output_limit": output_limit})
        body = request_body(request, self.settings)
        return request, ModelReservation(
            profile=self.profile,
            prompt_hash=hashlib.sha256(body).hexdigest(),
            estimated_input=estimate,
            output_limit=output_limit,
            input_upper_bound=bound,
        )

    def _anchored_bound(
        self, request: ModelRequest, store: StateStore, raw_body: bytes
    ) -> int | None:
        if request.purpose != "agent":
            return None
        records = {
            r.model_turn_id: r for r in store.model_requests(request.run_id) if r.helper_id is None
        }
        for index in range(len(request.messages) - 1, -1, -1):
            message = request.messages[index]
            if message.role != "assistant" or message.model_turn_id not in records:
                continue
            record = records[message.model_turn_id]
            usage = record.usage
            if (
                record.status != "SETTLED"
                or usage is None
                or usage.source != "provider"
                or usage.input_tokens is None
                or usage.output_tokens is None
            ):
                return None
            prefix_ids = [m.message_id for m in request.messages[:index]]
            started = False
            matched_view: bool | None = None
            for event in reversed(store.events(request.run_id)):
                if not started:
                    started = (
                        event.kind == "model.started"
                        and event.payload.get("model_turn_id") == message.model_turn_id
                    )
                elif event.kind == "context.view_built":
                    matched_view = event.payload.get("retained_message_ids") == prefix_ids
                    break
                elif event.kind == "model.started":
                    break
            if matched_view is False:
                return None
            if matched_view is None:
                stored_prefix = [m.message_id for m in store.messages(request.run_id)[:index]]
                if stored_prefix != prefix_ids:
                    return None
            tail = request.messages[index + 1 :]
            wire_messages = json.loads(raw_body)["messages"]
            wire_tail = wire_messages[1 + index + 1 :] if tail else []
            tail_bytes = (
                len(json.dumps(wire_tail, ensure_ascii=True, allow_nan=False).encode())
                if wire_tail
                else 0
            )
            return (
                usage.input_tokens
                + usage.output_tokens
                + (tail_bytes + 1) // 2
                + 2048
                + 32 * len(tail)
            )
        return None

    def _input_bound(self, request: ModelRequest, store: StateStore | None = None) -> int:
        raw_body = request_body(request, self.settings)
        if store is not None and self.settings.config.provider == "openai_compatible":
            anchored = self._anchored_bound(request, store, raw_body)
            if anchored is not None:
                return anchored
        return (len(raw_body) + 1) // 2 + 4096 + 32 * len(request.messages)

    def plan_helper_turn(
        self, request: ModelRequest, store: StateStore
    ) -> tuple[ModelRequest, ModelReservation]:
        self._validate_price()
        records = store.model_requests(request.run_id)
        budget = store.read_run(request.run_id).budget
        total = budget.max_total_tokens
        if total is None:
            raise invalid("MODEL_TOKEN_BUDGET_REQUIRED")
        remaining = total - sum(r.accounted_tokens for r in records)
        parent_in, parent_out = parent_follow_up_room(self.profile, records)
        room = parent_in + parent_out
        # A byte-based upper estimate keeps two simultaneous helper requests conservative.
        # Their provider receipts release the excess after each turn.
        body = json.loads(request_body(request, self.settings))
        estimate = 64 + text_tokens(
            json.dumps(
                [body.get("system", ""), body["messages"], body.get("tools", [])]
                if "system" in body
                else [body["messages"], body.get("tools", [])],
                ensure_ascii=False,
            )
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
        reserved_inputs = max(bound, estimate)
        output = min(2048, self.profile.max_output_tokens, remaining - room - reserved_inputs)
        if output < 1:
            raise HarnessError(
                ErrorInfo(
                    code="MODEL_TOKEN_BUDGET",
                    layer="budget",
                    message="Remaining budget is reserved for the parent",
                )
            )
        if budget.max_cost_usd is not None:
            if self.profile.price is None:
                raise invalid("MODEL_PRICE_REQUIRED")
            with localcontext() as context:
                context.prec = 60
                spent_cost = sum(
                    (Decimal(r.accounted_cost_usd or "0") for r in records), Decimal(0)
                )
                parent_cost = Decimal(maximum_cost(self.profile, parent_in, parent_out) or "0")
                remaining_cost = Decimal(budget.max_cost_usd) - spent_cost - parent_cost
            cost_output = affordable_output_tokens(self.profile, reserved_inputs, remaining_cost)
            if cost_output is not None:
                if cost_output < 1:
                    raise HarnessError(
                        ErrorInfo(
                            code="MODEL_COST_BUDGET",
                            layer="budget",
                            message="Remaining cost budget is reserved for the parent",
                        )
                    )
                output = min(output, cost_output)
        request = request.model_copy(update={"output_limit": output})
        return request, ModelReservation(
            profile=self.profile,
            prompt_hash=hashlib.sha256(request_body(request, self.settings)).hexdigest(),
            estimated_input=estimate,
            output_limit=output,
            input_upper_bound=bound,
        )
