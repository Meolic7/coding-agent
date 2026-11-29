import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from coding_harness.runtime import desktop_titles
from coding_harness.runtime.desktop_titles import DesktopTitles

pytestmark = pytest.mark.unit


def test_empty_cache_does_not_create_state_on_read_or_discard(tmp_path):
    state = tmp_path / "missing"
    titles = DesktopTitles(state)
    assert titles.all() == {} and titles.get("absent") is None
    titles.discard("absent")
    assert not titles.finish("absent", "stale", "已删除")
    assert not state.exists()

    state.mkdir()
    # Opening an older desktop's state does not create or modify the execution ledger.
    (state / "state.sqlite3").write_bytes(b"existing ledger")
    assert titles.all() == {} and not titles.path.exists()
    with sqlite3.connect(titles.path):
        pass
    assert titles.all() == {} and titles.get("absent") is None
    titles.discard("absent")
    assert not titles.finish("absent", "stale", "已删除")
    assert (state / "state.sqlite3").read_bytes() == b"existing ledger"


def test_two_windows_share_one_provider_lease_and_persist_a_single_line(tmp_path):
    ready = Barrier(2)

    def race():
        ready.wait(timeout=5)
        return DesktopTitles(tmp_path).claim("a")

    with ThreadPoolExecutor(max_workers=2) as pool:
        windows = [pool.submit(race) for _ in range(2)]
        winners = [token for window in windows if (token := window.result(timeout=8))]
    assert len(winners) == 1
    titles = DesktopTitles(tmp_path)
    assert titles.all() == {} and titles.get("a") is None
    assert not titles.finish("a", "another-owner", "错误的标题")
    assert titles.finish("a", winners[0], "  退款测试\n验收结果 ")
    reopened = DesktopTitles(tmp_path)
    assert reopened.get("a") == "退款测试 验收结果"
    assert reopened.all() == {"a": "退款测试 验收结果"}
    assert reopened.claim("a") is None
    assert not reopened.finish("a", winners[0], None)
    reopened.discard("a")
    assert reopened.all() == {}


def test_expired_and_failed_leases_allow_retry_but_reject_late_results(tmp_path, monkeypatch):
    titles = DesktopTitles(tmp_path)
    now = 1000.0
    monkeypatch.setattr(desktop_titles.time, "time", lambda: now)
    first = titles.claim("chat")
    assert first
    now += desktop_titles._LEASE_SECONDS
    assert not titles.finish("chat", first, "迟到的标题")
    retry = titles.claim("chat")
    assert retry and retry != first
    assert not titles.finish("chat", first, "覆盖另一个窗口")
    assert titles.finish("chat", retry, None)
    assert titles.get("chat") is None and titles.claim("chat") is None
    now += desktop_titles._RETRY_SECONDS
    third = titles.claim("chat")
    assert third
    titles.discard("chat")
    assert not titles.finish("chat", third, "不能恢复已删除的标题")
    assert titles.get("chat") is None
