"""Read-only desktop views of a run and its recorded model and tool turns."""

import hashlib
import json
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from pydantic import JsonValue

from coding_harness.config import Config, OpenAIModelConfig
from coding_harness.context.evidence import render_compaction
from coding_harness.context.history import session_prefix
from coding_harness.context.structured import render_summary_message
from coding_harness.contracts.compaction import CompactionRecord, StructuredCompactionRecord
from coding_harness.contracts.errors import HarnessError
from coding_harness.contracts.types import (
    Message,
    ModelRequest,
    ModelRequestRecord,
    Run,
    ToolAttempt,
)
from coding_harness.models.configuration import ResolvedModel
from coding_harness.models.openai_compatible import request_body
from coding_harness.models.transport_trace import PHASE_LABELS
from coding_harness.runtime.dependency_approval import pending_request
from coding_harness.runtime.desktop_acceptance import Acceptance, summarize
from coding_harness.runtime.run_setup import load_setup, matches_tool_schema, setup_tools
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.tools.schema import definitions


def pretty(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2)


def session_history(state: Path) -> dict[str, list[tuple[str, str]]]:
    if not (state / "state.sqlite3").is_file():
        return {}
    with closing(SQLiteStore.read_only(state / "state.sqlite3")) as store:
        rows = store.db.execute(
            "SELECT r.session_id,r.run_id,substr(json_extract(r.data,'$.task_text'),1,80) "
            "FROM runs r JOIN sessions s ON s.session_id=r.session_id "
            "WHERE coalesce(json_extract(r.data,'$.purpose'),'agent')='agent' "
            "AND json_extract(s.data,'$.deleted_at') IS NULL ORDER BY r.rowid DESC"
        )
        sessions: dict[str, list[tuple[str, str]]] = {}
        for sid, rid, task in rows:
            sessions.setdefault(sid, []).append((rid, " ".join(task.split())))
        return sessions


def verification_notes(attempts: Iterable[ToolAttempt]) -> str:
    unresolved: dict[tuple[str, tuple[str, ...]], str] = {}
    for attempt in attempts:
        result = attempt.result
        args = attempt.action.arguments
        argv = args.get("argv")
        if attempt.action.tool_name != "run_command" or not result or not isinstance(argv, list):
            continue
        key = str(args.get("cwd", ".")), tuple(str(arg) for arg in argv)
        if result.status == "succeeded":
            unresolved.pop(key, None)
        elif isinstance(reason := result.data.get("verification_stop"), str):
            unresolved[key] = reason
    return "\n\n验证记录\n" + "\n".join(unresolved.values()) if unresolved else ""


@dataclass
class TokenBreakdown:
    confirmed: int = 0
    pending: int = 0
    uncertain: int = 0
    missing_receipts: int = 0

    def include(self, record: ModelRequestRecord) -> None:
        if record.status == "RESERVED":
            self.pending += record.accounted_tokens
            return
        usage = record.usage
        confirmed = 0
        if usage and usage.source == "provider":
            confirmed = (usage.input_tokens or 0) + (usage.output_tokens or 0)
        self.confirmed += confirmed
        self.uncertain += max(0, record.accounted_tokens - confirmed)
        if (
            not usage
            or usage.source != "provider"
            or None in (usage.input_tokens, usage.output_tokens)
        ):
            self.missing_receipts += 1


def budget_text(
    run: Run, accounted: int, reservation: int, tokens: TokenBreakdown | None = None
) -> str:
    cap = run.budget.max_total_tokens
    if cap is None:
        return "本次运行没有设置 token 总预算。"
    lines = [
        f"任务预算  {cap:,} tokens",
        f"账本占用  {accounted:,} tokens",
        f"剩余额度  {max(0, cap - accounted):,} tokens",
    ]
    if reservation:
        lines.append(f"最近一次请求的预留  {reservation:,} tokens")
    if tokens:
        lines.extend(
            [
                f"提供方已确认  {tokens.confirmed:,} tokens",
                f"进行中预留  {tokens.pending:,} tokens",
                f"未确认的预算占用  {tokens.uncertain:,} tokens"
                f"（{tokens.missing_receipts} 次请求缺少完整回执）",
            ]
        )
    if run.error and run.error.code == "MODEL_TOKEN_BUDGET":
        lines.append("剩余额度不足以预留下一次请求。可查看已保存的补丁，或调整预算后发起新任务。")
    return "\n".join(lines)


@dataclass
class Step:
    key: str
    parent: str
    title: str
    status: str
    detail: str


@dataclass
class Trace:
    seq: int
    run: Run
    steps: list[Step]
    accounted: int
    reservation: int
    exported: bool
    can_reexport: bool = False
    verification: str = ""
    progress_hint: str = ""
    acceptance: Acceptance | None = None
    dependency_request: dict[str, JsonValue] | None = None
    tokens: TokenBreakdown | None = None
    visuals: list[dict[str, JsonValue]] = field(default_factory=list)

    @property
    def budget(self) -> str:
        return budget_text(self.run, self.accounted, self.reservation, self.tokens)


def turn_context(
    rid: str,
    tid: str,
    history: list[Message],
    record: ModelRequestRecord | None,
    config: OpenAIModelConfig | None,
    desktop_checks: bool = False,
    investigations: bool = False,
    planning: bool = False,
    setup_config: Config | None = None,
    request_dependency: bool = False,
) -> str:
    # A prefix is authoritative only when the reconstructed wire body matches its receipt.
    if config and record:
        request = ModelRequest(
            run_id=rid,
            model_turn_id=tid,
            messages=history,
            tools=setup_tools(
                desktop_checks=desktop_checks,
                request_dependency=request_dependency,
                investigations=investigations,
                planning=planning,
                config=setup_config,
            ),
            output_limit=record.reservation.output_limit,
        )
        settings = ResolvedModel(config, "", record.reservation.profile.model, None)
        try:
            body = request_body(request, settings)
            for writes, legacy_edit in ((True, False), (False, False), (False, True)):
                if hashlib.sha256(body).hexdigest() == record.reservation.prompt_hash:
                    break
                previous_tools = definitions(
                    desktop_checks=desktop_checks,
                    request_dependency=request_dependency,
                    investigations=investigations,
                    legacy_edit=legacy_edit,
                    include_write_hash=writes,
                    symbol_search=False,
                )
                body = request_body(request.model_copy(update={"tools": previous_tools}), settings)
            if hashlib.sha256(body).hexdigest() == record.reservation.prompt_hash:
                wire = json.loads(body)
                sections = [f"模型　{wire['model']}"]
                if record.reservation.estimated_input is not None:
                    sections.append(
                        f"预留输入 {record.reservation.reserved_inputs:,}，"
                        f"本轮输出上限 {record.reservation.outputs:,} tokens"
                    )
                if "thinking" in wire:
                    effort = wire.get("reasoning_effort", "high")
                    setting = "关闭" if wire["thinking"]["type"] == "disabled" else effort
                    sections.append(f"思考　{setting}")
                for message in wire["messages"]:
                    role, content = message["role"], message.get("content") or ""
                    if role == "tool":
                        content = pretty(json.loads(content))
                    if message.get("tool_calls"):
                        content += "\n" + pretty(message["tool_calls"])
                    sections.append(f"[{role}]\n{content.strip()}")
                sections.append("工具定义\n" + pretty(wire.get("tools", [])))
                return "请求上下文 · 已核对请求哈希\n\n" + "\n\n".join(sections)
        except (HarnessError, ValueError):
            pass
    return "历史消息 · 无法核实此轮实际发送的上下文\n\n" + pretty(
        [
            m.model_dump(mode="json", exclude_none=True, exclude={"reasoning_content"})
            for m in history
        ]
    )


def read_trace(state: Path, rid: str, previous_seq: int = -1) -> Trace | None:
    with closing(SQLiteStore.read_only(state / "state.sqlite3")) as store:
        seq = store.db.execute(
            "SELECT coalesce(max(seq),0) FROM events WHERE run_id=?", (rid,)
        ).fetchone()[0]
        if seq == previous_seq:
            return None
        run = store.read_run(rid)
        events = store.events(rid)
        prefix = session_prefix(store, run)
        messages = prefix + store.messages(rid)
        records = {r.model_turn_id: r for r in store.model_requests(rid)}
        attempts = {a.tool_call_id: a for a in store.attempts(rid)}
        acceptance = (
            summarize(state, store, run, events, list(attempts.values()))
            if run.status not in {"CREATED", "RUNNING", "WAITING_APPROVAL"}
            else None
        )
        try:
            setup = load_setup(store, state, rid) if records else None
        except (OSError, ValueError):
            setup = None
        config = setup.config.model if setup else None
        investigations = bool(
            setup
            and setup.config.parallel_investigation
            and setup.provider in {"openai_compatible", "anthropic"}
        )
        planning = bool(setup and setup.config.planning_enabled)
        desktop_checks = bool(
            setup
            and matches_tool_schema(
                setup.tool_schema_hash,
                config=setup.config,
                desktop_checks=True,
                request_dependency=setup.request_dependency,
                investigations=investigations,
                planning=planning,
            )
        )
    accounted = sum(r.accounted_tokens for r in records.values())
    tokens = TokenBreakdown()
    for ledger_entry in records.values():
        tokens.include(ledger_entry)
    reservation = next((r.reservation.tokens for r in reversed(records.values())), 0)
    steps = [Step("task", "", "用户任务", "", run.task_text + "\n\n" + rid)]
    from coding_harness.tools.plan import latest_plan

    if plan := latest_plan(events):
        steps.append(
            Step(
                "plan", "", "当前计划", "", "\n".join(f"{s.status} · {s.title}" for s in plan.steps)
            )
        )
    if prefix:
        calls = sum(len(message.tool_calls) for message in prefix)
        steps.append(
            Step(
                "session_history",
                "",
                "载入会话历史",
                "",
                f"已载入 {len(prefix)} 条历史消息，含 {calls} 次有结果的工具调用。"
                "\n这些消息和当前请求一起参与本轮的上下文选择。",
            )
        )
    tool_times = {
        str(e.payload["tool_call_id"]): e.timestamp.astimezone().strftime("%H:%M:%S")
        for e in events
        if e.kind == "tool.proposed" and "tool_call_id" in e.payload
    }
    responses = {
        m.model_turn_id: i
        for i, m in enumerate(messages)
        if m.role == "assistant" and m.model_turn_id
    }
    failed = {
        str(e.payload["model_turn_id"]): e.payload for e in events if e.kind == "model.failed"
    }
    corrections = {
        m.model_turn_id: i
        for i, m in enumerate(messages)
        if m.role == "user"
        and m.model_turn_id
        and failed.get(m.model_turn_id, {}).get("correction_id") == m.message_id
    }
    boundaries = {**responses, **corrections}
    by_id = {m.message_id: m for m in messages}
    selected = None
    retry_of = None
    starts = [e for e in events if e.kind == "model.started"]
    number = 0
    view_note = ""
    estimate_labels = {
        "provider_usage_plus_tail": "模型实报用量 + 后续消息估算",
        "token_heuristic": "按消息内容估算 token",
        "utf8_json_bytes_estimated": "旧版 JSON 字节估算",
    }
    finished_stages = {
        e.payload["id"]: e.payload for e in events if e.kind == "workspace.stage_finished"
    }
    skill_reads = {e.payload["tool_call_id"]: e for e in events if e.kind == "skill.loaded"}
    rule_steps: list[tuple[str, str]] = []
    helper_results = {
        e.payload["helper_id"]: e.payload for e in events if e.kind == "investigation.completed"
    }
    helper_reads = {
        e.payload["tool_call_id"]: e.payload for e in events if e.kind == "investigation.tool"
    }
    network_stages = {
        str(e.payload["model_turn_id"]): str(e.payload["phase"])
        for e in events
        if e.kind == "model.transport"
    }
    for event in events:
        if event.kind in {"user.instruction_queued", "user.instruction_delivered"}:
            delivered = event.kind == "user.instruction_delivered"
            mid = str(event.payload["message_id"])
            detail = (
                by_id[mid].content
                if delivered and mid in by_id
                else str(event.payload.get("text", ""))
            )
            steps.append(
                Step(
                    event.event_id,
                    "",
                    "补充指令",
                    "已加入上下文" if delivered else "已排队",
                    detail,
                )
            )
        if event.kind == "run.cancel_requested":
            steps.append(Step(event.event_id, "", "用户请求停止", "已请求", "等待执行器确认停止。"))
        if event.kind == "cancel.observed":
            steps.append(
                Step(
                    event.event_id,
                    "",
                    "执行器停止确认",
                    "已确认" if event.payload.get("stopped") else "待恢复",
                    pretty(event.payload),
                )
            )
        data = event.payload
        when = event.timestamp.astimezone().strftime("%H:%M:%S")
        if event.kind == "model.transport":
            phase = PHASE_LABELS.get(str(data.get("phase")), "网络请求")
            timeout = data.get("timeout")
            seconds = data.get("elapsed_seconds")
            network_detail = f"{when}　{phase} · 请求开始后 {seconds} 秒"
            if timeout:
                network_detail += f"\n超时类型　{timeout}"
                if data.get("limit_seconds") is not None:
                    network_detail += (
                        f"\n触发的时限　{data['limit_seconds']} 秒"
                        f"\n距上次传输进展　{data['idle_seconds']} 秒"
                    )
            steps.append(
                Step(
                    event.event_id,
                    str(data["model_turn_id"]),
                    phase,
                    "超时" if timeout else f"+{seconds} 秒",
                    network_detail,
                )
            )
        if event.kind == "investigation.started":
            hid = str(data["helper_id"])
            outcome = helper_results.get(hid, {})
            question = str(data["question"])
            helper_status = str(
                outcome.get("status", "RUNNING" if run.status == "RUNNING" else "INTERRUPTED")
            ).upper()
            report = str(
                outcome.get("report")
                or ("正在调查…" if helper_status == "RUNNING" else "未返回调查结论。")
            )
            if outcome.get("error_code"):
                report += "\n" + str(outcome["error_code"])
            steps.append(
                Step(
                    hid,
                    str(data["parent_call_id"]),
                    "只读助手 · " + question,
                    helper_status,
                    f"{when}　调查问题\n{question}\n\n{report}",
                )
            )
        elif event.kind == "investigation.model_started":
            helper_turn = str(data["model_turn_id"])
            visual_request = str(data["helper_id"]).startswith("vision_")
            receipt = records.get(helper_turn)
            usage = receipt.usage if receipt else None
            helper_usage = "实际用量尚未返回"
            if usage and usage.input_tokens is not None and usage.output_tokens is not None:
                helper_usage = f"输入 {usage.input_tokens} · 输出 {usage.output_tokens} tokens"
            if receipt and receipt.error_code:
                helper_usage += "\n" + receipt.error_code
            if usage and usage.unconfirmed_estimate is not None:
                helper_usage += f"\n未获完整回执，预算暂计 {usage.unconfirmed_estimate:,} tokens"
            steps.append(
                Step(
                    helper_turn,
                    "" if visual_request else str(data["helper_id"]),
                    "视觉模型请求" if visual_request else "助手模型请求",
                    PHASE_LABELS.get(network_stages.get(helper_turn, ""), "请求中")
                    if receipt and receipt.status == "RESERVED"
                    else receipt.status
                    if receipt
                    else "STARTED",
                    f"{when}　{helper_usage}",
                )
            )
        elif event.kind == "investigation.tool_started":
            key = str(data["tool_call_id"])
            read = helper_reads.get(key, {})
            read_detail = f"{when}　只读操作\n" + pretty(data.get("arguments", {}))
            if read:
                read_detail += "\n\n返回内容（节选）\n" + str(read.get("preview", ""))
            pending_status = (
                "INTERRUPTED"
                if data["helper_id"] in helper_results or run.status != "RUNNING"
                else "STARTED"
            )
            steps.append(
                Step(
                    key,
                    str(data["helper_id"]),
                    str(data["tool_name"]),
                    str(read.get("status", pending_status)).upper(),
                    read_detail,
                )
            )
        if event.kind == "rules.loaded":
            rules = data.get("rules")
            if isinstance(rules, list):
                for rule in rules:
                    if isinstance(rule, dict) and isinstance(text := rule.get("text"), str):
                        label = f"本轮规则 · {rule['source']}"
                        body = text
                        if rule.get("rule_id"):
                            label += " · " + " ".join(text.split())[:36]
                            body += f"\n\n版本　{rule['version']}\n规则　{rule['rule_id']}"
                            if rule.get("origin"):
                                body += f"\n来源消息　{rule['origin']}"
                        rule_steps.append((label, body))
            if notice := data.get("notice"):
                steps.append(Step(event.event_id, "", "项目规则读取提示", when, str(notice)))
        if event.kind == "skills.discovered":
            title = "发现项目技能"
            global_names, all_skills = data.get("global_names"), data.get("skills")
            if isinstance(global_names, list) and global_names and isinstance(all_skills, list):
                title = (
                    "发现全局技能" if len(global_names) == len(all_skills) else "发现项目与全局技能"
                )
            steps.append(Step(event.event_id, "", title, when, pretty(data)))
        if event.kind.startswith("environment."):
            titles = {
                "detected": "已识别项目环境",
                "cached": "载入本地项目镜像",
                "changed": "工作区依赖已变化",
                "building": "正在构建项目环境",
                "selected": "项目环境已切换" if not data.get("notice") else str(data["notice"]),
                "skipped": "已跳过项目环境构建",
                "failed": "项目环境未就绪，使用基础环境",
            }
            kind = event.kind.removeprefix("environment.")
            steps.append(Step(event.event_id, "", titles.get(kind, kind), when, pretty(data)))
        if event.kind == "vision.review":
            review_state = str(data.get("status"))
            label = {
                "reviewed": "已分析",
                "failed": "分析失败",
                "empty": "无分析结果",
                "limit": "已达次数上限",
                "unpriced": "未配置价格",
                "skipped": "已跳过",
                "too_large": "超出输入限制",
                "unavailable": "仅本机预览",
            }.get(review_state, review_state)
            steps.append(
                Step(
                    event.event_id,
                    str(data["call"]),
                    "视觉分析 · " + str(data.get("model")),
                    label,
                    pretty(data),
                )
            )
        if event.kind.startswith("dependency."):
            titles = {
                "requested": "等待验证依赖审批",
                "decided": "已确认安装" if data.get("choice") == "install" else "已跳过验证",
                "building": "正在构建依赖镜像",
                "ready": "已保留工作区，继续验证",
                "rechecked": "依赖安装后的验证结果",
                "selected": "载入验证镜像",
                "cache_error": "读取镜像缓存失败",
                "failed": "依赖镜像构建失败",
            }
            if data.get("kind") == "environment":
                titles.update(
                    requested="等待项目环境审批",
                    decided="已同意准备环境"
                    if data.get("choice") == "install"
                    else "已跳过环境准备",
                )
            elif data.get("kind") == "explicit":
                titles.update(
                    requested="等待安装依赖审批",
                    decided="已同意安装依赖"
                    if data.get("choice") == "install"
                    else "已跳过依赖安装",
                    ready="依赖已就绪，工作区已保留",
                )
            kind = event.kind.removeprefix("dependency.")
            steps.append(Step(event.event_id, "", titles.get(kind, kind), when, pretty(data)))
        if event.kind in {
            "workspace.export_error",
            "workspace.reexport_failed",
            "artifact.export_failed",
        }:
            detail = str(data.get("detail") or data.get("reason") or "未记录具体原因")
            steps.append(
                Step(
                    event.event_id,
                    "",
                    str(data.get("stage", "导出失败")),
                    "FAILED",
                    f"{when}　{detail}",
                )
            )
        if event.kind == "workspace.stage_started":
            finish = finished_stages.get(data["id"])
            if finish:
                status, elapsed = str(finish["status"]), finish["seconds"]
            else:
                status = "RUNNING" if run.status == "RUNNING" else "INTERRUPTED"
                ended_at = datetime.now(UTC) if status == "RUNNING" else events[-1].timestamp
                elapsed = max(0, (ended_at - event.timestamp).total_seconds())
                if status == "RUNNING":
                    seq = -1  # Refresh the elapsed time while the Docker call is pending.
            title = f"{data['label']} · 第 {data['attempt']} 次 · {elapsed:.1f} 秒"
            detail = {
                "TIMEOUT": "等待超时",
                "INTERRUPTED": "已中断",
                "FAILED": "失败",
                "SUCCEEDED": "完成",
                "RUNNING": "等待中",
            }[status]
            steps.append(Step(str(data["id"]), "", title, status, f"{when}　{title}　{detail}"))
        if event.kind == "context.compression_triggered":
            basis = estimate_labels.get(str(data.get("estimate_source")), "旧版 JSON 字节估算")
            detail = (
                f"{when}　准备第 {number + 1} 轮模型请求\n策略　{data['strategy']}\n"
                f"原始消息　{data['source_messages']} 条\n"
                f"输入估算　{data['input_estimate']:,}，上限　{data['input_limit']:,}"
                f"\n依据　{basis}"
            )
            steps.append(Step(event.event_id, "", "触发上下文压缩", "", detail))
        elif event.kind == "experience.recorded":
            count = data.get("count", 0)
            title = f"已记录 {count} 条项目经验" if count else "没有可新增的项目经验"
            steps.append(Step(event.event_id, "", title, when, pretty(data)))
        elif event.kind == "context.experience_selected":
            note = data.get("message")
            if isinstance(note, dict):
                try:
                    observation = Message.model_validate_json(json.dumps(note))
                    if observation.run_id == rid and observation.message_id.startswith(
                        "experience_view_"
                    ):
                        by_id[observation.message_id] = observation
                except ValueError:
                    pass
            items = data.get("items")
            count = len(items) if isinstance(items, list) else 0
            experience_reason = {
                "SELECTED": f"引用 {count} 条",
                "EMPTY": "尚无记录",
                "NO_MATCH": "无相关经验",
                "STALE": "文件、环境或证据已变化",
                "BUDGET": "上下文空间不足",
                "MUTATED": "工作区可能已变更，停止引用",
            }.get(str(data.get("reason")), "暂不可用，已跳过")
            if isinstance(skill := data.get("skill"), dict):
                experience_reason += f" · 技能 {skill.get('name')} v{skill.get('version')}"
            detail = pretty({key: value for key, value in data.items() if key != "message"})
            steps.append(Step(event.event_id, "", "项目经验 · " + experience_reason, when, detail))
        elif event.kind == "context.compacted":
            derived: Message | None
            encoded = json.dumps(data["record"])
            if "model_turn_id" in data and messages:
                derived = render_summary_message(
                    StructuredCompactionRecord.model_validate_json(encoded), messages[0]
                )
            else:
                derived = render_compaction(CompactionRecord.model_validate_json(encoded))
            if derived:
                by_id[derived.message_id] = derived
        elif event.kind == "context.view_built":
            view_note = (
                f"上下文估算　{data['input_estimate']:,} / {data['input_limit']:,}　"
                f"{estimate_labels.get(str(data.get('estimate_source')), '本地估算')}\n\n"
            )
            retained = data["retained_message_ids"]
            ids = [str(value) for value in retained] if isinstance(retained, list) else []
            selected = [by_id[i] for i in ids] if all(i in by_id for i in ids) else None
            if data["dropped_messages"]:
                derived_ids = data["derived_message_ids"]
                added = len(derived_ids) if isinstance(derived_ids, list) else 0
                title = "已生成压缩上下文" if added else "已裁剪历史消息"
                detail = (
                    f"{when}　准备第 {number + 1} 轮模型请求\n策略　{data['strategy']}\n"
                    f"原始 {data['source_messages']} 条，移出原文 {data['dropped_messages']} 条，"
                    f"派生消息 {added} 条，最终 {len(ids)} 条。\n"
                    f"处理后输入估算　{data['input_estimate']:,} / {data['input_limit']:,}"
                )
                steps.append(Step(event.event_id, "", title, "", detail))
        if event.kind != "model.started":
            continue
        number += 1
        tid = str(event.payload["model_turn_id"])
        index = responses.get(tid)
        # For a turn without a recorded reply, stop before any later reply.
        end = boundaries.get(tid)
        if end is None:
            end = next(
                (
                    boundaries[t]
                    for e in starts[number:]
                    if (t := str(e.payload["model_turn_id"])) in boundaries
                ),
                len(messages),
            )
        record = records.get(tid)
        detail = turn_context(
            rid,
            tid,
            selected or messages[:end],
            record,
            config,
            desktop_checks,
            investigations,
            planning,
            setup.config if setup else None,
            request_dependency=bool(setup and setup.request_dependency),
        )
        detail = view_note + detail
        view_note = ""
        selected = None
        if record and record.usage:
            u = record.usage
            inputs = u.input_tokens if u.input_tokens is not None else "未知"
            outputs = u.output_tokens if u.output_tokens is not None else "未知"
            detail = f"输入 {inputs}  ·  输出 {outputs} tokens\n\n" + detail
            if u.unconfirmed_estimate is not None:
                detail = (
                    f"实际用量未完整确认 · 本地暂计 {u.unconfirmed_estimate:,} tokens"
                    f" · 请求时预留 {record.reservation.tokens:,} tokens\n" + detail
                )
        answer = messages[index] if index is not None else None
        if answer and answer.content:
            detail = "模型回复\n" + answer.content + "\n\n" + detail
        status = record.status if record else ("SETTLED" if answer else "STARTED")
        if status == "RESERVED" and tid in network_stages:
            status = PHASE_LABELS.get(network_stages[tid], "请求中")
        if tid in failed:
            status = "FAILED"
        detail = f"{event.timestamp.astimezone():%H:%M:%S}   第 {number} 轮\n\n" + detail
        title = f"第 {number} 轮模型请求"
        if tid.startswith("summary_"):
            title += " · 生成结构化摘要"
        elif retry_of is not None:
            title += f" · 重试第 {retry_of} 轮"
            retry_of = None
        steps.append(Step(tid, "", title, status, detail))
        if not tid.startswith("summary_"):
            for rule_index, (rule_title, rule_text) in enumerate(rule_steps):
                steps.append(Step(f"{tid}_rule_{rule_index}", tid, rule_title, "已载入", rule_text))
        if tid in corrections:
            retry_of = number
            feedback = messages[corrections[tid]]
            label = (
                "JSON 参数校验反馈"
                if failed[tid]["error_code"] == "INVALID_TOOL_JSON"
                else "异常恢复反馈"
            )
            steps.append(Step(feedback.message_id, tid, label, "FAILED", feedback.content))
        elif failed.get(tid, {}).get("error_code") == "INVALID_TOOL_JSON" and run.error:
            steps.append(Step(tid + "_json", tid, "JSON 参数校验失败", "FAILED", run.error.message))
        for call in answer.tool_calls if answer else []:
            attempt = attempts.get(call.tool_call_id)
            result = attempt.result if attempt else None
            detail = "调用参数\n" + pretty(call.arguments)
            if call.tool_call_id in tool_times:
                detail = f"{tool_times[call.tool_call_id]}   {call.tool_name}\n\n" + detail
            if result:
                detail += "\n\n工具结果\n" + pretty(
                    result.model_dump(mode="json", exclude_none=True)
                )
            elif attempt:
                detail += "\n\n执行状态  " + attempt.status
            steps.append(
                Step(
                    call.tool_call_id,
                    tid,
                    "并行调查" if call.tool_name == "investigate" else call.tool_name,
                    attempt.status if attempt else "PENDING",
                    detail,
                )
            )
            if loaded := skill_reads.get(call.tool_call_id):
                skill = loaded.payload
                mode = "点名调用" if skill["source"] == "explicit" else "按需读取"
                steps.append(
                    Step(
                        loaded.event_id,
                        tid,
                        ("读取全局技能 · " if skill.get("scope") == "global" else "读取技能 · ")
                        + str(skill["name"]),
                        mode,
                        f"{mode}\n{skill['path']}\n\n正文见同轮 read_file 的工具结果。",
                    )
                )
            if result and (reason := result.data.get("verification_stop")):
                steps.append(
                    Step(
                        call.tool_call_id + "_verification",
                        tid,
                        "停止此项验证",
                        "未验证",
                        str(reason),
                    )
                )
            if result and (hint := result.data.get("progress_hint")):
                steps.append(
                    Step(
                        call.tool_call_id + "_progress",
                        tid,
                        "调查进度提示",
                        "结果重复",
                        str(hint)
                        + "\n上次相同观察："
                        + str(result.data.get("previous_observation", "")),
                    )
                )
    visuals: list[dict[str, JsonValue]] = []
    for a in attempts.values():
        if a.action.tool_name not in {"browser", "view_image"} or not a.result:
            continue
        frames = a.result.data.get("frames")
        if isinstance(frames, list):
            for frame in frames:
                if isinstance(frame, dict) and frame.get("ref") in a.result.artifact_refs:
                    visuals.append(
                        {
                            **frame,
                            "call": a.tool_call_id,
                            "path": a.action.arguments.get("url") or a.action.arguments.get("path"),
                            "vision": a.result.data.get("vision"),
                            "review": a.result.data.get("review"),
                        }
                    )
    notes = verification_notes(attempts.values())
    if acceptance and (delivery := acceptance.delivery_check):
        steps.append(
            Step(
                "delivery-check",
                "",
                "交付检查",
                {
                    "passed": "通过",
                    "failed": "失败",
                    "not_applicable": "已核对",
                    "unavailable": "未验证",
                }[delivery.status],
                "\n".join([acceptance.files_label, delivery.summary, *delivery.details]),
            )
        )
    latest = next(reversed(attempts.values())).result if attempts else None
    if run.status not in {"CREATED", "RUNNING"}:
        detail = run.final_output or (run.error.message if run.error else run.status)
        if run.error and run.error.code == "MODEL_TOKEN_BUDGET":
            detail = f"模型请求因 token 预算停止\n{run.error.code}"
        elif run.error:
            detail = run.error.code + "\n" + detail
        steps.append(
            Step(
                "outcome",
                "",
                "运行结果",
                run.status,
                detail + notes + "\n\n" + budget_text(run, accounted, reservation, tokens),
            )
        )
    pending = pending_request(events) if run.status == "RUNNING" else None
    return Trace(
        seq,
        run,
        steps,
        accounted,
        reservation,
        any(e.kind == "workspace.exported" for e in events),
        (
            run.status in {"FAILED", "BUDGET_EXCEEDED"}
            or run.status == "CANCELLED"
            and run.cleanup_status == "WORKSPACE_RETAINED"
        )
        and any(e.kind == "workspace.prepared" for e in events)
        and not any(e.kind in {"workspace.exported", "workspace.cleaned"} for e in events),
        verification=notes,
        tokens=tokens,
        acceptance=acceptance,
        progress_hint=str(latest.data.get("progress_hint", ""))
        if latest and run.status == "RUNNING"
        else "",
        dependency_request=dict(pending.payload) if pending else None,
        visuals=visuals,
    )
