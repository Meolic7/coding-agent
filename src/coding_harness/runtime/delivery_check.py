"""Check the final patch with the project interpreter in the read-only export container."""

import asyncio
import hashlib
import json
import re
from pathlib import Path, PurePosixPath

from pydantic import Field

from coding_harness.contracts.types import Contract, DeliveryCheck
from coding_harness.contracts.workspace import ChangeSet
from coding_harness.evaluation.candidates import manifest_hash
from coding_harness.evaluation.files import EvaluationDirectory
from coding_harness.runtime.docker_client import DockerRPCError, DockerTransport

# No project imports, startup hooks, bytecode files or tests. The worker consumes only the
# final manifest's paths and hashes. Index diagnostics rather than echoing source text.
_COMPILE = """
import hashlib, json, sys
from pathlib import Path

targets = json.load(sys.stdin)
errors, failed = [], 0
for index, (name, digest, size) in enumerate(targets):
    with Path(name).open('rb') as stream:
        source = stream.read(size + 1)
    if len(source) != size or hashlib.sha256(source).hexdigest() != digest:
        sys.exit('File no longer matches the exported bytes')
    try:
        compile(source, name, 'exec', dont_inherit=True)
    except (SyntaxError, ValueError) as exc:
        failed += 1
        if len(errors) < 20:
            message = type(exc).__name__ + ': ' + str(getattr(exc, 'msg', exc))[:240]
            errors.append(dict(index=index, line=getattr(exc, 'lineno', None), message=message))
print(json.dumps(dict(version=sys.version.split()[0], checked=len(targets), failed=failed,
                      errors=errors)))
"""
CHECK_COMMAND = [
    "sh",
    "-c",
    'exec "${HARNESS_PROJECT_BIN:+$HARNESS_PROJECT_BIN/}python" -I -S -B -W ignore -c "$1"',
    "delivery-check",
    _COMPILE,
]
_PYTHON_SHEBANG = re.compile(
    rb"^#![ \t]*(?:\S*/)?(?:env[ \t]+(?:-S[ \t]+)?)?(?:python|pypy)(?:[0-9.]+)?(?:\s|$)"
)


class _Diagnostic(Contract):
    index: int = Field(ge=0)
    line: int | None
    message: str


class _CompileResult(Contract):
    version: str
    checked: int
    failed: int = Field(ge=0)
    errors: list[_Diagnostic] = Field(max_length=20)


def _targets(directory: Path, expected_hash: object) -> list[tuple[str, str, int]]:
    with EvaluationDirectory(directory) as exported:
        changes = ChangeSet.model_validate(exported.read_json("changes.json", 16 << 20))
    if not changes.complete or not (
        changes.changeset_hash
        == expected_hash
        == manifest_hash([c.model_dump() for c in changes.changes])
    ):
        raise ValueError("无法核实完整的变更清单")
    targets = []
    with EvaluationDirectory(directory / "blobs") as blobs:
        for change in changes.changes:
            if change.new_hash is None:
                continue
            suffix = PurePosixPath(change.path).suffix.lower()
            if suffix not in {".py", ".pyw", ".pyi"}:
                if suffix:
                    continue
                source = blobs.read(change.new_hash, change.size)
                if hashlib.sha256(source).hexdigest() != change.new_hash:
                    raise ValueError("变更文件与导出清单不符")
                if not _PYTHON_SHEBANG.match(source[:256]):
                    continue
            targets.append((change.path, change.new_hash, change.size))
    return targets


async def check_delivery(
    directory: Path,
    expected_hash: object,
    client: DockerTransport,
    container_id: str,
) -> DeliveryCheck:
    try:
        targets = await asyncio.to_thread(_targets, directory, expected_hash)
        if not targets:
            return DeliveryCheck(
                status="not_applicable", summary="已核对变更，无待检查的 Python 文件"
            )
        output = await client.call(
            ["start", "--attach", "--interactive", container_id],
            input_bytes=json.dumps(targets).encode("ascii"),
            timeout_seconds=30,
            limit=64 << 10,
        )
        if output.returncode or output.truncated:
            reason = output.stderr.decode("utf-8", "replace").strip()[:300]
            raise ValueError(reason or f"检查进程未返回完整结果（退出码 {output.returncode}）")
        result = _CompileResult.model_validate_json(output.stdout)
        if (
            result.checked != len(targets)
            or result.failed > result.checked
            or len(result.errors) != min(20, result.failed)
            or any(e.index >= len(targets) for e in result.errors)
        ):
            raise ValueError("检查结果与变更清单不符")
        label = f"Python {result.version} 语法检查"
        if result.failed:
            details = [
                f"{targets[e.index][0]}{':' + str(e.line) if e.line else ''}　{e.message}"
                for e in result.errors
            ]
            if result.failed > len(details):
                details.append(f"另有 {result.failed - len(details)} 个文件未通过语法检查。")
            return DeliveryCheck(
                status="failed",
                summary=f"{label}失败（{result.failed}/{len(targets)} 个文件）",
                details=details,
            )
        return DeliveryCheck(status="passed", summary=f"{label}通过（{len(targets)} 个文件）")
    except (OSError, ValueError, DockerRPCError) as exc:
        reason = "检查超时" if isinstance(exc, TimeoutError) else str(exc)[:300]
        return DeliveryCheck(status="unavailable", summary="交付检查未能完成", details=[reason])
