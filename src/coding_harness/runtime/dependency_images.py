"""Desktop-controlled verification images. Build inputs never include project files."""

import hashlib
import json
import os
import re
from pathlib import Path

from filelock import AsyncFileLock

from coding_harness.runtime.docker_client import DockerTransport
from coding_harness.runtime.workspaces import _control_io_path

IMAGE = re.compile(r"sha256:[a-f0-9]{64}")
BROWSER = (
    "ENV PLAYWRIGHT_BROWSERS_PATH=/opt/harness/browsers\n"
    "RUN apt-get update && apt-get install -y --no-install-recommends libatomic1\n"
    "RUN python -m pip install --no-cache-dir playwright\n"
    "RUN python -m playwright install --with-deps chromium && "
    "chmod -R a+rX /opt/harness/browsers && rm -rf /var/lib/apt/lists/*"
)
# Only trusted recipes run during a build. Model arguments are never Dockerfile fragments.
RECIPES = {
    "playwright": ("Python Playwright + Chromium", BROWSER),
    "node": ("Node.js + npm", "nodejs npm"),
    "chromium": ("Chromium", "chromium"),
    "jq": ("jq", "jq"),
    "pytest": ("pytest", "RUN python -m pip install --no-cache-dir pytest"),
    "yaml": ("PyYAML", "RUN python -m pip install --no-cache-dir PyYAML"),
    "PIL": ("Pillow", "RUN python -m pip install --no-cache-dir Pillow"),
    "requests": ("requests", "RUN python -m pip install --no-cache-dir requests"),
}
ALIASES = {"nodejs": "node", "npm": "node", "npx": "node", "chromium-browser": "chromium"}


def recipe_for(package: str) -> tuple[str, str]:
    if package in RECIPES:
        return RECIPES[package]
    if package.startswith("apt:") and re.fullmatch(r"[a-z0-9][a-z0-9+.-]{0,79}", package[4:]):
        name = package[4:]
        return f"Debian 软件包 {name}", name
    raise ValueError("无法确定依赖的安装来源")


def desktop_enabled() -> bool:
    return os.environ.get("HARNESS_DESKTOP_VERIFICATION") == "1"


class ImageCache:
    def __init__(self, state: Path, base: str, client: DockerTransport, *, scope: str = ""):
        if not IMAGE.fullmatch(base):
            raise ValueError("Invalid base image")
        self.client = client
        self.base = base
        self.directory = _control_io_path(state / "verification-images")
        self.key = hashlib.sha256((base + ":" + scope).encode()).hexdigest() if scope else base[7:]
        self.tag = "coding-harness-verification:" + self.key

    async def current(self) -> tuple[str, set[str]]:
        fmt = '{{json .Id}} {{json (index .Config.Labels "com.coding-harness.dependencies")}}'
        result = await self.client.call(["image", "inspect", "--format", fmt, self.tag])
        if result.returncode:
            if b"no such" in result.stderr.lower():
                return self.base, set()
            raise ValueError("无法检查依赖镜像：" + result.stderr.decode(errors="replace")[-400:])
        image, labels = result.stdout.decode().strip().split(" ", 1)
        image, labels = json.loads(image), json.loads(labels)
        if not isinstance(labels, str) or not isinstance(image, str):
            raise ValueError("依赖镜像元数据无效")
        base, *packages = labels.split(",")
        for package in packages:
            recipe_for(package)
        if not IMAGE.fullmatch(image) or base != self.base:
            raise ValueError("依赖镜像标识不匹配")
        return image, set(packages)

    async def install(self, package: str) -> str:
        self.directory.mkdir(exist_ok=True)
        async with AsyncFileLock(self.directory / (self.key + ".lock"), timeout=900):
            parent, packages = await self.current()
            if package in packages:
                return parent
            recipe = recipe_for(package)[1]
            if not recipe.startswith(("ENV ", "RUN ")):
                recipe = (
                    "RUN apt-get update && apt-get install -y --no-install-recommends "
                    + recipe
                    + " && rm -rf /var/lib/apt/lists/*"
                )
            source = "coding-harness-verified-base:" + parent[7:]
            await self._call(["image", "tag", parent, source])
            labels = ",".join([self.base, *sorted(packages | {package})])
            dockerfile = (
                f"FROM {source}\nUSER root\n{recipe}\nUSER 10001:10001\n"
                f'LABEL com.coding-harness.dependencies="{labels}"\n'
            )
            await self._call(
                ["build", "--pull=false", "--progress=plain", "--tag", self.tag, "-"],
                dockerfile.encode(),
            )
            image, installed = await self.current()
            if package not in installed:
                raise ValueError("构建后未能核对镜像依赖")
            return image

    async def _call(self, argv: list[str], data: bytes | None = None) -> None:
        result = await self.client.call(argv, input_bytes=data, timeout_seconds=900, limit=1 << 20)
        if result.returncode:
            detail = result.stderr.decode(errors="replace").strip()
            lines = [
                line
                for line in detail.splitlines()
                if any(
                    term in line.lower()
                    for term in ("error", "failed", "unable", "not found", "e: ")
                )
                and "failed to solve:" not in line
            ]
            raise ValueError(
                "\n".join(lines[-8:])[-1800:]
                or detail[-1200:]
                or f"Docker 退出码 {result.returncode}"
            )
