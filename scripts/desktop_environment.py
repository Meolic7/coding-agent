"""Project environment controls for the Windows WebView, independent of model settings."""

import asyncio
from dataclasses import asdict
from pathlib import Path

from platformdirs import user_config_path

from coding_harness.config import load_config
from coding_harness.memory.service import project_identity
from coding_harness.runtime.docker_client import DockerCLI
from coding_harness.runtime.doctor import docker_report
from coding_harness.runtime.environment_build import EnvironmentCache
from coding_harness.runtime.environment_host import host_command, host_path, sync_host
from coding_harness.runtime.environment_source import (
    EnvironmentOptions,
    preferences,
    project_inputs,
    save_preferences,
)


async def _image(state, base, plan, operation, rebuild):
    cache = EnvironmentCache(state, base, DockerCLI())
    message = ""
    if operation in {"clean", "build"} and plan.kind in {"image", "base"}:
        raise ValueError("基础镜像和自定义镜像无需构建或清理。")
    if operation == "clean":
        removed = await cache.clean(plan)
        message = "已移除当前环境的缓存标签。" if removed else "当前环境没有缓存。"
    if operation == "build":
        await cache.build(plan, rebuild=rebuild)
        message = "项目环境已就绪，后续任务可复用。"
    image = await cache.lookup(plan)
    return dict(cached=bool(image), size=await cache.size(image) if image else 0, message=message)


def environment_action(state: Path, project: Path, parent: Path | None, data: dict) -> dict:
    op = data.get("operation")
    if op not in {"inspect", "save", "clean", "build", "host_sync"}:
        raise ValueError("无法识别的环境操作。")
    project = project.resolve(strict=True)
    if (
        not project.is_dir()
        or project.is_relative_to(state.resolve())
        or state.resolve().is_relative_to(project)
    ):
        raise ValueError("项目目录不能与应用数据目录重叠。")
    identity = project_identity(project)
    info = dict(
        **asdict(EnvironmentOptions()),
        source="原项目",
        files=[],
        packages=[],
        cached=False,
        size=0,
        error="",
        warning="",
        key="",
        kind="",
        runtime="",
        locked=False,
        host_command="",
        host_key="",
        host_path="",
        message="",
        docker_notice="",
    )
    try:
        options = (
            EnvironmentOptions(
                mode=data.get("mode", "auto"),
                custom_image=data.get("custom_image", "").strip()
                if data.get("mode") == "image"
                else "",
                dockerfile=data.get("dockerfile", "Dockerfile").strip()
                if data.get("mode") == "dockerfile"
                else "Dockerfile",
            )
            if op == "save"
            else preferences(state, identity)
        )
        info.update(asdict(options))
        host_files = project_inputs(project, options)
        effective = project_inputs(project, options, parent) if parent else host_files
        pending = effective != host_files
        config = load_config(None, user_config_path("coding-harness") / "config.toml")
        report = docker_report(config.sandbox)
        base = report.image_id or "sha256:" + "0" * 64
        plan = options.plan(effective, base, identity)
        if op in {"build", "clean"} and data.get("key") != plan.key:
            raise ValueError("项目环境或依赖文件已变化，请重新扫描后确认。")
        info.update(
            key=plan.key,
            kind=plan.kind,
            runtime=plan.runtime,
            locked=plan.locked,
            warning=plan.warning,
            packages=list(plan.packages),
            files=sorted(effective if options.mode != "auto" else plan.files),
        )
        if plan.kind == "dockerfile":
            info["recipe"] = plan.files["Dockerfile"].decode("utf-8")
        if pending:
            info.update(
                source="原项目 + 当前会话未应用的补丁",
                warning=(plan.warning + " 请先写回依赖文件，再同步到本机。").strip(),
            )
        elif command := host_command(plan):
            host_plan = options.plan(host_files, "windows-host-v1", identity)
            target = host_path(state, host_plan)
            info.update(host_command=command, host_path=str(target))
            if not target.exists():
                info["host_key"] = host_plan.key
        if op == "host_sync":
            if not info["host_key"] or data.get("key") != info["host_key"]:
                raise ValueError("本机环境未就绪或依赖已变化。请先写回补丁，再重新扫描确认。")
            path = sync_host(state, host_plan)
            info.update(host_key="", host_path=str(path), message="已同步到独立的本机环境。")
        if report.image_id and not report.blockers:
            try:
                result = asyncio.run(_image(state, base, plan, op, data.get("rebuild") is True))
                if op == "host_sync":
                    result.pop("message")
                info.update(result)
            except (ValueError, OSError, TimeoutError) as exc:
                if op not in {"inspect", "host_sync"}:
                    raise
                info.update(docker_notice=str(exc))
        elif op in {"build", "clean"}:
            raise ValueError("请先启动 Docker Desktop 并准备基础镜像。")
        else:
            info.update(
                docker_notice="Docker 暂不可用，未检查镜像缓存。请检查 Docker Desktop 和基础镜像。"
            )
        if op == "save":
            save_preferences(state, identity, options)
            info.update(message="已保存到当前项目。")
    except (ValueError, OSError, TimeoutError) as exc:
        if op != "inspect":
            raise
        info.update(error=str(exc))
    return info
