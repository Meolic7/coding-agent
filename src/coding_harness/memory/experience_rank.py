"""Offline, project-local ranking of previously validated evidence.

The caller enforces project boundaries and rechecks the workspace. Popularity can
break close ties, but cannot admit an irrelevant observation or override expiry.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from coding_harness.memory.experience_encoder import Encoder


@dataclass(frozen=True)
class Candidate:
    id: str
    kind: str
    summary: str
    terms: tuple[str, ...]
    created: datetime
    uses: int = 0
    occurrences: int = 1
    feedback: float = 0.0


@dataclass(frozen=True)
class Ranked:
    id: str
    score: float
    relevance: float
    importance: float


# Hard expiry counts from the observation itself. Reading it never extends that lifetime.
_TTL = {"test": 180, "build": 180, "recovery": 120, "structure": 60, "failure": 45, "change": 45}
_LABEL = {
    "test": "测试命令",
    "build": "构建命令",
    "failure": "历史运行失败",
    "recovery": "曾修复的错误",
    "structure": "目录结构",
    "change": "历史文件变更",
}


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


def _age(item: Candidate, now: datetime) -> float:
    return max(0.0, (_utc(now) - _utc(item.created)).total_seconds() / 86400)


def expires_at(item: Candidate) -> datetime:
    return _utc(item.created) + timedelta(days=_TTL.get(item.kind, 0))


def expired(item: Candidate, now: datetime) -> bool:
    return _utc(now) >= expires_at(item)


def importance(item: Candidate, now: datetime) -> float:
    if expired(item, now):
        return 0.0
    # Half-life is half the retention window. Repeat observations have more
    # weight than citations, which may simply reflect earlier ranking decisions.
    frequency = min(4, max(0, item.occurrences - 1)) / 4
    uses = min(5, max(0, item.uses)) / 5
    decay = math.exp2(-2 * _age(item, now) / _TTL[item.kind])
    weight = 0.7 + 0.2 * frequency + 0.1 * uses + item.feedback
    return min(1.0, max(0.0, weight)) * decay


_INTENTS = {
    "test": r"测试|用例|回归|单测|\b(?:tests?|testing|pytest|unittest|jest|vitest|rspec)\b",
    "build": r"构建|编译|打包|打轮子|\b(?:builds?|building|compil\w+|bundl\w+|wheels?)\b",
    "failure": r"失败|出错|错误|异常|报错|未通过|\b(?:fail\w*|\w*errors?|exceptions?)\b",
    "recovery": r"解决|修复|排查|恢复|\b(?:fix(?:es|ed|ing)?|resolv\w+|recover\w*)\b",
    "structure": (
        r"结构|目录|文件树|有哪些文件|文件列表|"
        r"\b(?:structure|tree|layout|directories|directory|list (?:the )?files)\b"
    ),
    "change": r"改动|变更|改过|修改了|改了|补丁|\b(?:changes?|changed|modified|patch|diff)\b",
    "missing": (
        r"模块缺失|缺少依赖|缺少模块|导入失败|找不到模块|modulenotfound|importerror|"
        r"missing module|no module named|err_module_not_found|cannot find module"
    ),
    "assertion": r"断言|\bassert(?:ion|ions|ionerror)?\b",
    "timeout": r"超时|timeout|timed out",
    "permission": r"权限|permission|access denied",
    "syntax": r"语法|syntax",
    "type": r"类型错误|typeerror|type error",
    "file": r"文件不存在|找不到文件|filenotfound|file not found",
    "empty": r"未发现测试|没有找到测试|no tests ran",
}
_DIAGNOSTICS = _INTENTS.keys() - _TTL.keys()
_SIGNALS = {k: re.compile(v, re.I) for k, v in _INTENTS.items()}
_STOP = frozenset(
    "the and for how can this that what project file files code please run running "
    "test tests build src lib app py js ts go rs md json python python3 "
    "项目 目录 文件 运行 执行 退出 变更 命令 修改 失败 成功".split()
)
_GREETING = re.compile(
    r"(?:你好|您好|早上好|谢谢|多谢|hi|hey|hello|thanks|thank you)[!！?？,.，。\s]*", re.I
)
# Single words like "test" and "build" are ambiguous in ordinary conversation.
_CONTEXT = re.compile(
    r"项目|仓库|命令|代码|文件|执行|运行|脚本|前端|后端|单测|回归|编译|依赖|结构|之前|上次|先前|跑|构建|打包|模块|"
    r"\b(?:project|suite|unit|repo(?:sitory)?|run|rerun|command|ci|compile|code|script|"
    r"source|director(?:y|ies)|files?|package|module|frontend|backend|previous(?:ly)?)\b",
    re.I,
)
_DENSE_MATCH = 0.55


def _normalized(text: str) -> str:
    return unicodedata.normalize("NFKC", text).strip().replace("\\", "/")


def _signals(text: str) -> set[str]:
    text = re.sub(r"[\u3400-\u9fff]+", lambda m: f" {m[0]} ", text)
    return {key for key, pattern in _SIGNALS.items() if pattern.search(text)}


def _tokens(text: str) -> set[str]:
    """Keep source identifiers intact as well as matching snake/camel case components."""
    result: set[str] = set()
    for token in re.findall(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*|[\u3400-\u9fff]+", text):
        if token[0].isascii():
            result.add(token.strip(".-").casefold())
            parts = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", token)
            result.update(part.casefold() for part in re.split(r"[- ._]+", parts))
        else:
            result.update(token[i : i + 2] for i in range(len(token) - 1))
    return {t for t in result if len(t) >= 2 and t not in _STOP and not t.isdecimal()}


def _terms(item: Candidate) -> str:
    # The generated prose includes common prefixes such as "上次在项目根目录".
    # Rank identifiers from the original evidence rather than matching that boilerplate.
    return _normalized(" ".join(term[:256] for term in item.terms[:64]) or item.summary[:512])


def _overlap(query: str, texts: list[str]) -> list[float]:
    """IDF-weighted coverage of the query's identifiers known to this project."""
    docs = [_tokens(text) for text in texts]
    df = Counter(word for doc in docs for word in doc)
    weights = {
        w: 1 + math.log((len(docs) + 1) / (df[w] + 1)) for w in sorted(_tokens(query)) if w in df
    }
    total = sum(weights.values()) or 1.0
    return [sum(v for w, v in weights.items() if w in doc) / total for doc in docs]


def _unit(vector: Sequence[float]) -> list[float]:
    if not 1 <= len(vector) <= 4096:
        raise ValueError("Invalid encoder dimension")
    values = [float(x) for x in vector]
    norm = math.hypot(*values)
    if not math.isfinite(norm) or norm <= 1e-12:
        raise ValueError("Invalid encoder norm")
    return [x / norm for x in values]


def _dense(query: str, docs: list[str], embed: Encoder | None) -> list[float] | None:
    if embed is not None:
        try:
            rows = embed([query[:1024], *(text[:1024] for text in docs)])
            if len(rows) == len(docs) + 1:
                q = _unit(rows[0])
                return [
                    min(1.0, max(0.0, sum(a * b for a, b in zip(q, _unit(row), strict=True))))
                    for row in rows[1:]
                ]
        except Exception:
            # A local inference failure must not block a task or disable keyword retrieval.
            pass
    return None


def rank(
    query: str,
    candidates: list[Candidate],
    now: datetime,
    *,
    embed: Encoder | None = None,
    limit: int = 3,
) -> list[Ranked]:
    return rank_with_method(query, candidates, now, embed=embed, limit=limit)[0]


def rank_with_method(
    query: str,
    candidates: list[Candidate],
    now: datetime,
    *,
    embed: Encoder | None = None,
    limit: int = 3,
) -> tuple[list[Ranked], bool]:
    """Return hits and whether dense inference actually contributed to ranking."""
    query = _normalized(query[:4096])
    if limit <= 0 or not query or _GREETING.fullmatch(query):
        return [], False
    items = [item for item in candidates if not expired(item, now)]
    if not items:
        return [], False
    terms = [_terms(item) for item in items]
    docs = [
        f"{_LABEL[item.kind]} {item.summary[:512]} {text}"
        for item, text in zip(items, terms, strict=True)
    ]
    lexical = _overlap(query, terms)
    vectors = _dense(query, docs, embed)
    cosine = vectors if vectors is not None else [0.0] * len(docs)
    intent = _signals(query)
    has_identifier = any(lexical)
    diagnostics = intent & _DIAGNOSTICS
    preferred = intent & _TTL.keys()
    broad = len(intent) == 1 and bool(preferred) and len(query) > 6 and not _CONTEXT.search(query)
    if diagnostics or "failure" in intent:
        preferred = {"failure", "recovery"}
    elif intent == {"recovery"}:
        preferred = set()
    result = []
    for item, text, tokens, dense in zip(items, terms, lexical, cosine, strict=True):
        concepts = _signals(text) | {item.kind}
        if item.kind == "recovery":
            concepts.add("failure")
        if diagnostics and not diagnostics & concepts and dense < _DENSE_MATCH:
            continue
        # Don't fill the retrieval quota with generic matches if the user has
        # identified a specific file, package manager, or error in the corpus.
        if not tokens and (has_identifier or broad) and dense < _DENSE_MATCH:
            continue
        # A broad "fix" is not, by itself, a reason to inject old repairs.
        coverage = len(intent & concepts) / max(1, len(intent))
        if intent == {"recovery"}:
            coverage = 0.0
        if not tokens and coverage < 0.6 and dense < _DENSE_MATCH:
            continue
        # Rely most on code identifiers, then on bilingual concepts. Cosine
        # similarity also supports paraphrases with no shared words.
        lexical_score = 0.65 * tokens + 0.35 * coverage
        relevance = max(lexical_score, 0.58 * coverage, 0.8 * dense)
        relevance += (1 - relevance) * 0.35 * dense
        if preferred and item.kind not in preferred:
            relevance *= 0.45
        if relevance < 0.33:
            continue
        utility = importance(item, now)
        score = relevance * (0.82 + 0.18 * utility)
        result.append(Ranked(item.id, score, relevance, utility))
    result.sort(key=lambda row: (-row.score, -row.relevance, row.id))
    return result[:limit], vectors is not None
