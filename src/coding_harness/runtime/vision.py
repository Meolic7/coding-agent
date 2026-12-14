"""One-shot visual review. The parent history keeps a report and artifact IDs only."""

import asyncio
import base64
import hashlib
from pathlib import Path
from typing import Literal

from coding_harness.config import Config
from coding_harness.contracts.errors import HarnessError, model_failure_usage
from coding_harness.contracts.interfaces import ModelProvider, StateStore
from coding_harness.contracts.types import (
    Message,
    ModelRequest,
    ModelReservation,
    ToolResult,
    VisionImage,
    new_id,
)
from coding_harness.core.stream import collect_turn
from coding_harness.models.budget import ModelBudgetPlanner
from coding_harness.models.configuration import resolve_model
from coding_harness.models.openai_compatible import request_body
from coding_harness.runtime.visual_tools import inspect_image, read_image


def vision_planner(config: Config, main: ModelBudgetPlanner) -> ModelBudgetPlanner | None:
    settings = config.visual
    if settings is None or settings.review == "off":
        return None
    if not settings.reviewer:
        return main
    return ModelBudgetPlanner(resolve_model(settings.reviewer), settings.price)


class VisualReviewer:
    def __init__(
        self,
        store: StateStore,
        root: Path,
        model: ModelProvider,
        planner: ModelBudgetPlanner,
        limit: int,
    ):
        self.store, self.root, self.model, self.planner, self.limit = (
            store,
            root,
            model,
            planner,
            limit,
        )

    async def review(self, rid: str, question: str, result: ToolResult) -> ToolResult:
        def report(state: str, detail: str) -> ToolResult:
            data = {**result.data, "vision": state, "review": detail}
            self.store.event(
                rid,
                "vision.review",
                {
                    "status": state,
                    "model": self.planner.profile.model,
                    "call": result.tool_call_id,
                    "count": len(result.artifact_refs),
                },
            )
            return result.model_copy(update={"data": data})

        records = self.store.model_requests(rid)
        if (
            sum(1 for r in records if r.helper_id and r.helper_id.startswith("vision_"))
            >= self.limit
        ):
            return report("limit", "已达到本次任务的视觉分析次数上限，仅保存预览。")
        profile = self.planner.profile
        if self.store.read_run(rid).budget.max_cost_usd and not profile.price:
            return report("unpriced", "设置了金额上限，缺少视觉模型价格。仅保存预览。")
        turn, helper = new_id("turn"), new_id("vision")
        frames = result.data.get("frames")
        images = []
        estimated = 1024 + len(question.encode())
        try:
            for ref in result.artifact_refs:
                kind, raw = read_image(self.root, rid, ref)
                mime: Literal["image/png", "image/jpeg"] = (
                    "image/png" if kind == "image/png" else "image/jpeg"
                )
                _, w, h = inspect_image(raw)
                estimated += max(2048, ((w + 31) // 32) * ((h + 31) // 32) * 3)
                images.append(VisionImage(mime=mime, data=base64.b64encode(raw).decode("ascii")))
            times = (
                [f.get("ms") for f in frames if isinstance(f, dict)]
                if isinstance(frames, list)
                else []
            )
            text = question.strip() or "请检查画面是否合理、是否有错位或缺失，提出具体修正建议。"
            if len(times) > 1:
                text += f"\nFrame times (ms): {times}"
            output = min(1536, profile.max_output_tokens, profile.context_window_tokens - estimated)
            if output < 1 or estimated > profile.input_reservation:
                return report("too_large", "图片超出视觉模型的输入限制，请减少帧数或缩小视口。")
            request = ModelRequest(
                run_id=rid,
                model_turn_id=turn,
                purpose="vision",
                images=images,
                vision_input_estimate=estimated,
                tools=[],
                messages=[Message(run_id=rid, role="user", content=text)],
                output_limit=output,
            )
            reservation = ModelReservation(
                profile=profile,
                estimated_input=estimated,
                output_limit=output,
                prompt_hash=hashlib.sha256(
                    request_body(request, self.planner.settings)
                ).hexdigest(),
            )
            self.store.start_helper_model(rid, helper, turn, reservation)
        except HarnessError as exc:
            return report("skipped", f"视觉分析未发送（{exc.error.code}），仅保存预览。")
        except (OSError, ValueError):
            return report("unavailable", "图像或模型配置无法核对，仅保存预览。")
        try:
            message, usage, _ = await collect_turn(
                self.model, request, lambda _: None, max_output_tokens=output
            )
        except BaseException as exc:
            code = exc.error.code if isinstance(exc, HarnessError) else "VISION_INTERRUPTED"
            received = exc.usage if isinstance(exc, HarnessError) else model_failure_usage(exc)
            self.store.finish_helper_model(rid, helper, turn, received, error_code=code)
            if isinstance(exc, asyncio.CancelledError) or not isinstance(exc, Exception):
                raise
            return report(
                "failed", f"视觉模型未返回有效分析（{code}），请确认模型支持图片。仅保存预览。"
            )
        self.store.finish_helper_model(rid, helper, turn, usage)
        if message.tool_calls or not message.content.strip():
            return report("empty", "模型未返回可用的画面分析，仅保存预览。")
        return report("reviewed", message.content[:4000])
