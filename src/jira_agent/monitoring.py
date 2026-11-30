"""Health checks for everything the tool depends on.

Each check returns ok / warn / fail with a plain-language detail and timing.
Failed or warning checks are also written to the log.
"""

from __future__ import annotations

import shutil
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from jira_agent.audit.log import AuditLog
from jira_agent.board_config import BoardConfig, load_board_config
from jira_agent.config import get_secrets
from jira_agent.jira.client import JiraClient
from jira_agent.db import describe as describe_db
from jira_agent.logs import get_logger, read_logs

log = get_logger("monitor")
_last_status: dict[str, str] = {}  # check name -> last status, so we only log changes
DATA_DIR = Path("data")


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


def run_health_checks(config_path: Path) -> list[dict[str, Any]]:
    state: dict[str, BoardConfig] = {}

    def settings() -> tuple[str, str]:
        missing = get_secrets().placeholder_problems()
        if missing:
            return "fail", "Still template placeholders in .env: " + ", ".join(missing)
        config = load_board_config(config_path)
        state["config"] = config
        return "ok", (f"{config.project_key} board {config.board_id}, "
                      f"{len(config.team)} team members (from {config_path})")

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

    def audit() -> tuple[str, str]:
        with AuditLog() as audit_log:
            runs = audit_log.list_runs(1)
        if not runs:
            return "ok", f"{describe_db()}: ready (no runs yet)"
        last = runs[0]
        status = "warn" if last["status"] == "completed_with_errors" else "ok"
        return status, (f"{describe_db()}: last run #{last['id']}: {last['status'].replace('_', ' ')} "
                        f"at {last['started_at'][:19].replace('T', ' ')} UTC")

    def disk() -> tuple[str, str]:
        usage = shutil.disk_usage(DATA_DIR if DATA_DIR.exists() else Path("."))
        free_gb = usage.free / 1e9
        used_mb = sum(f.stat().st_size for f in DATA_DIR.rglob("*") if f.is_file()) / 1e6 \
            if DATA_DIR.exists() else 0.0
        status = "fail" if free_gb < 0.5 else "warn" if free_gb < 2 else "ok"
        return status, f"{free_gb:.1f} GB free; the tool's data uses {used_mb:.1f} MB"

    def recent_errors() -> tuple[str, str]:
        entries, _ = read_logs(min_level="WARNING", max_entries=5000)
        cutoff = (datetime.now() - timedelta(hours=24)).isoformat(timespec="seconds")
        recent = [e for e in entries if e.get("time", "") >= cutoff and e.get("source") != "monitor"]
        errors = sum(1 for e in recent if e.get("level") in ("ERROR", "CRITICAL"))
        warnings = sum(1 for e in recent if e.get("level") == "WARNING")
        return ("warn" if errors else "ok"), f"{errors} errors, {warnings} warnings in the last 24 hours"

    return [
        _check("Settings (.env and board config)", settings),
        _check("Jira API", jira),
        _check("Anthropic API (Claude)", claude),
        _check("Audit log database", audit),
        _check("Disk space", disk),
        _check("Errors in the last 24 hours", recent_errors),
    ]
