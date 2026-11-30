"""Health checks for everything the tool depends on.

Each check returns ok / warn / fail with a plain-language detail and timing.
A check is written to the log only when its status changes (so problems are
logged once when they start and once when they clear).
"""

from __future__ import annotations

import os
import shutil
import time
from datetime import datetime, timedelta, timezone
from importlib.metadata import version as package_version
from pathlib import Path
from typing import Any, Callable

from jira_agent import auth
from jira_agent.audit.log import AuditLog
from jira_agent.board_config import BoardConfig, load_board_config
from jira_agent.config import get_secrets
from jira_agent.db import Database, describe as describe_db, is_postgres
from jira_agent.jira.client import JiraClient
from jira_agent.logs import get_logger, read_logs
from jira_agent.planner.prompts import PROMPT_VERSION

log = get_logger("monitor")
DATA_DIR = Path("data")
STARTED_AT = datetime.now()  # when this server process started
_last_status: dict[str, str] = {}


def on_render() -> bool:
    return bool(os.environ.get("RENDER"))


def _check(name: str, fn: Callable[[], tuple[str, str]]) -> dict[str, Any]:
    started = time.monotonic()
    try:
        status, detail = fn()
    except Exception as exc:  # any failure becomes a readable "fail"
        status, detail = "fail", f"{type(exc).__name__}: {exc}"
    elapsed_ms = int((time.monotonic() - started) * 1000)
    previous = _last_status.get(name)
    _last_status[name] = status
    if status != previous:
        if status == "fail":
            log.error("Health check FAILED: %s: %s", name, detail)
        elif status == "warn":
            log.warning("Health check warning: %s: %s", name, detail)
        elif previous is not None:
            log.info("Health check recovered: %s is OK again", name)
    return {"name": name, "status": status, "detail": detail, "ms": elapsed_ms}


def _utc_cutoff(hours: int = 24) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")


def run_health_checks(config_path: Path, board: BoardConfig | None = None) -> list[dict[str, Any]]:
    state: dict[str, BoardConfig] = {}

    def app_info() -> tuple[str, str]:
        commit = (os.environ.get("RENDER_GIT_COMMIT") or "")[:7]
        where = "Render" if on_render() else "this computer"
        parts = [f"Version {package_version('jira-sprint-agent')}"]
        if commit:
            parts.append(f"commit {commit}")
        parts.append(f"running on {where} since {STARTED_AT:%Y-%m-%d %H:%M}")
        parts.append(f"planner prompt {PROMPT_VERSION}")
        return "ok", "; ".join(parts)

    def settings() -> tuple[str, str]:
        missing = get_secrets().placeholder_problems()
        if missing:
            return "fail", "Still template placeholders in settings: " + ", ".join(missing)
        config = board or load_board_config(config_path)
        state["config"] = config
        return "ok", (f"{config.project_key} board {config.board_id}, "
                      f"{len(config.team)} team members (" + ("stored in the database" if board else f"config from {config_path}") + ")")

    def database() -> tuple[str, str]:
        with Database() as db:
            db.fetchone("SELECT 1 AS ok")
        return "ok", f"{describe_db()} is reachable"

    def jira() -> tuple[str, str]:
        with JiraClient(max_retries=1) as client:
            me = client.get("/rest/api/3/myself")
            detail = f"Signed in as {me.get('displayName', 'unknown')}"
            config = state.get("config")
            if config:
                board = client.get(f"/rest/agile/1.0/board/{config.board_id}")
                detail += f"; board '{board.get('name', config.board_id)}' reachable"
        return "ok", detail

    def claude() -> tuple[str, str]:
        import anthropic

        client = anthropic.Anthropic(
            api_key=get_secrets().anthropic_api_key.get_secret_value(), max_retries=1, timeout=20
        )
        config = state.get("config")
        if config:
            client.models.retrieve(config.claude.model)
            return "ok", f"API key accepted; model {config.claude.model} is available"
        client.models.list(limit=1)
        return "ok", "API key accepted"

    def accounts() -> tuple[str, str]:
        users = auth.user_count()  # also makes sure the tables exist
        with Database() as db:
            row = db.fetchone("SELECT COUNT(*) AS n FROM sessions WHERE expires_at > ?", (time.time(),))
        active = int(row["n"]) if row else 0
        if users == 0:
            return "warn", "No accounts yet, so nobody can log in"
        return "ok", f"{users} account{'s' if users != 1 else ''}; {active} active login session{'s' if active != 1 else ''}"

    def run_history() -> tuple[str, str]:
        with AuditLog() as audit_log:
            runs = audit_log.list_runs(1)
        if not runs:
            return "ok", "Ready (no runs yet)"
        last = runs[0]
        status = "warn" if last["status"] == "completed_with_errors" else "ok"
        return status, (f"Last run #{last['id']}: {last['status'].replace('_', ' ')} "
                        f"at {last['started_at'][:16].replace('T', ' ')} UTC")

    def jira_changes() -> tuple[str, str]:
        with AuditLog():
            pass  # makes sure the tables exist
        with Database() as db:
            rows = db.fetchall(
                "SELECT outcome, COUNT(*) AS n FROM action_results WHERE recorded_at >= ? GROUP BY outcome",
                (_utc_cutoff(),),
            )
        counts = {r["outcome"]: int(r["n"]) for r in rows}
        applied, failed = counts.get("applied", 0), counts.get("failed", 0)
        detail = f"{applied} applied, {failed} failed, {counts.get('dry-run', 0)} dry-run in the last 24 hours"
        return ("warn" if failed else "ok"), detail

    def claude_usage() -> tuple[str, str]:
        with AuditLog():
            pass
        with Database() as db:
            row = db.fetchone(
                "SELECT COUNT(*) AS runs, COALESCE(SUM(input_tokens), 0) AS tin, "
                "COALESCE(SUM(output_tokens), 0) AS tout FROM runs WHERE started_at >= ?",
                (_utc_cutoff(),),
            )
        runs, tin, tout = (int(row["runs"]), int(row["tin"]), int(row["tout"])) if row else (0, 0, 0)
        return "ok", f"{runs} runs; {tin:,} tokens in, {tout:,} out in the last 24 hours (applied and dry runs)"

    def recent_errors() -> tuple[str, str]:
        entries, _ = read_logs(min_level="WARNING", max_entries=5000)
        cutoff = (datetime.now() - timedelta(hours=24)).isoformat(timespec="seconds")
        recent = [e for e in entries if e.get("time", "") >= cutoff and e.get("source") != "monitor"]
        errors = sum(1 for e in recent if e.get("level") in ("ERROR", "CRITICAL"))
        warnings = sum(1 for e in recent if e.get("level") == "WARNING")
        scope = "since this server started" if on_render() else "in the last 24 hours"
        return ("warn" if errors else "ok"), f"{errors} errors, {warnings} warnings {scope}"

    def disk() -> tuple[str, str]:
        if on_render():
            return "ok", "Managed by Render; data is stored in the database, not on disk"
        usage = shutil.disk_usage(DATA_DIR if DATA_DIR.exists() else Path("."))
        free_gb = usage.free / 1e9
        used_mb = sum(f.stat().st_size for f in DATA_DIR.rglob("*") if f.is_file()) / 1e6 \
            if DATA_DIR.exists() else 0.0
        status = "fail" if free_gb < 0.5 else "warn" if free_gb < 2 else "ok"
        return status, f"{free_gb:.1f} GB free; the tool's data uses {used_mb:.1f} MB"

    return [
        _check("App", app_info),
        _check("Settings (secrets and board config)", settings),
        _check("Database", database),
        _check("Jira API", jira),
        _check("Anthropic API (Claude)", claude),
        _check("Accounts and sessions", accounts),
        _check("Run history", run_history),
        _check("Jira changes (24 h)", jira_changes),
        _check("Claude usage (24 h)", claude_usage),
        _check("Errors in the logs", recent_errors),
        _check("Disk space", disk),
    ]
