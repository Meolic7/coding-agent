import hashlib
import json

import pytest

from coding_harness.state.artifacts import LocalArtifacts

pytestmark = pytest.mark.unit
RUN = "run_" + "a" * 32


def test_artifact_metadata_binds_bytes_to_run_and_survives_reopening(tmp_path):
    store = LocalArtifacts(tmp_path, RUN, max_bytes=2048)
    reference = store.save("stdout", b"captured bytes")
    raw = (store.root / reference).read_bytes()
    metadata = json.loads((store.root / f"{reference}.json").read_text(encoding="utf-8"))
    assert metadata["run_id"] == RUN and metadata["size"] == len(raw)
    assert metadata["content_hash"] == hashlib.sha256(raw).hexdigest()
    reopened = LocalArtifacts(tmp_path, RUN, max_bytes=2048)
    assert reopened.used == store.used
    with pytest.raises(ValueError, match="budget"):
        reopened.save("stderr", b"x" * 1500)


@pytest.mark.parametrize("kind", ["../host", "x" * 1000, "bad\nkind"])
def test_artifact_metadata_cannot_bypass_quota_or_select_paths(tmp_path, kind):
    store = LocalArtifacts(tmp_path, RUN)
    with pytest.raises(ValueError):
        store.save(kind, b"bytes")
    assert list(store.root.iterdir()) == []
