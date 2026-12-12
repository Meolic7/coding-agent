"""Approved, manifest-only Docker builds for desktop project environments."""

import io
import json
import re
import tarfile
from dataclasses import dataclass, replace
from pathlib import Path

from filelock import AsyncFileLock

from coding_harness.runtime.dependency_images import IMAGE
from coding_harness.runtime.docker_client import DockerOutput, DockerRPCError, DockerTransport
from coding_harness.runtime.environment_plan import EnvironmentPlan, normalize_dockerfile

_KEY = re.compile(r"[0-9a-f]{64}")
_RUNTIME = re.compile(r"[0-9]{1,3}(?:\.[0-9]{1,3}){0,2}")
_PINNED = re.compile(r"(?:[a-z0-9][a-z0-9./_:-]{0,253}@)?sha256:[0-9a-f]{64}")
# Whitelist the build inputs independently from the scanner. A workspace or its .npmrc,
# .env, local checkout, build backend and project scripts must never enter the build context.
_INPUTS = {
    "pip": {"requirements.txt"},
    "uv": {"pyproject.toml", "uv.lock"},
    "poetry": {"pyproject.toml", "poetry.lock"},
    "npm": {"package.json", "package-lock.json"},
    "pnpm": {"package.json", "pnpm-lock.yaml"},
    "cargo": {"Cargo.toml", "Cargo.lock"},
    "go": {"go.mod", "go.sum"},
    "dockerfile": {"Dockerfile"},
}
_LABEL = "com.coding-harness.environment"
_METADATA = (
    '{"id":{{json .Id}},"size":{{json .Size}},"os":{{json .Os}},'
    '"user":{{json .Config.User}},"volumes":{{json (index .Config "Volumes")}},'
    '"onbuild":{{json (index .Config "OnBuild")}},"labels":{{json .Config.Labels}}}'
)
_FINISH = "\nWORKDIR /workspace\nUSER 10001:10001\n"
_SYSTEM = "apt-get update && apt-get install -y --no-install-recommends"
_CLEAN = " && rm -rf /var/lib/apt/lists/*"
_INSTALL = " -m pip install --disable-pip-version-check --no-cache-dir --only-binary=:all: "
_MANIFEST = "WORKDIR /tmp/manifests\nCOPY inputs/ ./\n"
_PYTHON_LINK = "ln -s /usr/local/bin/python "


def _python(plan: EnvironmentPlan, source: str) -> str:
    # No project package is installed in the networked stage. The final image receives
    # the isolated interpreter, not the manager's environment or any manifest files.
    other_python = plan.runtime != "3.12"
    tools = []
    if plan.kind == "uv" or other_python:
        tools.append("uv==0.9.18")
    if plan.kind == "poetry":
        tools.append("poetry==2.2.1")
    setup = [
        f"FROM {source} AS deps",
        "USER root",
        "ENV UV_PYTHON_INSTALL_DIR=/opt/managed-python UV_NO_CACHE=1",
        "RUN mkdir -p /opt/managed-python",
    ]
    if tools:
        setup.append(
            "RUN python -m venv /opt/manager && /opt/manager/bin/python"
            + _INSTALL
            + " ".join(tools)
        )
    setup.append(
        f"RUN /opt/manager/bin/uv venv --seed --python {plan.runtime} /opt/project"
        if other_python
        else "RUN python -m venv /opt/project"
    )
    setup.append(_MANIFEST)
    if plan.kind == "pip":
        setup.append("RUN /opt/project/bin/python" + _INSTALL + "-r requirements.txt")
    elif plan.kind == "uv":
        setup.append(
            "RUN UV_PROJECT_ENVIRONMENT=/opt/project /opt/manager/bin/uv --no-config sync "
            "--python /opt/project/bin/python --no-build --no-install-project"
            + (" --locked" if "uv.lock" in plan.files else "")
        )
    else:
        setup.append(
            "RUN VIRTUAL_ENV=/opt/project PATH=/opt/project/bin:$PATH "
            "POETRY_INSTALLER_ONLY_BINARY=:all: /opt/manager/bin/poetry --no-plugins "
            "install --no-root --no-directory --no-interaction"
        )
    setup += [
        f"FROM {source}",
        "COPY --from=deps /opt/managed-python /opt/managed-python",
        "COPY --from=deps /opt/project /opt/project",
        "ENV VIRTUAL_ENV=/opt/project HARNESS_PROJECT_BIN=/opt/project/bin",
    ]
    return "\n".join(setup)


def _node(plan: EnvironmentPlan, source: str) -> str:
    install = (
        "pnpm install --frozen-lockfile --ignore-scripts"
        if plan.kind == "pnpm"
        else ("npm ci" if "package-lock.json" in plan.files else "npm install")
        + " --ignore-scripts --no-audit --no-fund"
    )
    manager = (
        "RUN npm install --global --ignore-scripts --no-audit --no-fund pnpm@10.15.1\n"
        if plan.kind == "pnpm"
        else ""
    )
    # Node's module resolution from /workspace ascends to /node_modules. Keeping this
    # outside the volume also keeps native modules and links out of the exported diff.
    return (
        f"FROM docker.io/library/node:{plan.runtime}-bookworm-slim AS deps\n"
        + manager
        + _MANIFEST
        + "ENV npm_config_manage_package_manager_versions=false\n"
        + f"RUN {install} && mkdir -p node_modules\n"
        + f"FROM {source}\nUSER root\n"
        + f"RUN {_SYSTEM} libatomic1 libstdc++6{_CLEAN}\n"
        + "COPY --from=deps /usr/local/ /opt/project/\n"
        + "COPY --from=deps /tmp/manifests/node_modules /node_modules\n"
        + "RUN --network=none "
        + _PYTHON_LINK
        + "/opt/project/bin/python && "
        + 'for f in /node_modules/.bin/*; do if [ -f "$f" ] && '
        + '[ ! -e "/opt/project/bin/${f##*/}" ]; then ln -s "$f" /opt/project/bin/; fi; done\n'
        + "ENV HARNESS_PROJECT_BIN=/opt/project/bin"
    )


def _prefetch(plan: EnvironmentPlan, source: str) -> str:
    if plan.kind == "go":
        return (
            f"FROM docker.io/library/golang:{plan.runtime}-bookworm AS deps\n"
            + _MANIFEST
            + "RUN GOPROXY=https://proxy.golang.org GOVCS='*:off' GOTOOLCHAIN=local "
            + "go mod download all && mkdir -p /go/pkg/mod\n"
            + f"FROM {source}\nUSER root\n"
            + "COPY --from=deps /usr/local/go /usr/local/go\n"
            + "COPY --from=deps /go/pkg/mod /go/pkg/mod\n"
            + "RUN --network=none "
            + _PYTHON_LINK
            + "/usr/local/go/bin/python\n"
            + "ENV HARNESS_PROJECT_BIN=/usr/local/go/bin GOPROXY=off GOMODCACHE=/go/pkg/mod "
            + "GOTOOLCHAIN=local"
        )
    # A manifest with an implicit target needs an empty target file for cargo fetch.
    return (
        f"FROM docker.io/library/rust:{plan.runtime}-bookworm AS deps\n"
        + _MANIFEST
        + "RUN mkdir src && touch src/lib.rs && cargo fetch --locked\n"
        + f"FROM {source}\nUSER root\n"
        + f"RUN {_SYSTEM} gcc libc6-dev{_CLEAN}\n"
        + "COPY --from=deps /usr/local/rustup /usr/local/rustup\n"
        + "COPY --from=deps /usr/local/cargo /usr/local/cargo\n"
        + "RUN --network=none "
        + _PYTHON_LINK
        + "/usr/local/cargo/bin/python\n"
        + "ENV HARNESS_PROJECT_BIN=/usr/local/cargo/bin CARGO_HOME=/usr/local/cargo "
        + "RUSTUP_HOME=/usr/local/rustup CARGO_NET_OFFLINE=true"
    )


def _archive(plan: EnvironmentPlan, source: str) -> bytes:
    allowed = _INPUTS.get(plan.kind)
    if not allowed or not plan.files or not set(plan.files) <= allowed:
        raise ValueError("项目环境构建输入无效。")
    if plan.kind != "dockerfile" and not _RUNTIME.fullmatch(plan.runtime):
        raise ValueError("项目运行时版本无效。")
    files: dict[str, bytes] = {}
    if plan.kind == "dockerfile":
        recipe = normalize_dockerfile(plan.files["Dockerfile"]).decode("utf-8")
        prefix = "ARG BASE_IMAGE\nFROM ${BASE_IMAGE}\n"
        if not recipe.startswith(prefix):
            raise ValueError("Dockerfile 必须使用受信任的基础镜像。")
        steps = recipe.removeprefix(prefix)
        text = f"FROM {source}\nUSER root\n"
        if "pip install " in steps:
            # Use one wheel-only install. A second invocation of the project's
            # Python could execute a newly installed .pth file with network access.
            packages: list[str] = []
            for line in steps.splitlines():
                if "pip install " in line:
                    packages.extend(
                        line.partition("pip install ")[2].removeprefix("--no-cache-dir ").split()
                    )
                else:
                    text += line + "\n"
            text += (
                "RUN python -m venv /opt/project && /opt/project/bin/python"
                + _INSTALL
                + " ".join(packages)
                + "\nENV VIRTUAL_ENV=/opt/project HARNESS_PROJECT_BIN=/opt/project/bin"
            )
        else:
            text += steps
    else:
        files.update(("inputs/" + name, data) for name, data in plan.files.items())
        if plan.kind in ("pip", "uv", "poetry"):
            text = _python(plan, source)
        elif plan.kind in ("npm", "pnpm"):
            text = _node(plan, source)
        else:
            text = _prefetch(plan, source)
    files["Dockerfile"] = (text + _FINISH).encode()
    buf = io.BytesIO()
    with tarfile.open(mode="w", fileobj=buf) as archive:
        for name, data in sorted(files.items()):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buf.getvalue()


@dataclass(frozen=True)
class _Metadata:
    image: str
    size: int
    key: str
    base: str


class EnvironmentCache:
    """Local content-addressed project images. Only build() can reach a registry."""

    def __init__(self, state: Path, base: str, client: DockerTransport):
        if not IMAGE.fullmatch(base):
            raise ValueError("基础镜像必须使用固定 ID。")
        self.directory = state / "project-environments"
        self.base = base
        self.client = client

    @staticmethod
    def _tag(plan: EnvironmentPlan) -> str:
        if not _KEY.fullmatch(plan.key):
            raise ValueError("无效的项目环境指纹。")
        return "coding-harness-project:" + plan.key

    def _lock(self, plan: EnvironmentPlan) -> AsyncFileLock:
        self._tag(plan)
        self.directory.mkdir(parents=True, exist_ok=True)
        # Keep lock paths below Win32 MAX_PATH in deep desktop state directories.
        # A rare prefix collision only serializes two builds. Tags use the full key.
        return AsyncFileLock(self.directory / (plan.key[:24] + ".lock"), timeout=900)

    async def _call(
        self, args: list[str], message: str, data: bytes | None = None, *, inspect: bool = False
    ) -> DockerOutput | None:
        try:
            timeout = 900 if data else 60 if args[:2] == ["image", "tag"] else 15
            result = await self.client.call(
                args, input_bytes=data, timeout_seconds=timeout, limit=64 * 1024
            )
        except TimeoutError:
            raise ValueError(message + " Docker 操作超时。") from None
        except (DockerRPCError, OSError):
            raise ValueError(message + " 请检查 Docker 服务。") from None
        if result.returncode:
            if inspect and any(
                term in result.stderr.lower() for term in (b"no such image", b"no such object")
            ):
                return None
            # Never forward raw build output: it may contain registry URLs or secrets.
            raise ValueError(message + f" Docker 退出码 {result.returncode}。")
        return result

    async def _inspect(self, ref: str) -> _Metadata | None:
        result = await self._call(
            ["image", "inspect", "--format", _METADATA, ref],
            "无法检查本地项目环境。",
            inspect=True,
        )
        if result is None:
            return None
        try:
            meta = json.loads(result.stdout)
            image, size, labels = meta["id"], meta["size"], meta["labels"]
            if (
                result.truncated
                or not isinstance(image, str)
                or not IMAGE.fullmatch(image)
                or (IMAGE.fullmatch(ref) and ref != image)
                or type(size) is not int
                or size < 0
                or meta["os"] != "linux"
                or meta["user"] != "10001:10001"
                or meta["volumes"]
                or meta["onbuild"]
                or not isinstance(labels, dict)
                or labels.get("com.coding-harness.worker-protocol") != "1"
                or labels.get("com.coding-harness.workspace-fingerprint") != "1"
            ):
                raise ValueError
            return _Metadata(image, size, labels.get(_LABEL, ""), labels.get(_LABEL + "-base", ""))
        except (KeyError, TypeError, ValueError, RecursionError):
            raise ValueError("项目环境镜像元数据无效，需兼容 Linux 沙箱工作镜像。") from None

    async def lookup(self, plan: EnvironmentPlan) -> str | None:
        if plan.kind == "base":
            return self.base
        if plan.kind == "image":
            if not _PINNED.fullmatch(plan.custom_image):
                raise ValueError("自定义镜像必须指定不可变 ID 或摘要。")
            meta = await self._inspect(plan.custom_image)
            if meta is None:
                raise ValueError("本地找不到自定义镜像，请先导入兼容的执行镜像。")
            return meta.image
        if plan.kind not in _INPUTS:
            raise ValueError("不支持该项目环境类型。")
        meta = await self._inspect(self._tag(plan))
        if meta is None:
            return None
        if meta.base != self.base or meta.key != plan.key or meta.image == self.base:
            raise ValueError("项目环境缓存标识不匹配。")
        return meta.image

    async def size(self, image: str) -> int:
        if not IMAGE.fullmatch(image):
            raise ValueError("无效的镜像 ID。")
        meta = await self._inspect(image)
        if meta is None:
            raise ValueError("本地找不到项目环境镜像。")
        return meta.size

    async def build(self, plan: EnvironmentPlan, *, rebuild: bool = False) -> str:
        if plan.kind in ("base", "image"):
            image = await self.lookup(plan)
            assert image is not None
            return image
        plan = replace(plan, files=dict(plan.files))
        async with self._lock(plan):
            cached = await self.lookup(plan)
            if cached and not rebuild:
                return cached
            # Docker's local builder resolves a name rather than an image ID in FROM.
            source = "coding-harness-verified-base:" + self.base[7:]
            archive = _archive(plan, source)
            await self._call(["image", "tag", self.base, source], "无法准备基础镜像。")
            # Docker Desktop names the engine builder after its active context.
            context = await self._call(["context", "show"], "无法读取 Docker 上下文。")
            assert context is not None
            builder = context.stdout.decode("ascii", "replace").strip()
            if context.truncated or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,126}", builder):
                raise ValueError("Docker 上下文名称无效。")
            args = [
                "build",
                "--builder",
                builder,
                "--pull=false",
                "--progress=plain",
                "--label",
                f"{_LABEL}={plan.key}",
                "--label",
                f"{_LABEL}-base={self.base}",
                "--tag",
                self._tag(plan),
            ]
            if rebuild:
                args.append("--no-cache")
            await self._call(
                [*args, "-"],
                f"{plan.kind} 环境构建失败，请检查锁文件、依赖版本和构建网络。",
                archive,
            )
            image = await self.lookup(plan)
            if image is None:
                raise ValueError("构建后未找到对应的项目环境镜像。")
            return image

    async def clean(self, plan: EnvironmentPlan) -> bool:
        if plan.kind in ("base", "image"):
            return False
        async with self._lock(plan):
            if await self.lookup(plan) is None:
                return False
            # Never remove by ID, prune global build cache, force-remove an in-use
            # image, or remove an operator-defined tag.
            await self._call(
                ["image", "rm", "--no-prune", self._tag(plan)], "无法移除项目环境缓存。"
            )
            return True
