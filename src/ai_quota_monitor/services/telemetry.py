from __future__ import annotations

import json
import logging
import threading
import time
from concurrent.futures import Future
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload, sessionmaker

from ai_quota_monitor.models import Account, EventLog, UsageRaw, UsageSnapshot
from ai_quota_monitor.services.accounts import list_accounts
from ai_quota_monitor.services.app_server import CodexAppServerClient
from ai_quota_monitor.services.events import record_event
from ai_quota_monitor.services.reset_times import expected_reset_times

PARSER_VERSION = "rate-limits-v1"
FIVE_HOUR_WINDOW_MINUTES = 300
WEEKLY_WINDOW_MINUTES = 10080
TELEMETRY_REFRESH_FAILED_CATEGORY = "telemetry.refresh.failed"

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RateLimitWindow:
    used_percent: float
    reset_at: datetime | None
    window_minutes: int | None


@dataclass(frozen=True)
class NormalizedUsage:
    five_hour: RateLimitWindow | None
    weekly: RateLimitWindow | None
    parser_status: str
    parser_message: str | None


@dataclass(frozen=True)
class TelemetryRefreshResult:
    account_id: int
    status: str
    snapshot: UsageSnapshot | None = None
    error: str | None = None


class TelemetryBackend(Protocol):
    def read_account(self, account: Account) -> dict[str, Any]:
        ...

    def read_rate_limits(self, account: Account) -> dict[str, Any]:
        ...


class CodexAppServerTelemetryBackend:
    def read_account(self, account: Account) -> dict[str, Any]:
        with CodexAppServerClient(account) as client:
            return client.read_account()

    def read_rate_limits(self, account: Account) -> dict[str, Any]:
        with CodexAppServerClient(account) as client:
            return client.read_rate_limits()


class TelemetryService:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        backend_factory: Callable[[], TelemetryBackend],
    ) -> None:
        self._session_factory = session_factory
        self._backend_factory = backend_factory
        self._lock = threading.Lock()
        self._inflight: dict[int, Future[TelemetryRefreshResult]] = {}
        self._cooldowns: dict[int, tuple[int, float]] = {}
        self._stats = {"timeouts": 0, "failed_refreshes": 0, "backoff_skips": 0}

    def runtime_stats(self) -> dict[str, int]:
        with self._lock:
            return self._stats.copy()

    def refresh_account_usage(self, account_id: int, *, force: bool = True) -> TelemetryRefreshResult:
        with self._lock:
            future = self._inflight.get(account_id)
            if future is None:
                cooldown = self._cooldowns.get(account_id)
                if not force and cooldown and time.monotonic() < cooldown[1]:
                    self._stats["backoff_skips"] += 1
                    return TelemetryRefreshResult(account_id, "skipped", error="Refresh temporarily delayed")
                future = Future()
                self._inflight[account_id] = future
                owner = True
            else:
                owner = False
        if not owner:
            return future.result()
        try:
            result = self._refresh_account_usage(account_id)
            future.set_result(result)
            return result
        except BaseException as exc:
            future.set_exception(exc)
            raise
        finally:
            with self._lock:
                self._inflight.pop(account_id, None)

    def _refresh_account_usage(self, account_id: int) -> TelemetryRefreshResult:

        with self._session_factory() as session:
            account = session.scalar(
                select(Account).where(
                    Account.id == account_id,
                    Account.archived_at.is_(None),
                )
            )
            if account is None:
                raise KeyError(account_id)

        captured_at = datetime.now(UTC)
        try:
            payload = self._backend_factory().read_rate_limits(account)
        except Exception as exc:
            with self._lock:
                self._stats["failed_refreshes"] += 1
                if isinstance(exc, TimeoutError):
                    self._stats["timeouts"] += 1
                if not isinstance(exc, FileNotFoundError):
                    failures = self._cooldowns.get(account_id, (0, 0.0))[0] + 1
                    self._cooldowns[account_id] = (failures, time.monotonic() + min(1800, 60 * 2 ** min(failures - 1, 5)))
            error = _friendly_refresh_error(exc)
            logger.warning(
                "Usage refresh failed for account %s: %s",
                account_id,
                error,
                exc_info=True,
            )
            self._record_refresh_failure(account_id, error)
            return TelemetryRefreshResult(account_id=account_id, status="failed", error=error)

        result = self.record_rate_limit_update(
            account_id,
            payload,
            captured_at=captured_at,
            source="codex-app-server",
        )
        with self._lock:
            self._cooldowns.pop(account_id, None)
        return result

    def record_rate_limit_update(
        self,
        account_id: int,
        payload: dict[str, Any],
        *,
        captured_at: datetime | None = None,
        source: str = "codex-app-server-notification",
    ) -> TelemetryRefreshResult:
        captured_at = captured_at or datetime.now(UTC)
        with self._session_factory() as session:
            account = session.scalar(
                select(Account)
                .options(selectinload(Account.schedule))
                .where(
                    Account.id == account_id,
                    Account.archived_at.is_(None),
                )
            )
            if account is None:
                raise KeyError(account_id)

            raw = UsageRaw(
                account_id=account_id,
                captured_at=captured_at,
                payload_json=json.dumps(payload, sort_keys=True),
                parser_version=PARSER_VERSION,
            )
            session.add(raw)
            session.flush()

            normalized = normalize_rate_limits(payload)
            previous = latest_usage_snapshot(session, account_id)
            expected = expected_reset_times(account, captured_at)
            snapshot = _snapshot_from_normalized(
                account_id=account_id,
                captured_at=captured_at,
                raw_usage_id=raw.id,
                normalized=normalized,
                previous=previous,
                expected=expected,
                source=source,
            )
            session.add(snapshot)
            session.commit()
            session.refresh(snapshot)
            return TelemetryRefreshResult(
                account_id=account_id,
                status=snapshot.parser_status,
                snapshot=snapshot,
            )

    def refresh_all_accounts(self) -> list[TelemetryRefreshResult]:
        with self._session_factory() as session:
            account_ids = [account.id for account in list_accounts(session)]

        return self._refresh_account_ids(account_ids, force=True)

    def refresh_connected_accounts(self) -> list[TelemetryRefreshResult]:
        with self._session_factory() as session:
            account_ids = [
                account.id
                for account in list_accounts(session)
                if account.enabled and account.auth_status == "connected"
            ]

        return self._refresh_account_ids(account_ids, force=False)

    def _refresh_account_ids(self, account_ids: list[int], *, force: bool) -> list[TelemetryRefreshResult]:
        results = []
        for account_id in account_ids:
            try:
                results.append(self.refresh_account_usage(account_id, force=force))
            except KeyError:
                results.append(
                    TelemetryRefreshResult(
                        account_id=account_id,
                        status="failed",
                        error="Account disappeared during refresh",
                    )
                )
        return results

    def latest_snapshots_by_account(self) -> dict[int, UsageSnapshot]:
        with self._session_factory() as session:
            account_ids = [account.id for account in list_accounts(session)]
            return {
                account_id: snapshot
                for account_id in account_ids
                if (snapshot := latest_usage_snapshot(session, account_id)) is not None
            }

    def latest_refresh_errors_by_account(self) -> dict[int, str]:
        with self._session_factory() as session:
            account_ids = [account.id for account in list_accounts(session)]
            return {
                account_id: error
                for account_id in account_ids
                if (error := _latest_refresh_error(session, account_id)) is not None
            }

    def _record_refresh_failure(self, account_id: int, error: str) -> None:
        with self._session_factory() as session:
            record_event(
                session,
                level="warning",
                category=TELEMETRY_REFRESH_FAILED_CATEGORY,
                message="Usage refresh failed",
                account_id=account_id,
                payload={"error": error},
            )


def latest_usage_snapshot(session: Session, account_id: int) -> UsageSnapshot | None:
    return session.scalar(
        select(UsageSnapshot)
        .options(selectinload(UsageSnapshot.account))
        .where(UsageSnapshot.account_id == account_id)
        .order_by(UsageSnapshot.captured_at.desc(), UsageSnapshot.id.desc())
        .limit(1)
    )


def _latest_refresh_error(session: Session, account_id: int) -> str | None:
    event = session.scalar(
        select(EventLog)
        .where(
            EventLog.account_id == account_id,
            EventLog.category == TELEMETRY_REFRESH_FAILED_CATEGORY,
        )
        .order_by(EventLog.created_at.desc(), EventLog.id.desc())
        .limit(1)
    )
    if event is None:
        return None

    snapshot = latest_usage_snapshot(session, account_id)
    if snapshot is not None and _as_aware_utc(event.created_at) <= _as_aware_utc(
        snapshot.captured_at
    ):
        return None

    if event.payload_json:
        try:
            payload = json.loads(event.payload_json)
        except json.JSONDecodeError:
            payload = {}
        error = payload.get("error")
        if isinstance(error, str) and error:
            return error
    return event.message


def normalize_rate_limits(payload: dict[str, Any]) -> NormalizedUsage:
    snapshot = _select_rate_limit_snapshot(payload)
    if not isinstance(snapshot, dict):
        return NormalizedUsage(None, None, "unsupported", "Missing rateLimits object")

    windows = [_parse_window(snapshot.get("primary")), _parse_window(snapshot.get("secondary"))]
    five_hour = _find_window(windows, FIVE_HOUR_WINDOW_MINUTES)
    weekly = _find_window(windows, WEEKLY_WINDOW_MINUTES)

    if five_hour is not None and weekly is not None:
        return NormalizedUsage(five_hour, weekly, "ok", None)
    if five_hour is not None or weekly is not None:
        return NormalizedUsage(
            five_hour,
            weekly,
            "partial",
            "Only one expected rate-limit window was present",
        )
    return NormalizedUsage(
        None,
        None,
        "unsupported",
        "No recognized 300-minute or 10080-minute rate-limit windows were present",
    )


def _select_rate_limit_snapshot(payload: dict[str, Any]) -> dict[str, Any] | None:
    by_limit_id = payload.get("rateLimitsByLimitId")
    if isinstance(by_limit_id, dict):
        codex_limits = by_limit_id.get("codex")
        if isinstance(codex_limits, dict):
            return codex_limits

    rate_limits = payload.get("rateLimits")
    return rate_limits if isinstance(rate_limits, dict) else None


def _parse_window(value: Any) -> RateLimitWindow | None:
    if not isinstance(value, dict):
        return None
    if "usedPercent" not in value:
        return None

    duration = _optional_int(value.get("windowDurationMins"))
    reset_at = _unix_seconds_to_datetime(value.get("resetsAt"))
    return RateLimitWindow(
        used_percent=float(value["usedPercent"]),
        reset_at=reset_at,
        window_minutes=duration,
    )


def _find_window(
    windows: list[RateLimitWindow | None],
    window_minutes: int,
) -> RateLimitWindow | None:
    for window in windows:
        if window is not None and window.window_minutes == window_minutes:
            return window
    return None


def _snapshot_from_normalized(
    *,
    account_id: int,
    captured_at: datetime,
    raw_usage_id: int,
    normalized: NormalizedUsage,
    previous: UsageSnapshot | None,
    expected,
    source: str = "codex-app-server",
) -> UsageSnapshot:
    five_hour = normalized.five_hour
    weekly = normalized.weekly
    five_hour_observed_reset_at = _pick(
        five_hour.reset_at if five_hour else None,
        previous.five_hour_observed_reset_at
        if previous and previous.five_hour_observed_reset_at
        else previous.five_hour_reset_at
        if previous
        else None,
    )
    weekly_observed_reset_at = _pick(
        weekly.reset_at if weekly else None,
        previous.weekly_observed_reset_at
        if previous and previous.weekly_observed_reset_at
        else previous.weekly_reset_at
        if previous
        else None,
    )
    return UsageSnapshot(
        account_id=account_id,
        captured_at=captured_at,
        five_hour_used_percent=_pick(
            five_hour.used_percent if five_hour else None,
            previous.five_hour_used_percent if previous else None,
        ),
        five_hour_window_minutes=_pick(
            five_hour.window_minutes if five_hour else None,
            previous.five_hour_window_minutes if previous else None,
        ),
        five_hour_reset_at=_pick(
            five_hour.reset_at if five_hour else None,
            previous.five_hour_reset_at if previous else None,
        ),
        five_hour_expected_reset_at=(
            expected.five_hour_reset_at if expected is not None else None
        ),
        five_hour_observed_reset_at=five_hour_observed_reset_at,
        weekly_used_percent=_pick(
            weekly.used_percent if weekly else None,
            previous.weekly_used_percent if previous else None,
        ),
        weekly_window_minutes=_pick(
            weekly.window_minutes if weekly else None,
            previous.weekly_window_minutes if previous else None,
        ),
        weekly_reset_at=_pick(
            weekly.reset_at if weekly else None,
            previous.weekly_reset_at if previous else None,
        ),
        weekly_expected_reset_at=None,
        weekly_observed_reset_at=weekly_observed_reset_at,
        parser_status=normalized.parser_status,
        parser_message=normalized.parser_message,
        source=source,
        raw_usage_id=raw_usage_id,
    )


def _pick(new_value: Any, previous_value: Any) -> Any:
    return new_value if new_value is not None else previous_value


def _optional_int(value: Any) -> int | None:
    if value is None:
        return None
    return int(value)


def _unix_seconds_to_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    return datetime.fromtimestamp(int(value), UTC)


def _friendly_refresh_error(exc: Exception) -> str:
    detail = str(exc)
    if isinstance(exc, FileNotFoundError) or "No such file or directory" in detail:
        return (
            "Codex CLI is not available in this runtime. Rebuild the Docker image "
            "or install the openai-codex CLI dependency."
        )
    return detail


def _as_aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)
