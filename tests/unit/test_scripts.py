import json
import os
from types import SimpleNamespace

import pytest

from coding_harness.contracts.types import ModelRequest, StopReason, TextDelta, TurnCompleted
from coding_harness.models import scripts
from coding_harness.models.scripted import ScriptedModel
from coding_harness.models.scripts import ScriptDefinition, load_script

pytestmark = pytest.mark.unit


def test_script_loads_only_explicit_json_and_has_stable_normalized_digest(tmp_path):
    path = tmp_path / "script.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "turns": [
                    [
                        {"kind": "text_delta", "text": "done"},
                        {"kind": "turn_completed", "stop_reason": "end"},
                    ]
                ],
            }
        ),
        encoding="utf-8",
    )
    loaded = load_script(path)
    assert loaded.turns[0][-1].stop_reason == StopReason.END
    assert len(loaded.digest) == 64
    path.write_text(loaded.model_dump_json(), encoding="utf-8")
    assert load_script(path).digest == loaded.digest


@pytest.mark.parametrize(
    "payload",
    [
        {"schema_version": 2, "turns": [[]]},
        {"turns": [], "network": "host"},
        {"turns": [[{"kind": "host_shell", "argv": ["true"]}]]},
        {"turns": [[{"kind": "text_delta", "text": "done", "mount": "/"}]]},
    ],
)
def test_script_unknown_fields_cannot_change_control_configuration(tmp_path, payload):
    path = tmp_path / "script.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError):
        load_script(path)


def test_script_byte_and_event_limits_are_enforced(tmp_path):
    path = tmp_path / "oversize.json"
    path.write_bytes(b" " * (1024 * 1024 + 1))
    with pytest.raises(ValueError, match="size"):
        load_script(path)
    with pytest.raises(ValueError, match="event"):
        ScriptDefinition(turns=[[TextDelta(text="")] * 10001])


def test_windows_script_reader_rejects_linked_payload(tmp_path, monkeypatch):
    path = tmp_path / "script.json"
    path.write_text('{"turns":[[{"kind":"turn_completed","stop_reason":"end"}]]}')
    linked = tmp_path / "linked.json"
    os.link(path, linked)
    monkeypatch.setattr(scripts, "os", SimpleNamespace(name="nt"))
    with pytest.raises(ValueError, match="EVALUATION_ARTIFACT_TYPE_INVALID"):
        load_script(linked)
    assert path.read_bytes() == linked.read_bytes()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFO loader boundary")
def test_script_special_file_is_rejected_without_waiting_for_a_writer(tmp_path):
    path = tmp_path / "script.json"
    os.mkfifo(path)
    with pytest.raises(ValueError, match="regular"):
        load_script(path)


async def test_production_scripted_model_does_not_retain_duplicate_context_snapshots():
    model = ScriptedModel(
        [
            [TextDelta(text="one"), TurnCompleted(stop_reason=StopReason.END)],
            [TextDelta(text="two"), TurnCompleted(stop_reason=StopReason.END)],
        ],
        retain_requests=False,
    )
    request = ModelRequest(run_id="run", model_turn_id="turn", messages=[], tools=[])
    first = [event async for event in model.stream(request)]
    second = [event async for event in model.stream(request)]
    assert first[0].text == "one" and second[0].text == "two"
    assert not model.requests and model.index == 2
