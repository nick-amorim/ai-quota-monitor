from types import SimpleNamespace

from ai_quota_monitor.services import app_server


def test_child_rss_sums_live_readable_processes(tmp_path, monkeypatch):
    (tmp_path / "self").mkdir()
    (tmp_path / "self" / "status").write_text("")
    (tmp_path / "12").mkdir()
    (tmp_path / "12" / "status").write_text("Name: codex\nVmRSS: 42 kB\n")
    processes = [SimpleNamespace(pid=12, poll=lambda: None),
                 SimpleNamespace(pid=13, poll=lambda: None),
                 SimpleNamespace(pid=14, poll=lambda: 0)]
    monkeypatch.setattr(app_server, "_active_processes", processes)
    assert app_server.active_process_rss_bytes(tmp_path) == 42 * 1024


def test_child_rss_unavailable_without_procfs(tmp_path):
    assert app_server.active_process_rss_bytes(tmp_path) is None
