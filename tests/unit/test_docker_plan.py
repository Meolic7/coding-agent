import pytest

from coding_harness.config import SandboxConfig
from coding_harness.runtime.docker_plan import SandboxUnavailable, create_plan
from coding_harness.runtime.doctor import DockerReport

pytestmark = pytest.mark.unit
RUN = "run_" + "a" * 32
ATTEMPT = "attempt_" + "b" * 32
IMAGE = "sha256:" + "c" * 64


def ready_report(**changes):
    return DockerReport.model_validate(
        {
            "status": "PREFLIGHT_READY_NOT_VERIFIED",
            "daemon_reachable": True,
            "server_os": "linux",
            "memory_limit": True,
            "pids_limit": True,
            "cpu_limit": True,
            "seccomp": True,
            "image_status": "AVAILABLE",
            "image_id": IMAGE,
            "blockers": [],
            **changes,
        }
    )


def test_plan_has_fixed_isolation_flags_and_no_host_mount_or_published_ports():
    plan = create_plan(SandboxConfig(), ready_report(), RUN, ATTEMPT, ["pytest", "-q"])
    argv = plan.argv
    assert argv[argv.index("--network") + 1] == "none"
    assert argv[argv.index("--user") + 1] == "10001:10001"
    assert argv[argv.index("--cap-drop") + 1] == "ALL"
    assert argv[argv.index("--memory") + 1] == "1024m"
    assert argv[argv.index("--pids-limit") + 1] == "128"
    assert (
        argv[argv.index("--mount") + 1]
        == f"type=volume,src=harness-{RUN},dst=/workspace,volume-nocopy"
    )
    assert "--read-only" in argv and "no-new-privileges=true" in argv
    assert (
        "--privileged" not in argv and "--publish" not in argv and "type=bind" not in " ".join(argv)
    )
    assert argv[-3:] == [IMAGE, "pytest", "-q"]
    assert argv.count("--interactive") == 1
    assert argv.count("--entrypoint=") == 1
    assert argv.count("HARNESS_EXECUTION_PROTOCOL=1") == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"memory_limit": False},
        {"pids_limit": False},
        {"cpu_limit": False},
        {"seccomp": False},
        {"server_os": "windows"},
        {"image_id": "python:latest"},
        {"status": "BLOCKED_ENVIRONMENT"},
    ],
)
def test_incomplete_preflight_cannot_produce_an_execution_plan(changes):
    with pytest.raises(SandboxUnavailable):
        create_plan(SandboxConfig(), ready_report(**changes), RUN, ATTEMPT, ["true"])


def test_docker_option_text_in_command_does_not_change_container_flags():
    command = ["echo", "--privileged", "--network=host", "$(touch /host)"]
    plan = create_plan(SandboxConfig(), ready_report(), RUN, ATTEMPT, command, cwd="源码 目录")
    assert plan.argv[plan.argv.index(IMAGE) + 1 :] == command
    assert plan.argv[plan.argv.index("--workdir") + 1] == "/workspace/源码 目录"


def test_ready_report_for_a_different_configured_image_cannot_be_reused():
    config = SandboxConfig(image=IMAGE)
    with pytest.raises(SandboxUnavailable):
        create_plan(
            config, ready_report(image_reference="sha256:" + "d" * 64), RUN, ATTEMPT, ["true"]
        )
    plan = create_plan(config, ready_report(image_reference=IMAGE), RUN, ATTEMPT, ["true"])
    assert plan.argv[-2:] == [IMAGE, "true"]


def test_readonly_plan_mounts_volume_readonly_and_clears_injected_proxy_defaults():
    argv = create_plan(
        SandboxConfig(), ready_report(), RUN, ATTEMPT, ["python"], readonly=True
    ).argv
    assert argv[argv.index("--mount") + 1].endswith(",readonly")
    assert all(
        f"{key}=" in argv for key in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy")
    )


@pytest.mark.parametrize(
    "run_id,attempt,cwd",
    [
        ("--privileged", ATTEMPT, "."),
        (RUN, "../../host", "."),
        (RUN, ATTEMPT, "../host"),
        (RUN, ATTEMPT, "C:\\host"),
    ],
)
def test_model_input_cannot_set_docker_identity_or_escape_cwd(run_id, attempt, cwd):
    with pytest.raises(ValueError):
        create_plan(SandboxConfig(), ready_report(), run_id, attempt, ["true"], cwd=cwd)
