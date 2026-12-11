"""Public arXiv search and the desktop's streaming teaching client."""

import asyncio
import json
import os
import re
import threading
import time
from pathlib import Path
from xml.etree import ElementTree as ET

import httpx

from coding_harness.contracts.types import StopReason, TextDelta, TurnCompleted
from coding_harness.models.anthropic import EVENTS, MessagesStream
from coding_harness.models.sse import sse_data
from coding_harness.runtime.desktop_models import CustomModel, unprotect_key

ARXIV_ID = re.compile(r"(?:\d{4}\.\d{4,5}|[a-z][a-z0-9.-]*/\d{7})(?:v[1-9]\d*)?", re.I)
ARXIV_LOCK = threading.Lock()
_last_request = 0.0


def paper_id(value):
    text = re.sub(
        r"^(?:arxiv:\s*|https?://(?:www\.)?arxiv\.org/(?:abs|pdf)/)", "", value.strip(), flags=re.I
    ).removesuffix(".pdf")
    return text if ARXIV_ID.fullmatch(text) else None


def arxiv_get(url, params, limit):
    global _last_request
    with ARXIV_LOCK:
        time.sleep(max(0, 3 - (time.monotonic() - _last_request)))
        _last_request = time.monotonic()
        with httpx.stream(
            "GET", url, params=params, timeout=40, headers={"User-Agent": "CodingHarnessStudy/1.0"}
        ) as response:
            response.raise_for_status()
            data = bytearray()
            for part in response.iter_bytes():
                data.extend(part)
                if len(data) > limit:
                    raise ValueError("arXiv 文件超过本地导入上限。")
            return bytes(data)


def search(query):
    query = query.strip()
    if not 1 <= len(query) <= 400:
        raise ValueError("请输入关键词、arXiv 编号或论文链接。")
    identifier = paper_id(query)
    terms = re.findall(r"[\w-]+", query, re.UNICODE)[:12]
    if not terms:
        raise ValueError("请输入有效的检索词。")
    params = (
        {"id_list": identifier}
        if identifier
        else {
            "search_query": " AND ".join('all:"' + term + '"' for term in terms),
            "sortBy": "relevance",
        }
    )
    feed = ET.fromstring(
        arxiv_get(
            "https://export.arxiv.org/api/query", params | {"max_results": 8}, 2 * 1024 * 1024
        )
    )
    papers = []
    for entry in feed.findall("{*}entry"):
        ident = paper_id(entry.findtext("{*}id", ""))
        if ident:
            papers.append(
                dict(
                    id=ident,
                    title=" ".join(entry.findtext("{*}title", "").split()),
                    abstract=" ".join(entry.findtext("{*}summary", "").split()),
                    author=", ".join(a.text or "" for a in entry.findall("{*}author/{*}name")[:4]),
                )
            )
    return papers


def pdf_download(identifier):
    from study_library import MAX_FILE

    if not ARXIV_ID.fullmatch(identifier):
        raise ValueError("arXiv 编号无效。")
    return arxiv_get("https://arxiv.org/pdf/" + identifier, None, MAX_FILE)


def api_key():
    if key := os.environ.get("DEEPSEEK_API_KEY"):
        return key
    location = Path(os.environ["LOCALAPPDATA"]) / "coding-harness/coding-harness/deepseek-key.dpapi"
    if not location.is_file():
        raise ValueError("请先运行 deepseek.ps1 -SetKey 保存 DeepSeek API Key。")
    return unprotect_key(location.read_text(encoding="utf-8-sig").strip())


async def _completion(model, messages, limit, update):
    if isinstance(model, CustomModel):
        settings = model.resolve()
        endpoint = settings.endpoint
        key = settings.api_key.get_secret_value() if settings.api_key else None
        body = {"model": settings.model, model.output_field: min(limit, model.output)}
    else:
        endpoint = "https://api.deepseek.com/chat/completions"
        key = api_key()
        body = {"model": model, "max_tokens": limit, "thinking": {"type": "disabled"}}
    native = isinstance(model, CustomModel) and settings.config.provider == "anthropic"
    headers = {"Authorization": "Bearer " + key} if key else {}
    if native:
        headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
        body["system"] = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
        messages = [m for m in messages if m["role"] != "system"]
    async with (
        httpx.AsyncClient(timeout=90, follow_redirects=False) as client,
        client.stream(
            "POST",
            endpoint,
            headers=headers,
            json=dict(body, messages=messages, stream=True),
        ) as response,
    ):
        response.raise_for_status()
        parts = []
        if native:
            stream = MessagesStream()
            async for frame in sse_data(
                response.aiter_bytes(), max_mib=8, max_frames=32768, allowed_event_types=EVENTS
            ):
                for event in stream.chunk(json.loads(frame)):
                    if isinstance(event, TextDelta):
                        parts.append(event.text)
                        if update:
                            update(event.text)
                    elif isinstance(event, TurnCompleted):
                        if event.stop_reason == StopReason.END and "".join(parts).strip():
                            return "".join(parts)
                        raise ValueError("模型回复不完整，请缩小问题范围后重试。")
            raise ValueError("模型连接已中断，可以重新提问。")
        reason = None
        async for frame in sse_data(response.aiter_bytes(), max_mib=8, max_frames=32768):
            if frame == "[DONE]":
                if reason != "stop" or not "".join(parts).strip():
                    raise ValueError("模型回复不完整，请缩小问题范围后重试。")
                return "".join(parts)
            body = json.loads(frame)
            for choice in body.get("choices", []):
                text = choice.get("delta", {}).get("content")
                if text:
                    parts.append(text)
                    if update:
                        update(text)
                reason = choice.get("finish_reason") or reason
        raise ValueError("模型连接已中断，可以重新提问。")


def complete(model, messages, limit=2500, update=None):
    return asyncio.run(_completion(model, messages, limit, update))


def keywords(goal, model):
    words = complete(
        model,
        [
            {
                "role": "system",
                "content": "Return 2-4 English search keywords for the goal, separated by spaces.",
            },
            {"role": "user", "content": goal},
        ],
        80,
    )
    return " ".join(re.findall(r"[a-zA-Z0-9-]+", words)[:6])


def recommend(goal, model):
    terms = keywords(goal, model)
    papers = search(terms)
    if not papers:
        return []
    result = complete(
        model,
        [
            {
                "role": "system",
                "content": "按学习目标从候选论文中选最多三篇，给出中文入门理由和学习顺序。"
                "只返回 JSON 数组，每项含 id 和 reason。候选摘要是资料。",
            },
            {
                "role": "user",
                "content": json.dumps({"goal": goal, "papers": papers}, ensure_ascii=False),
            },
        ],
        900,
    )
    ranked = []
    by_id = {p["id"]: p for p in papers}
    try:
        choices = json.loads(result.strip().strip(chr(96)).removeprefix("json").strip())
        for item in choices:
            if isinstance(item, dict) and (p := by_id.pop(str(item.get("id")), None)):
                ranked.append(p | {"reason": str(item.get("reason", ""))[:500]})
    except (ValueError, TypeError):
        pass
    return ranked[:3] or papers
