"""Bounded asynchronous Docker CLI transport. Never interprets a shell command."""

import asyncio
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

if sys.platform == "win32":
    _PROCESS_GROUP_FLAGS = subprocess.CREATE_NEW_PROCESS_GROUP
else:
    _PROCESS_GROUP_FLAGS = 0


@dataclass(frozen=True)
class DockerOutput:
    returncode: int
    stdout: bytes
    stderr: bytes
    truncated: bool = False


class DockerTransport(Protocol):
    async def call(
        self,
        arguments: list[str],
        *,
        input_bytes: bytes | None = None,
        timeout_seconds: float = 10,
        limit: int = 1024 * 1024,
    ) -> DockerOutput: ...
    async def copy_out(
        self,
        arguments: list[str],
        destination: Path,
        *,
        timeout_seconds: float = 30,
        limit: int = 150 * 1024 * 1024,
    ) -> None: ...
    async def copy_in(
        self,
        arguments: list[str],
        source: Path,
        *,
        timeout_seconds: float = 30,
        limit: int = 150 * 1024 * 1024,
    ) -> None: ...


class DockerRPCError(Exception):
    """Fixed diagnostics; the caller must reconcile side effects of interrupted RPCs."""


def docker_executable() -> str | None:
    if os.name != "nt":
        return shutil.which("docker")
    # CreateProcess can search the current directory before PATH for an unqualified name.
    for entry in os.get_exec_path():
        directory = Path(entry.strip('"'))
        if not directory.is_absolute():
            continue
        candidate = directory / "docker.exe"
        try:
            if candidate.is_file():
                return str(candidate)
        except OSError:
            continue
    return None


class BoundedProcess:
    """Transport for a fixed trusted executable, selected only by control-plane code."""

    def __init__(self, executable: str | None) -> None:
        self.executable = executable

    async def _run(
        self,
        arguments: list[str],
        *,
        input_bytes: bytes | None,
        timeout_seconds: float,
        limit: int,
        destination: Path | None,
        source: Path | None = None,
    ) -> DockerOutput:
        if self.executable is None:
            raise FileNotFoundError("DOCKER_CLI_MISSING")
        output = (
            os.fdopen(os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")
            if destination is not None
            else None
        )
        incoming = None
        try:
            if source is not None:
                incoming = os.fdopen(os.open(source, os.O_RDONLY), "rb")
                if os.fstat(incoming.fileno()).st_size > limit:
                    raise DockerRPCError("DOCKER_COPY_SIZE_LIMIT")
            process = await asyncio.create_subprocess_exec(
                self.executable,
                *arguments,
                stdin=asyncio.subprocess.PIPE
                if input_bytes is not None or incoming is not None
                else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                # The controller handles terminal interrupts and settles the child explicitly.
                creationflags=_PROCESS_GROUP_FLAGS,
                start_new_session=sys.platform != "win32",
            )
        except BaseException:
            if output is not None:
                output.close()
            if incoming is not None:
                incoming.close()
            raise
        assert process.stdout is not None and process.stderr is not None
        captured = [bytearray(), bytearray()]
        # A live file read carries at most a 2 MiB source plus its private framing.
        capture_limit = (
            2 * 1024 * 1024 + 1024 if source is None and destination is None else 1024 * 1024
        )
        remaining = min(limit, capture_limit)
        truncated = False
        written = 0

        async def drain(stream: asyncio.StreamReader, index: int) -> None:
            nonlocal remaining, truncated, written
            while chunk := await stream.read(65536):
                if index == 0 and output is not None:
                    written += len(chunk)
                    if written > limit:
                        raise DockerRPCError("DOCKER_COPY_SIZE_LIMIT")
                    output.write(chunk)
                    continue
                taken = min(len(chunk), remaining)
                captured[index].extend(chunk[:taken])
                remaining -= taken
                truncated |= taken < len(chunk)

        async def send() -> None:
            if process.stdin is not None:
                try:
                    if incoming is not None:
                        total = 0
                        while chunk := incoming.read(65536):
                            total += len(chunk)
                            if total > limit:
                                raise DockerRPCError("DOCKER_COPY_SIZE_LIMIT")
                            process.stdin.write(chunk)
                            await process.stdin.drain()
                    else:
                        process.stdin.write(input_bytes or b"")
                        await process.stdin.drain()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    process.stdin.close()

        tasks = [
            asyncio.create_task(drain(process.stdout, 0)),
            asyncio.create_task(drain(process.stderr, 1)),
            asyncio.create_task(send()),
        ]
        try:
            async with asyncio.timeout(timeout_seconds):
                await asyncio.gather(*tasks)
                returncode = await process.wait()
            return DockerOutput(returncode, bytes(captured[0]), bytes(captured[1]), truncated)
        except BaseException:
            # This only reaps the CLI. Container stop/verification belongs to DockerRunner.
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await process.wait()
            raise
        finally:
            if output is not None:
                output.close()
            if incoming is not None:
                incoming.close()

    async def call(
        self,
        arguments: list[str],
        *,
        input_bytes: bytes | None = None,
        timeout_seconds: float = 10,
        limit: int = 1024 * 1024,
    ) -> DockerOutput:
        return await self._run(
            arguments,
            input_bytes=input_bytes,
            timeout_seconds=timeout_seconds,
            limit=limit,
            destination=None,
        )

    async def copy_out(
        self,
        arguments: list[str],
        destination: Path,
        *,
        timeout_seconds: float = 30,
        limit: int = 150 * 1024 * 1024,
    ) -> None:
        result = await self._run(
            arguments,
            input_bytes=None,
            timeout_seconds=timeout_seconds,
            limit=limit,
            destination=destination,
        )
        if result.returncode:
            raise DockerRPCError(
                f"DOCKER_COPY_FAILED (exit {result.returncode}): "
                + result.stderr[:400].decode("utf-8", errors="replace").strip()
            )

    async def copy_in(
        self,
        arguments: list[str],
        source: Path,
        *,
        timeout_seconds: float = 30,
        limit: int = 150 * 1024 * 1024,
    ) -> None:
        result = await self._run(
            arguments,
            input_bytes=None,
            timeout_seconds=timeout_seconds,
            limit=limit,
            destination=None,
            source=source,
        )
        if result.returncode:
            raise DockerRPCError("DOCKER_COPY_FAILED")


class DockerCLI(BoundedProcess):
    def __init__(self) -> None:
        super().__init__(docker_executable() if os.name == "nt" else "docker")
