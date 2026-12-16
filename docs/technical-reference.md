# Technical Reference

## Stack

- Python 3.10 or newer.
- FastAPI and Uvicorn.
- Jinja2 server-rendered templates.
- Local HTMX-compatible JavaScript adapter for partial refreshes.
- SQLite.
- SQLAlchemy 2.x and Alembic.
- APScheduler.
- Pydantic Settings.
- `openai-codex` Python package.
- pytest and httpx for tests.

The application intentionally avoids React, Angular, a Node build toolchain, PostgreSQL, Redis, Celery, Kubernetes, and ChatGPT web scraping.

## Package Layout

```text
src/ai_quota_monitor/
|-- __main__.py
|-- config.py
|-- database.py
|-- main.py
|-- migrations.py
|-- routes/
|-- services/
|-- models/
|-- static/
`-- templates/
```

## Database Tables

| Table | Purpose |
| --- | --- |
| `accounts` | Account names, slugs, sort order, archive state, auth status, metadata |
| `account_schedules` | Daily anchor schedule settings and pause state |
| `anchor_runs` | Manual and scheduled anchor history |
| `daily_anchor_recoveries` | One pending provider-reset daily retry per account |
| `usage_raw` | Raw app-server telemetry payloads |
| `usage_snapshots` | Normalized quota windows and reset timestamps |
| `events` | Scheduler, telemetry, update, and anchor events |
| `app_settings` | Global app settings such as the anchor prompt |

## Codex Isolation

Each account uses separate runtime paths:

```text
/var/lib/ai-quota-monitor/account-a/codex-home/
/var/lib/ai-quota-monitor/account-a/workspace/
/var/lib/ai-quota-monitor/account-b/codex-home/
/var/lib/ai-quota-monitor/account-b/workspace/
/var/lib/ai-quota-monitor/account-3/codex-home/
/var/lib/ai-quota-monitor/account-3/workspace/
```

The app clears `CODEX_API_KEY` and `OPENAI_API_KEY` in spawned Codex processes. ChatGPT account authentication is handled by the Codex runtime's device-code flow.

## Account Lifecycle

Existing installations retain the seeded `account-a` and `account-b` rows, schedules, auth homes, and workspaces. Migration `20260910_0006` only adds `sort_order` and nullable `archived_at` metadata, then backfills sort order from the existing rows.

New accounts are created through `POST /accounts`. The service generates a stable slug such as `account-3`, creates isolated runtime directories, and stores a per-account schedule. `list_accounts()` excludes archived accounts by default; callers that need historical labels use `include_archived=True`.

Archiving uses `POST /accounts/{account_id}/archive`. It sets `enabled=false` and `archived_at`, then reloads scheduler jobs and live listeners. Runtime files, telemetry snapshots, events, and anchor history are preserved.

## Authentication Backend

The production auth backend uses `openai_codex` to:

- start ChatGPT device-code login;
- read account metadata without forcing refresh tokens into the database;
- log out an account runtime.

Stored metadata includes:

- auth status;
- account display/email when reported;
- plan type when reported;
- last auth check timestamp.

## Anchor Backend

Manual and scheduled anchors use:

- account-specific `CODEX_HOME`;
- account-specific workspace path;
- ephemeral Codex thread per run;
- read-only sandbox;
- deny-all approval mode.

Anchor history stores prompt, status, timestamps, duration, Codex thread and turn IDs when available, final response, token usage, and errors.

## Telemetry Backend

Quota telemetry uses an account-scoped `codex app-server` process and newline-delimited JSON messages:

- `initialize`;
- `initialized`;
- `account/read` with `{"refreshToken": false}`;
- `account/rateLimits/read`.

Normalized windows are identified by `windowDurationMins`:

| Window | Duration |
| --- | ---: |
| 5-hour | 300 minutes |
| Weekly | 10080 minutes |

Observed reset timestamps from Codex are stored separately from expected 5-hour reset timestamps derived from the local daily schedule. Weekly reset values are observational only.

If app-server payloads are sparse, missing normalized fields carry forward the previous known value. If neither known window can be found, the raw payload is retained and the snapshot is marked `unsupported`.

The database stores Codex's `usedPercent` values. Dashboard and monitor cards display remaining quota as `100 - usedPercent` so the UI aligns with Codex's `Usage remaining` menu.

Concurrent refresh requests for the same account share one backend call. Scheduled polling delays retries after consecutive backend failures, starting at 60 seconds and doubling to a maximum of 30 minutes; a successful refresh resets the delay. Manual refreshes and smart anchors bypass the delay. Cooldowns and runtime counters are held in memory and reset on restart.

Manual refresh failures are recorded as `telemetry.refresh.failed` warning events. If no newer successful snapshot exists, the account card enters a telemetry-error state with the stored failure detail.

## Live Updates

When enabled, the app keeps long-running app-server listeners open for connected accounts. `account/rateLimits/updated` notifications are normalized through the same raw-plus-snapshot path as manual refreshes.

Disable listeners with:

```text
AI_QUOTA_MONITOR_ENABLE_APP_SERVER_NOTIFICATIONS=false
```

## Logging

`ai_quota_monitor.logging_config.configure_logging` attaches a rotating file handler to the `ai_quota_monitor` logger during app creation.

Default path:

```text
data/logs/ai-quota-monitor.log
```

Settings:

| Setting | Purpose |
| --- | --- |
| `AI_QUOTA_MONITOR_LOG_LEVEL` | Log level |
| `AI_QUOTA_MONITOR_LOG_FILE` | Explicit log file path |
| `AI_QUOTA_MONITOR_LOG_MAX_BYTES` | Rotation size |
| `AI_QUOTA_MONITOR_LOG_BACKUP_COUNT` | Number of rotated files |

Route handlers and background services log exceptions before returning user-facing redirects or event rows.

## Scheduler

On startup, APScheduler reads account schedules and creates:

- one same-day 5-hour cadence of daily anchor jobs per enabled account when daily anchors are enabled;

There is no weekly anchor job. Legacy weekly target columns are retained in existing SQLite databases for compatibility, but the application no longer reads or updates them.

Daily cadence jobs are derived from `daily_anchor_time` by repeatedly adding the 300-minute 5-hour window until local midnight. A `05:00` start produces `05:00`, `10:00`, `15:00`, and `20:00`; a `09:00` start produces `09:00`, `14:00`, and `19:00`.

Missed jobs use `AI_QUOTA_MONITOR_MISSED_ANCHOR_POLICY`:

| Policy | Behavior |
| --- | --- |
| `run_if_within_grace` | Run missed jobs only inside the grace window |
| `skip_missed` | Skip jobs missed before the scheduler could run them |

Smart scheduled anchors refresh telemetry before and after the anchor and record whether reset timing changed.

When a daily anchor is blocked, `daily_anchor_recoveries` persists the source,
observed reset instant, due instant, originating run/decision, and a generation
token before APScheduler receives its one-shot recovery job. Startup and reload
reconstruct that job. Fresh raw telemetry is consulted rather than inherited
sparse snapshot fields; exhausted 5-hour and weekly windows select the later
provider reset. The installed SDK currently turns failed turns into plain
`RuntimeError` messages, so its strict terminal usage-limit text is a fallback
only when no fresh structured reset is available. A generation token prevents a
stale job from clearing a newer replacement, and one collision delay is bounded
to one minute before cancellation.

The same APScheduler instance also owns the automatic telemetry poll job, `telemetry:refresh-all`. It refreshes connected, enabled accounts only. The interval defaults to `AI_QUOTA_MONITOR_USAGE_POLL_INTERVAL_MINUTES`, then uses the persisted `usage_poll_interval_minutes` app setting when the scheduler reloads.

## Partial Refreshes

The frontend uses server-rendered partials:

| Partial | Refresh |
| --- | --- |
| `/partials/accounts` | Dashboard account cards |
| `/partials/accounts/{account_id}/usage` | Account usage panel |
| `/partials/scheduler` | Scheduled jobs |
| `/partials/events/recent` | Recent events |
| `/partials/monitor` | Compact monitor |
| `/partials/monitor/{account_slug}` | Single-account compact monitor |

`src/ai_quota_monitor/static/app.js` implements the subset of `hx-get`, `hx-trigger`, and `hx-swap` needed by these fragments.

Partial refreshes are browser-only UI refreshes. They use the persisted `dashboard_refresh_interval_seconds` app setting, which defaults to `AI_QUOTA_MONITOR_DASHBOARD_REFRESH_INTERVAL_SECONDS`. This timer does not fetch fresh Codex quota telemetry; the scheduler telemetry job owns that.

## UI Notes

The dashboard is a dark-first operational interface with an optional persisted light mode. The top gear opens global application settings only: deployment/update controls, dashboard refresh seconds, usage polling minutes, and the global anchor prompt. Each account card's `Settings` button opens that account's schedule controls.

Visible account labels use the Codex account email when available. Until an account is authenticated, the UI uses `Account not logged in` instead of internal seed labels such as Account A or Account B.

Account cards show compact schedule context: all enabled daily weekdays, derived daily wake times, the pause state, and the next scheduled wake call from APScheduler.

All frontend timestamps are formatted in the configured application timezone. SQLite may return UTC datetimes without timezone metadata, so display formatters treat naive database values as UTC before converting them to the local display timezone.

Dashboard quota windows intentionally use compact labels:

- 5-hour: remaining percent, `Reset HH:MM`, and `Anchor HH:MM`
- weekly: remaining percent and Codex's observed reset time

The monitor view is dark-only and intentionally dense. It hides the normal app bar, omits the timeline, and uses compact account labels, status dots, reset chips, and quota bars for a 3.7-inch Raspberry Pi display.

## Native Update Helpers

Proxmox installs keep `/opt/ai-quota-monitor` and `/var/lib/ai-quota-monitor` owned by the unprivileged `aiquota` service user. The installer adds `/opt/ai-quota-monitor` to Git's system `safe.directory` list so root-run reinstall/update commands can inspect the repository after ownership has been transferred to `aiquota`.

The administrative updater entry point is a root-owned wrapper at `/usr/local/bin/ai-quota-monitor-update`, with a `/usr/bin` symlink for minimal `pct enter` PATH environments. The wrapper sources `/etc/ai-quota-monitor.env` and then executes the virtualenv updater, so CLI updates use production database and data paths.

Root-run Proxmox updates can create root-owned files in `.git/objects`, `.venv`, or migration caches. The installer `--update` mode repairs ownership before and after delegating to the updater, and the Python updater adds a Proxmox root-only `chown -R aiquota:aiquota /opt/ai-quota-monitor /var/lib/ai-quota-monitor` step before restart. Dashboard update checks run as `aiquota`, so this ownership repair is required for later `git fetch` checks to keep working.

Dashboard-triggered real updates run as `aiquota`. Because that user should not receive broad systemd privileges, the installer creates a root-owned `/usr/local/sbin/ai-quota-monitor-restart` helper and a narrow sudoers rule allowing only that helper. `SystemService` uses `sudo -n` for this helper when a non-root Proxmox/native web update requests `--restart`; root CLI updates fall back to direct `systemctl restart`.

The dashboard uses `POST /api/system/update/check` for update availability checks. The check fetches upstream metadata, compares the current checkout with the configured remote branch, ignores untracked files, and reports whether an in-app install can safely fast-forward. `POST /api/system/update` remains the mutating path for dry runs and real installs.

### Runtime diagnostics

`GET /api/system/runtime` reports aggregate active app-server processes, active
notification listeners, and telemetry runtime counters. `rss_bytes` is the current
resident memory of the web process on Linux; it excludes child processes and is
`null` when unavailable. `app_server_rss_bytes` sums readable RSS for tracked running
app-server children, including registered listeners and polling clients. It excludes
SDK processes and descendants, and can omit children that exit or become unreadable
during collection; it is `null` without Linux procfs. These are per-process, in-memory diagnostics, reset on
restart, and contain no account identities or credentials.

Notification listeners remain dedicated long-running clients per connected account.
Reusing them for polling would couple request lifetimes and concurrent operations to
the notification connection, so polling continues to use separate short-lived clients.
Listener reload and shutdown are serialized to prevent duplicate clients.
