from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from fastapi.templating import Jinja2Templates

from ai_quota_monitor.config import Settings
from ai_quota_monitor.database import create_database_engine, create_session_factory
from ai_quota_monitor.main import create_app
from ai_quota_monitor.models import Account, AppSetting, EventLog
from ai_quota_monitor.services.recovery import RecoveryReset
from ai_quota_monitor.routes.dashboard import register_routes
from ai_quota_monitor.services.accounts import list_accounts
from ai_quota_monitor.services.anchors import AnchorTurnResult
from ai_quota_monitor.services.codex_auth import CodexAccountInfo
from ai_quota_monitor.services.events import record_event
from ai_quota_monitor.services.system import SystemInfo, UpdateResult, UpdateStep


def make_settings(tmp_path):
    return Settings(
        database_url=f"sqlite:///{tmp_path / 'ai-quota-monitor.sqlite3'}",
        data_dir=tmp_path,
        enable_app_server_notifications=False,
    )


class FakeAuthBackend:
    def start_device_login(self, account):
        raise AssertionError("device login not expected")

    def read_account(self, account):
        return CodexAccountInfo(
            external_id="user@example.test",
            display="user@example.test",
            plan_type="plus",
            is_authenticated=True,
        )

    def logout(self, account):
        return None

    def close_login_attempt(self, attempt):
        return None


class FailingAuthBackend(FakeAuthBackend):
    def read_account(self, account):
        raise RuntimeError("codex unavailable")


class FakeAnchorBackend:
    def run_anchor(self, account, prompt):
        return AnchorTurnResult(
            status="completed",
            thread_id="thread-1",
            turn_id="turn-1",
            final_response="OK",
            token_usage={"input_tokens": 3, "output_tokens": 1},
            duration_ms=25,
        )


class FakeTelemetryBackend:
    def read_account(self, account):
        return {"requiresOpenaiAuth": False}

    def read_rate_limits(self, account):
        return {
            "rateLimits": {
                "primary": {
                    "usedPercent": 72,
                    "resetsAt": 1798797600,
                    "windowDurationMins": 300,
                },
                "secondary": {
                    "usedPercent": 43,
                    "resetsAt": 1799110800,
                    "windowDurationMins": 10080,
                },
            }
        }


class FailingTelemetryBackend:
    def read_account(self, account):
        return {"requiresOpenaiAuth": False}

    def read_rate_limits(self, account):
        raise FileNotFoundError("No such file or directory: 'codex'")


class FakeSystemService:
    def __init__(self, settings):
        self.settings = settings

    def info(self):
        return SystemInfo(
            app_name="ai-quota-monitor",
            deployment_mode=(
                self.settings.deployment_mode
                if self.settings.deployment_mode != "auto"
                else "native"
            ),
            update_supported=True,
            update_message="CLI updates are available.",
            web_updates_enabled=self.settings.enable_web_updates,
            current_branch="main",
            current_commit="abc123",
            upstream_commit="def456",
            dirty=False,
            install_dir=str(self.settings.install_dir),
            data_dir=str(self.settings.data_dir),
            database_path=str(self.settings.data_dir / "ai-quota-monitor.sqlite3"),
            backup_dir=str(self.settings.data_dir / "backups"),
        )

    def update(self, *, dry_run=True, restart=False):
        return UpdateResult(
            deployment_mode="native",
            supported=True,
            dry_run=dry_run,
            changed=not dry_run,
            message="Update plan is ready." if dry_run else "Update completed.",
            steps=[
                UpdateStep(
                    name="backup",
                    status="planned" if dry_run else "completed",
                    detail="Copy database before migrations.",
                ),
                UpdateStep(
                    name="migrate",
                    status="planned" if dry_run else "completed",
                    detail="Run Alembic migrations.",
                    command=["python", "-m", "alembic", "upgrade", "head"],
                ),
            ],
        )

    def check_update(self):
        return UpdateResult(
            deployment_mode="native",
            supported=True,
            dry_run=True,
            changed=False,
            message="Update available.",
            update_available=True,
            can_update=True,
            current_branch="main",
            current_commit="abc123",
            upstream_commit="def456",
            steps=[
                UpdateStep(
                    name="fetch",
                    status="completed",
                    detail="Fetched origin/main.",
                    command=["git", "fetch", "--quiet", "origin", "main"],
                ),
                UpdateStep(
                    name="compare",
                    status="completed",
                    detail="Current abc123; latest def456.",
                ),
            ],
        )


def make_app(tmp_path):
    return create_app(
        make_settings(tmp_path),
        auth_backend_factory=FakeAuthBackend,
        anchor_backend_factory=FakeAnchorBackend,
        telemetry_backend_factory=FakeTelemetryBackend,
        system_service_factory=FakeSystemService,
    )


def mark_account_connected(settings, account_id: int = 1) -> None:
    engine = create_database_engine(settings)
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        account = session.get(Account, account_id)
        assert account is not None
        account.auth_status = "connected"
        session.commit()
    engine.dispose()


def test_health_reports_database_ok(tmp_path):
    app = make_app(tmp_path)

    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "app": "ai-quota-monitor",
        "version": "0.1.0",
        "database": "ok",
    }


def test_dashboard_shell_renders(tmp_path):
    app = make_app(tmp_path)

    with TestClient(app) as client:
        response = client.get("/")

    assert response.status_code == 200
    assert '<html lang="en" class="dark">' in response.text
    assert "ai-quota-monitor" in response.text
    assert "/static/app.css?v=" in response.text
    assert "/static/app.js?v=" in response.text
    assert "Quota window" in response.text
    assert "Account not logged in" in response.text
    assert "Account A" not in response.text
    assert "Account B" not in response.text
    assert "Login" in response.text
    assert "Refresh auth" in response.text
    assert "Anchor" in response.text
    assert "Global settings" in response.text
    assert "Refresh behavior" in response.text
    assert "Dashboard refresh seconds" in response.text
    assert "Usage polling minutes" in response.text
    assert "Add account" in response.text
    assert "Scheduled anchors" in response.text
    assert "Timeline" in response.text
    assert "Next wake" in response.text
    assert "Mon-Fri 05:00, 10:00, 15:00, 20:00" in response.text
    assert "Deployment and updates" in response.text
    assert "Check update" in response.text
    assert "Install update" in response.text
    assert "data-system-update-check" in response.text
    assert "data-system-update-run" in response.text
    assert "data-system-update-result" in response.text
    install_button_start = response.text.index("data-system-update-run")
    install_button_end = response.text.index("</button>", install_button_start)
    assert "disabled" not in response.text[install_button_start:install_button_end]
    assert 'data-theme-toggle' in response.text
    assert 'data-drawer-open="global-settings-drawer"' in response.text
    assert 'id="global-settings-drawer"' in response.text
    assert 'data-drawer-open="account-settings-drawer-1"' in response.text
    assert 'id="account-settings-drawer-1"' in response.text
    assert "/accounts/1/archive" in response.text
    assert "Archive account" in response.text
    assert 'hx-get="/partials/accounts"' in response.text
    assert 'hx-trigger="every 10s"' in response.text
    assert 'href="/monitor"' in response.text
    assert 'href="/history"' in response.text
    assert 'hx-get="/partials/scheduler"' in response.text
    assert 'hx-get="/partials/events/recent"' in response.text
    assert "No anchor runs yet." in response.text


def test_database_file_is_created(tmp_path):
    database_path = tmp_path / "ai-quota-monitor.sqlite3"
    app = create_app(
        Settings(
            database_url=f"sqlite:///{database_path}",
            data_dir=tmp_path,
        ),
        auth_backend_factory=FakeAuthBackend,
    )

    with TestClient(app):
        pass

    assert database_path.exists()
    assert (tmp_path / "logs" / "ai-quota-monitor.log").exists()


def test_app_factory_does_not_reuse_dashboard_routes(tmp_path):
    templates = Jinja2Templates(directory="src/ai_quota_monitor/templates")
    first_router = register_routes(templates)
    second_router = register_routes(templates)

    assert first_router is not second_router
    assert sum(route.path == "/" for route in first_router.routes) == 1
    assert sum(route.path == "/" for route in second_router.routes) == 1


def test_schedule_update_persists_after_restart(tmp_path):
    database_path = tmp_path / "ai-quota-monitor.sqlite3"
    settings = Settings(
        database_url=f"sqlite:///{database_path}",
        data_dir=tmp_path,
    )

    app = create_app(
        settings,
        auth_backend_factory=FakeAuthBackend,
        anchor_backend_factory=FakeAnchorBackend,
        telemetry_backend_factory=FakeTelemetryBackend,
    )
    with TestClient(app) as client:
        response = client.post(
            "/accounts/1/schedule",
            data={
                "enabled": "on",
                "daily_anchor_enabled": "on",
                "daily_anchor_time": "06:00",
                "timezone": "America/Fortaleza",
                "monday_enabled": "on",
                "friday_enabled": "on",
                "skip_if_window_active": "on",
            },
            follow_redirects=False,
        )

    assert response.status_code == 303

    restarted_app = create_app(settings, auth_backend_factory=FakeAuthBackend)
    with TestClient(restarted_app) as client:
        response = client.get("/")

    assert response.status_code == 200
    assert 'value="06:00"' in response.text
    assert 'value="America/Fortaleza"' in response.text
    assert "weekly_target_day" not in response.text
    assert "Scheduled anchors" in response.text


def test_add_account_route_creates_dynamic_account(tmp_path):
    app = make_app(tmp_path)

    with TestClient(app) as client:
        response = client.post(
            "/accounts",
            data={
                "name": "Work",
                "enabled": "on",
                "daily_anchor_enabled": "on",
                "daily_anchor_time": "13:00",
                "timezone": "America/Fortaleza",
                "monday_enabled": "on",
                "wednesday_enabled": "on",
                "skip_if_window_active": "on",
            },
            follow_redirects=False,
        )
        monitor = client.get("/monitor")

    assert response.status_code == 303
    assert monitor.status_code == 200
    assert "/monitor/account-3" in monitor.text
    engine = create_database_engine(app.state.settings)
    try:
        session_factory = create_session_factory(engine)
        with session_factory() as session:
            accounts = list_accounts(session)
            account = accounts[-1]
            assert [account.slug for account in accounts] == [
                "account-a",
                "account-b",
                "account-3",
            ]
            assert account.name == "Work"
            assert account.schedule.daily_anchor_time.strftime("%H:%M") == "13:00"
            assert account.schedule.anchor_paused is False
    finally:
        engine.dispose()
    assert (tmp_path / "account-3" / "codex-home").is_dir()
    assert (tmp_path / "account-3" / "workspace").is_dir()


def test_pause_and_resume_account_anchors_reloads_only_that_schedule(tmp_path):
    app = make_app(tmp_path)

    with TestClient(app) as client:
        before_pause = app.state.quota_scheduler.next_runs()
        paused = client.post("/accounts/1/anchors/pause", follow_redirects=False)
        dashboard = client.get("/")
        paused_jobs = app.state.quota_scheduler.next_runs()
        resumed = client.post("/accounts/1/anchors/resume", follow_redirects=False)
        resumed_jobs = app.state.quota_scheduler.next_runs()

    assert paused.status_code == 303
    assert resumed.status_code == 303
    assert any(job.account_id == 1 for job in before_pause)
    assert not any(job.account_id == 1 for job in paused_jobs)
    assert any(job.account_id == 2 for job in paused_jobs)
    assert any(job.account_id == 1 for job in resumed_jobs)
    assert "Anchors paused" in dashboard.text
    assert "/accounts/1/anchors/resume" in dashboard.text
    assert "Weekly day" not in dashboard.text
    assert "Weekly time" not in dashboard.text

    with app.state.session_factory() as session:
        account = session.get(Account, 1)
        assert account is not None
        assert account.schedule is not None
        assert account.schedule.anchor_paused is False
        pause_events = [
            event.message
            for event in session.query(EventLog)
            .filter(EventLog.account_id == 1)
            .filter(EventLog.category == "account.anchor_pause")
            .all()
        ]

    assert pause_events == ["Scheduled anchors paused", "Scheduled anchors resumed"]


def test_archive_account_route_hides_account_without_deleting_row(tmp_path):
    app = make_app(tmp_path)

    with TestClient(app) as client:
        response = client.post("/accounts/1/archive", follow_redirects=False)
        dashboard = client.get("/")

    assert response.status_code == 303
    assert 'id="account-settings-drawer-1"' not in dashboard.text
    engine = create_database_engine(app.state.settings)
    try:
        session_factory = create_session_factory(engine)
        with session_factory() as session:
            visible = list_accounts(session)
            all_accounts = list_accounts(session, include_archived=True)
    finally:
        engine.dispose()

    assert [account.slug for account in visible] == ["account-b"]
    assert [account.slug for account in all_accounts] == ["account-a", "account-b"]
    assert all_accounts[0].archived_at is not None


def test_auth_status_route_updates_account_metadata(tmp_path):
    app = make_app(tmp_path)

    with TestClient(app) as client:
        response = client.post(
            "/accounts/1/auth/status",
            follow_redirects=False,
        )
        dashboard = client.get("/")

    assert response.status_code == 303
    assert "user@example.test" in dashboard.text
    assert 'title="user@example.test"' in dashboard.text
    assert "plus" in dashboard.text


def test_auth_status_route_records_failure_without_error_page(tmp_path):
    app = create_app(make_settings(tmp_path), auth_backend_factory=FailingAuthBackend)

    with TestClient(app) as client:
        response = client.post(
            "/accounts/1/auth/status",
            follow_redirects=False,
        )
        dashboard = client.get("/")

    assert response.status_code == 303
    assert "Auth Failed" in dashboard.text


def test_anchor_prompt_update_persists(tmp_path):
    app = make_app(tmp_path)

    with TestClient(app) as client:
        response = client.post(
            "/settings/anchor",
            data={"anchor_prompt": "Reply with PONG only."},
            follow_redirects=False,
        )
        dashboard = client.get("/")

    assert response.status_code == 303
    assert "Reply with PONG only." in dashboard.text


def test_global_settings_update_controls_refresh_intervals(tmp_path):
    app = make_app(tmp_path)

    with TestClient(app) as client:
        response = client.post(
            "/settings/global",
            data={
                "anchor_prompt": "Reply with STILL HERE.",
                "dashboard_refresh_interval_seconds": "45",
                "usage_poll_interval_minutes": "17",
            },
            follow_redirects=False,
        )
        dashboard = client.get("/")

        with app.state.session_factory() as session:
            dashboard_refresh = session.get(
                AppSetting,
                "dashboard_refresh_interval_seconds",
            )
            usage_poll = session.get(AppSetting, "usage_poll_interval_minutes")

        usage_job = app.state.quota_scheduler._scheduler.get_job("telemetry:refresh-all")

    assert response.status_code == 303
    assert 'hx-trigger="every 45s"' in dashboard.text
    assert 'value="45"' in dashboard.text
    assert 'value="17"' in dashboard.text
    assert "Reply with STILL HERE." in dashboard.text
    assert dashboard_refresh is not None
    assert dashboard_refresh.value == "45"
    assert usage_poll is not None
    assert usage_poll.value == "17"
    assert usage_job is not None
    assert usage_job.trigger.interval.total_seconds() == 1020


def test_connected_account_shows_logout_instead_of_login(tmp_path):
    settings = make_settings(tmp_path)
    app = create_app(
        settings,
        auth_backend_factory=FakeAuthBackend,
        anchor_backend_factory=FakeAnchorBackend,
        telemetry_backend_factory=FakeTelemetryBackend,
        system_service_factory=FakeSystemService,
    )

    with TestClient(app) as client:
        mark_account_connected(settings, account_id=1)
        mark_account_connected(settings, account_id=2)
        response = client.get("/")

    assert response.status_code == 200
    assert "Login" not in response.text
    assert "Logout" in response.text


def test_manual_anchor_route_records_history(tmp_path):
    settings = make_settings(tmp_path)
    app = create_app(
        settings,
        auth_backend_factory=FakeAuthBackend,
        anchor_backend_factory=FakeAnchorBackend,
        telemetry_backend_factory=FakeTelemetryBackend,
    )

    with TestClient(app) as client:
        mark_account_connected(settings)
        response = client.post(
            "/accounts/1/anchors/run",
            follow_redirects=False,
        )
        dashboard = client.get("/")

    assert response.status_code == 303
    assert "Recent anchor runs" in dashboard.text
    assert "Completed" in dashboard.text
    assert "OK" in dashboard.text
    assert "28.0%" in dashboard.text


def test_usage_refresh_route_records_quota_snapshot(tmp_path):
    app = make_app(tmp_path)

    with TestClient(app) as client:
        response = client.post(
            "/accounts/1/usage/refresh",
            follow_redirects=False,
        )
        dashboard = client.get("/")

    assert response.status_code == 303
    assert "Quota telemetry" in dashboard.text
    assert "Reset" in dashboard.text
    assert "Anchor" in dashboard.text
    assert "Configured:" not in dashboard.text
    assert "28.0%" in dashboard.text
    assert "57.0%" in dashboard.text


def test_usage_refresh_route_surfaces_refresh_failure(tmp_path):
    app = create_app(
        make_settings(tmp_path),
        auth_backend_factory=FakeAuthBackend,
        anchor_backend_factory=FakeAnchorBackend,
        telemetry_backend_factory=FailingTelemetryBackend,
        system_service_factory=FakeSystemService,
    )

    with TestClient(app) as client:
        response = client.post(
            "/accounts/1/usage/refresh",
            follow_redirects=False,
        )
        dashboard = client.get("/")

    assert response.status_code == 303
    assert "Telemetry error" in dashboard.text
    assert "Cannot read Codex usage" in dashboard.text
    assert "Codex CLI is not available" in dashboard.text


def test_history_route_filters_events(tmp_path):
    app = make_app(tmp_path)

    with TestClient(app) as client:
        with app.state.session_factory() as session:
            record_event(
                session,
                level="info",
                category="scheduler.reload",
                message="Scheduler reloaded",
                account_id=1,
            )
            record_event(
                session,
                level="warning",
                category="live-updates",
                message="Listener start failed",
                account_id=2,
                payload={"error": "codex app-server exited"},
            )

        response = client.get("/history?account_id=2&level=warning")

    assert response.status_code == 200
    assert "Event history" in response.text
    assert "Listener start failed" in response.text
    assert "codex app-server exited" in response.text
    assert "Scheduler reloaded" not in response.text
    assert "All levels" in response.text


def test_partial_routes_render_refreshable_sections(tmp_path):
    app = make_app(tmp_path)

    with TestClient(app) as client:
        client.post("/accounts/1/usage/refresh", follow_redirects=False)
        usage = client.get("/partials/accounts/1/usage")
        accounts = client.get("/partials/accounts")
        scheduler = client.get("/partials/scheduler")
        events = client.get("/partials/events/recent")

    assert usage.status_code == 200
    assert "Quota telemetry" in usage.text
    assert "28.0%" in usage.text
    assert accounts.status_code == 200
    assert 'id="account-grid"' in accounts.text
    assert "Last anchor" in accounts.text
    assert scheduler.status_code == 200
    assert "Scheduled anchors" in scheduler.text
    assert events.status_code == 200
    assert "Recent activity" in events.text


def test_monitor_route_renders_compact_quota_view(tmp_path):
    app = make_app(tmp_path)

    with TestClient(app) as client:
        client.post("/accounts/1/usage/refresh", follow_redirects=False)
        response = client.get("/monitor")

    assert response.status_code == 200
    assert '<html lang="en" class="dark">' in response.text
    assert "Quota monitor" in response.text
    assert 'class="monitor-body"' in response.text
    assert 'hx-get="/partials/monitor"' in response.text
    assert "monitor-state-dot" in response.text
    assert ">5h<" in response.text
    assert ">7d<" in response.text
    assert "timeline-panel" not in response.text
    assert "Account not logged in" in response.text
    assert "Account A" not in response.text
    assert "5-hour" in response.text
    assert "57.0%" in response.text


def test_account_monitor_and_partial_filter_to_slug(tmp_path):
    app = make_app(tmp_path)

    with TestClient(app) as client:
        response = client.get("/monitor/account-a")
        partial = client.get("/partials/monitor/account-a")
        missing = client.get("/monitor/not-real")

    assert response.status_code == 200
    assert partial.status_code == 200
    assert missing.status_code == 404
    assert "Account not logged in" in response.text
    assert "Account A" not in response.text
    assert "Account B" not in response.text
    assert "Account not logged in" in partial.text
    assert "Account A" not in partial.text
    assert "Account B" not in partial.text


def test_system_api_reports_update_status(tmp_path):
    app = make_app(tmp_path)

    with TestClient(app) as client:
        response = client.get("/api/system/info")

    assert response.status_code == 200
    assert response.json()["app_name"] == "ai-quota-monitor"
    assert response.json()["deployment_mode"] == "native"
    assert response.json()["backup_dir"].endswith("backups")


def test_system_update_api_checks_updates_and_blocks_real_web_update(tmp_path):
    app = make_app(tmp_path)

    with TestClient(app) as client:
        check = client.post("/api/system/update/check")
        dry_run = client.post("/api/system/update", data={"dry_run": "true"})
        real_update = client.post("/api/system/update", data={"dry_run": "false"})

    assert check.status_code == 200
    assert check.json()["update_available"] is True
    assert check.json()["can_update"] is True
    assert dry_run.status_code == 200
    assert dry_run.json()["dry_run"] is True
    assert dry_run.json()["steps"][0]["name"] == "backup"
    assert real_update.status_code == 403


def test_pending_recovery_appears_in_dashboard_scheduler_and_monitor(tmp_path):
    app = make_app(tmp_path)

    with TestClient(app) as client:
        with app.state.session_factory() as session:
            account = session.get(Account, 1)
            assert account is not None and account.schedule is not None
            account.auth_status = "connected"
            account.schedule.timezone = "America/Recife"
            for weekday in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"):
                setattr(account.schedule, f"{weekday}_enabled", True)
            session.commit()
        app.state.quota_scheduler._schedule_recovery(
            1,
            RecoveryReset(datetime.now(UTC) + timedelta(hours=2), "test", {}),
            "test",
            None,
        )
        dashboard = client.get("/")
        scheduler = client.get("/partials/scheduler")
        monitor = client.get("/partials/monitor")
        accounts = client.get("/partials/accounts")

    assert dashboard.status_code == 200
    assert scheduler.status_code == 200
    assert monitor.status_code == 200
    assert accounts.status_code == 200
    assert "Daily recovery" in dashboard.text
    assert "Daily recovery" in scheduler.text
    assert 'id="account-grid"' in accounts.text
    assert "Daily_Recovery" not in dashboard.text


def test_runtime_api_reports_aggregate_diagnostics(tmp_path):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        response = client.get("/api/system/runtime")
    assert response.status_code == 200
    data = response.json()
    assert data["active_app_server_processes"] >= 0
    assert data["active_listeners"] >= 0
    assert isinstance(data["telemetry"], dict)
    assert data["rss_bytes"] is None or data["rss_bytes"] > 0
    assert data["app_server_rss_bytes"] is None or data["app_server_rss_bytes"] >= 0
    assert set(data) == {"active_app_server_processes", "active_listeners", "telemetry", "rss_bytes", "app_server_rss_bytes"}
