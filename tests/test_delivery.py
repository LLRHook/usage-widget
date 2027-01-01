"""Simulate owner-thread delivery without accessing desktop, tray or plan services."""

import queue
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
pytest.importorskip("customtkinter")
import widget_native as ui


def test_delayed_delivery_does_not_overwrite_a_newer_result_or_a_closed_window():
    inbox = queue.Queue()
    values = iter([1, 2, 3])
    rendered = []
    coord = ui.RefreshCoordinator(lambda: {"value": next(values)}, rendered.append, inbox.put)
    assert coord.request_refresh()
    first = inbox.get(timeout=2)
    coord.request_refresh()
    second = inbox.get(timeout=2)
    second()
    first()
    assert rendered == [{"value": 2}]
    coord.request_refresh()
    last = inbox.get(timeout=2)
    coord.close()
    last()
    assert rendered == [{"value": 2}]
    assert not coord.busy


def test_publication_finishes_before_idle():
    started, resume = threading.Event(), threading.Event()
    workers = []

    def publish(fn):
        workers.append(threading.current_thread())
        started.set()
        resume.wait(3)

    coord = ui.RefreshCoordinator(lambda: {"ok": True}, Mock(), publish)
    coord.request_refresh()
    try:
        assert started.wait(2)
        assert coord.busy
    finally:
        resume.set()
        for worker in workers:
            worker.join(2)
    assert not coord.busy


def test_only_one_writable_collector_and_one_uncached_recovery(monkeypatch):
    primary, spare, release = threading.Event(), threading.Event(), threading.Event()

    def block(ready, value):
        ready.set()
        release.wait(3)
        return {"value": value}

    cached = SimpleNamespace(collect=Mock(side_effect=lambda: block(primary, 1)))
    fallback = SimpleNamespace(collect=Mock(side_effect=lambda: block(spare, 2)))
    create = Mock(return_value=fallback)
    monkeypatch.setattr(ui.widget, "UsageCollector", create)
    fetch = ui.DashboardQuery(cached)
    calls = []
    threads = []
    try:
        for gate in (primary, spare):
            worker = threading.Thread(target=lambda: calls.append(fetch()))
            worker.start()
            threads.append(worker)
            assert gate.wait(2)
        assert "_error" in fetch()
        cached.collect.assert_called_once()
        create.assert_called_once_with(cache_path=None)
    finally:
        release.set()
        for worker in threads:
            worker.join(2)
    assert sorted(row["value"] for row in calls) == [1, 2]
    assert fetch() == {"value": 1}


def test_delivery_retries_after_render_failure_then_stops_without_an_idle_timer():
    inbox = queue.SimpleQueue()
    dash = SimpleNamespace(_closing=False, _inbox=inbox, _drain_id="old",
                           _coordinator=SimpleNamespace(busy=False),
                           _drain=Mock(), after=Mock(return_value="new"))
    got = Mock()
    inbox.put(Mock(side_effect=ValueError("fake render")))
    inbox.put(got)
    with pytest.raises(ValueError, match="fake render"):
        ui.Dashboard._drain(dash)
    assert dash._drain_id == "new"
    ui.Dashboard._drain(dash)
    got.assert_called_once()
    dash.after.assert_called_once()
    assert dash._drain_id is None


def test_close_is_idempotent_and_prevents_late_refreshes():
    dash = SimpleNamespace(_closing=False, _initial_id="initial", _drain_id="drain",
                           _tick_id="tick", after_cancel=Mock(), destroy=Mock(), _coordinator=Mock())
    ui.Dashboard._on_close(dash)
    ui.Dashboard._on_close(dash)
    assert not ui.Dashboard._request_refresh(dash)
    ui.Dashboard._tick(dash)
    dash.destroy.assert_called_once()
    assert sorted(args[0][0] for args in dash.after_cancel.call_args_list) == ["drain", "initial", "tick"]
    dash._coordinator.request_refresh.assert_not_called()


@pytest.mark.parametrize("bad", [None, [], "error", {}])
def test_query_rejects_invalid_results(bad):
    assert "_error" in ui.query(SimpleNamespace(collect=lambda: bad))


@pytest.mark.parametrize("bad", [None, [], {"_error": "bad scan"}, {"windows": 1},
                                 {"codex": {"rate_limits": ["unexpected"]}}])
def test_tray_preserves_snapshot_without_a_second_probe(bad):
    if sys.platform != "win32":
        pytest.skip("Windows tray")
    import tray

    good = {"codex": {"rate_limits": {"primary": {"used_percent": 3}}}}
    source = SimpleNamespace(collect=Mock(side_effect=[good, bad]))
    probe = Mock(return_value={})
    stats = tray.Stats(collector=source, probe_fn=probe)
    assert stats.refresh()["codex_5h"]["left"] == 97
    fallback = stats.refresh()
    assert fallback["error"]
    assert fallback["codex_5h"]["left"] == 97
    assert fallback["codex_7d"]["left"] is None
    probe.assert_called_once()
