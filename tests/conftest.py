import pytest

from coding_harness.bootstrap import ORIGINAL
from coding_harness.context.history import HistoryContext
from coding_harness.contracts.types import Budget, content_hash
from coding_harness.core.application import Application
from coding_harness.models.scripted import ScriptedModel
from coding_harness.policy.workspace import WorkspacePolicy
from coding_harness.state.locks import run_lock
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.testing import InMemoryRunner
from coding_harness.tools.executor import Gateway


@pytest.fixture(autouse=True)
def isolated_cli_config(request, tmp_path_factory, monkeypatch):
    # CLI fixtures have their own daemon identity. Never load a developer's live model profile.
    if request.node.get_closest_marker("docker") or request.node.get_closest_marker("live_llm"):
        return
    directory = tmp_path_factory.getbasetemp() / "empty-user-config"
    monkeypatch.setattr("coding_harness.cli.main.user_config_path", lambda _: directory)


@pytest.fixture
def store(tmp_path):
    instance = SQLiteStore(tmp_path / "control" / "state.sqlite3")
    yield instance
    instance.close()


@pytest.fixture
def system(store, tmp_path):
    def build(turns, *, budget=None, runner=None, model=None, sink=None):
        runner = runner or InMemoryRunner(
            {"calculator.py": ORIGINAL}, {("pytest", "-q"): (0, "preset passed", "")}
        )
        model = model or ScriptedModel(turns)
        app = Application(
            model,
            HistoryContext(store),
            Gateway(runner, WorkspacePolicy(), store),
            store,
            lambda run_id: run_lock(tmp_path / "locks", run_id),
            sink or (lambda _: None),
        )
        run = app.create_demo("fix calculator", budget or Budget(), content_hash("test-script"))
        return app, runner, model, run

    return build
