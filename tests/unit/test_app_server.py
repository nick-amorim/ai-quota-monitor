from __future__ import annotations

import json
import queue
import subprocess
import sys
from types import SimpleNamespace

import pytest

from ai_quota_monitor.models import Account
from ai_quota_monitor.services.app_server import (
    CodexAppServerClient,
    CodexAppServerError,
    active_process_count,
)


def make_account(tmp_path):
    return Account(
        name="Account A",
        slug="account-a",
        codex_home=str(tmp_path / "codex-home"),
        workspace_path=str(tmp_path / "workspace"),
    )


class FakeStdin:
    def __init__(self, responses, *, emit_notification: bool = False):
        self._responses = responses
        self._emit_notification = emit_notification
        self.messages = []

    def write(self, value):
        message = json.loads(value)
        self.messages.append(message)
        request_id = message.get("id")
        if request_id is None:
            return

        method = message["method"]
        if method == "initialize":
            result = {"serverInfo": {"name": "codex"}}
        elif method == "account/read":
            result = {"requiresOpenaiAuth": True, "account": None}
        elif method == "account/rateLimits/read":
            if self._emit_notification:
                self._responses.put(
                    {
                        "method": "account/rateLimits/updated",
                        "params": {
                            "rateLimits": {
                                "primary": {
                                    "usedPercent": 41,
                                    "windowDurationMins": 300,
                                }
                            }
                        },
                    }
                )
            result = {"rateLimits": {"primary": {"usedPercent": 25}}}
        else:
            result = {}
        self._responses.put({"id": request_id, "result": result})

    def flush(self):
        return None


class FakeStdout:
    def __init__(self, responses):
        self._responses = responses

    def __iter__(self):
        return self

    def __next__(self):
        item = self._responses.get(timeout=2)
        if item is None:
            raise StopIteration
        return json.dumps(item) + "\n"


class FakeProcess:
    def __init__(self, *, emit_notification: bool = False):
        self.responses = queue.Queue()
        self.stdin = FakeStdin(self.responses, emit_notification=emit_notification)
        self.stdout = FakeStdout(self.responses)
        self.stderr = None
        self.terminated = False

    def poll(self):
        return 0 if self.terminated else None

    def terminate(self):
        self.terminated = True
        self.responses.put(None)

    def wait(self, timeout=None):
        self.terminated = True
        return 0

    def kill(self):
        self.terminated = True
        self.responses.put(None)


def test_app_server_client_sends_initialize_and_account_requests(tmp_path):
    account = make_account(tmp_path)
    created = {}

    def fake_factory(args, **kwargs):
        process = FakeProcess()
        created["args"] = args
        created["kwargs"] = kwargs
        created["process"] = process
        return process

    with CodexAppServerClient(
        account,
        command=("codex",),
        process_factory=fake_factory,
    ) as client:
        account_result = client.read_account()
        limits_result = client.read_rate_limits()

    assert created["args"] == ["codex", "app-server", "--listen", "stdio://"]
    assert created["kwargs"]["env"]["CODEX_HOME"] == str(
        (tmp_path / "codex-home").resolve()
    )
    assert created["kwargs"]["env"]["CODEX_API_KEY"] == ""
    assert created["kwargs"]["cwd"] == str((tmp_path / "workspace").resolve())
    assert account_result["requiresOpenaiAuth"] is True
    assert limits_result["rateLimits"]["primary"]["usedPercent"] == 25

    messages = created["process"].stdin.messages
    assert messages[0]["method"] == "initialize"
    assert messages[1] == {"method": "initialized"}
    assert messages[2]["method"] == "account/read"
    assert messages[2]["params"] == {"refreshToken": False}
    assert messages[3]["method"] == "account/rateLimits/read"
    assert "params" not in messages[3]


def test_app_server_client_dispatches_notifications_between_responses(tmp_path):
    account = make_account(tmp_path)
    notifications = []

    def fake_factory(args, **kwargs):
        return FakeProcess(emit_notification=True)

    with CodexAppServerClient(
        account,
        command=("codex",),
        process_factory=fake_factory,
        notification_handler=notifications.append,
    ) as client:
        limits_result = client.read_rate_limits()

    assert limits_result["rateLimits"]["primary"]["usedPercent"] == 25
    assert len(notifications) == 1
    assert notifications[0].method == "account/rateLimits/updated"
    assert notifications[0].params["rateLimits"]["primary"]["usedPercent"] == 41


def test_initialize_timeout_reaps_real_subprocess(tmp_path):

    account = make_account(tmp_path)
    created = []

    def factory(*args, **kwargs):
        process = subprocess.Popen(*args, **kwargs)
        created.append(process)
        return process

    baseline = active_process_count()
    for _ in range(5):
        script = (
            "import sys,time; sys.stderr.write('x'*100000); "
            "sys.stderr.flush(); time.sleep(60)"
        )
        client = CodexAppServerClient(
            account, command=(sys.executable, "-c", script),
            process_factory=factory, timeout_seconds=0.15,
        )
        with pytest.raises(TimeoutError):
            with client:
                pass
        assert not client._reader.is_alive()
        assert not client._stderr_reader.is_alive()
        assert created[-1].poll() is not None
        assert all(
            stream.closed
            for stream in (created[-1].stdin, created[-1].stdout, created[-1].stderr)
        )
        assert active_process_count() == baseline


def test_initialize_error_reaps_real_subprocess(tmp_path):

    account = make_account(tmp_path)
    baseline = active_process_count()
    script = "import sys; sys.stdout.write('invalid json\\n'); sys.stdout.flush()"
    client = CodexAppServerClient(
        account, command=(sys.executable, "-c", script), timeout_seconds=2
    )
    with pytest.raises(CodexAppServerError):
        with client:
            pass
    assert active_process_count() == baseline


def test_large_stderr_does_not_block_successful_response(tmp_path):

    account = make_account(tmp_path)
    script = (
        "import sys,json,time; "
        "request=json.loads(sys.stdin.readline()); "
        "sys.stderr.buffer.write(b'\\xff' + b'x'*200000); sys.stderr.flush(); "
        "print(json.dumps({'id': request['id'], 'result': {}}), flush=True); "
        "time.sleep(60)"
    )
    baseline = active_process_count()
    with CodexAppServerClient(
        account, command=(sys.executable, "-c", script), timeout_seconds=3
    ):
        assert active_process_count() == baseline + 1
    assert active_process_count() == baseline


def test_close_kills_and_waits_after_terminate_timeout(tmp_path):

    class StubbornProcess(FakeProcess):
        def __init__(self):
            super().__init__()
            self.wait_calls = 0

        def terminate(self):
            pass

        def wait(self, timeout=None):
            self.wait_calls += 1
            if self.wait_calls == 1:
                raise subprocess.TimeoutExpired("codex", timeout)
            return super().wait(timeout)

    account = make_account(tmp_path)
    process = StubbornProcess()
    baseline = active_process_count()
    client = CodexAppServerClient(account, process_factory=lambda *a, **kw: process)
    client.start()
    client.close()
    assert process.terminated
    assert process.wait_calls == 2
    assert active_process_count() == baseline


def test_request_deadline_is_not_reset_by_unrelated_messages(tmp_path, monkeypatch):
    import ai_quota_monitor.services.app_server as app_server

    client = CodexAppServerClient(
        make_account(tmp_path), process_factory=lambda *a, **kw: FakeProcess(),
        timeout_seconds=0.05,
    )
    client.start()

    class UnrelatedMessages:
        def get(self, timeout):
            return {"id": "another-request", "result": {}}

        def put(self, item):
            pass

    client._messages = UnrelatedMessages()
    ticks = iter([0.0, 0.01, 0.03, 0.06])
    monkeypatch.setattr(
        app_server, "time", SimpleNamespace(monotonic=lambda: next(ticks))
    )
    try:
        with pytest.raises(TimeoutError):
            client.request("test")
    finally:
        monkeypatch.undo()
        client.close()
