import pytest

from coding_harness.testing import InMemoryRunner
from coding_harness.tools.python_symbols import symbol_search
from coding_harness.tools.schema import normalize

pytestmark = pytest.mark.unit


def lookup(files, symbol, mode="references", path=".", limit=100):
    data, partial = symbol_search(
        [(name, len(body)) for name, body in files.items()],
        files.__getitem__,
        symbol,
        mode,
        path,
        limit,
        1,
    )
    return [(h["path"], h["line"], h["symbol"]) for h in data["matches"]], partial


def test_same_named_functions_and_reexported_aliases():
    files = {
        "src/app/core.py": b"def send(): pass\n",
        "src/app/other.py": b"def send(): pass\n",
        "src/app/__init__.py": b"from .core import send as emit\n",
        "src/app/client.py": (
            b"from . import emit as deliver\nimport app.core as api\n"
            b"from .other import send\ndeliver()\napi.send()\nsend()\n"
            b"def local(deliver):\n    deliver()\n"
        ),
    }
    defs, clipped = lookup(files, "send", "definition")
    assert not clipped
    assert {h[2] for h in defs} == {"app.core.send", "app.other.send"}
    hits, _ = lookup(files, "app.core.send", path="src/app/client.py")
    assert [h[1] for h in hits] == [1, 4, 5]
    assert lookup(files, "app.other.send", path="src/app/client.py")[0] == [
        ("src/app/client.py", 3, "app.other.send"),
        ("src/app/client.py", 6, "app.other.send"),
    ]
    assert lookup(files, "send", "definition", limit=1)[1]


def test_method_nested_scope_and_partial_analysis():
    files = {
        "model.py": (
            b"class Box:\n    def size(self): return 1\n    def report(self): return self.size()\n"
        ),
        "oops.py": b"def (",
    }
    hits, partial = lookup(files, "model.Box.size")
    assert hits == [("model.py", 3, "model.Box.size")] and partial
    assert normalize("search", {"query": "size", "mode": "text"}) == normalize(
        "search", {"query": "size"}
    )
    with pytest.raises(ValueError):
        normalize("search", {"mode": "definition", "query": "def size("})


async def test_gateway_returns_current_symbols_after_edit(system):
    from coding_harness.contracts.types import PolicyContext, RunStatus, ToolCall, new_id

    runner = InMemoryRunner({"main.py": "def old(): pass"}, {})
    app, _, _, run = system([], runner=runner)
    app.store.transition(run.run_id, RunStatus.RUNNING)
    ctx = PolicyContext(run_id=run.run_id, revision=run.policy_revision)

    async def find(query):
        call = ToolCall(
            tool_call_id=new_id("call"),
            model_turn_id=new_id("turn"),
            tool_name="search",
            arguments={"mode": "definition", "query": query},
        )
        return (await app.loop.tools.execute(call, ctx)).data["matches"]

    assert (await find("old"))[0]["symbol"] == "main.old"
    runner.files["main.py"] = "def newer(): pass"
    assert await find("old") == []
    assert (await find("newer"))[0]["symbol"] == "main.newer"
