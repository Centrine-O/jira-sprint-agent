"""Boards stored in the database, so the tool can work with any number of Jira projects.

- boards:        one row per Jira project, holding its full BoardConfig as JSON
- user_settings: which board each logged-in user is currently working on

Settings files (config.yaml) still work: if no boards exist yet, the file is
imported once, so existing setups carry over automatically.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from jira_agent.board_config import BoardConfig, ConfigError, load_board_config
from jira_agent.db import Database
from jira_agent.jira import discovery
from jira_agent.jira.client import JiraClient
from jira_agent.logs import get_logger

log = get_logger("boards")

SCHEMA = """
CREATE TABLE IF NOT EXISTS boards (
    project_key  TEXT PRIMARY KEY,
    config_json  TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    created_by   TEXT
);
CREATE TABLE IF NOT EXISTS user_settings (
    username      TEXT PRIMARY KEY,
    active_board  TEXT
)
"""


class BoardError(Exception):
    """A board action failed. The message is written for humans."""


def _db() -> Database:
    database = Database()
    database.ensure_schema("boards", SCHEMA)
    return database


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---- reading and writing boards -------------------------------------------

def list_boards() -> list[BoardConfig]:
    with _db() as db:
        rows = db.fetchall("SELECT config_json FROM boards ORDER BY project_key")
    return [BoardConfig.model_validate(json.loads(r["config_json"])) for r in rows]


def get_board(project_key: str) -> BoardConfig | None:
    with _db() as db:
        row = db.fetchone("SELECT config_json FROM boards WHERE project_key = ?", (project_key.upper(),))
    return BoardConfig.model_validate(json.loads(row["config_json"])) if row else None


def board_details() -> list[dict[str, Any]]:
    """Boards with who added them and when, for the Boards page."""
    with _db() as db:
        rows = db.fetchall(
            "SELECT project_key, config_json, created_at, updated_at, created_by FROM boards ORDER BY project_key"
        )
    result = []
    for r in rows:
        config = BoardConfig.model_validate(json.loads(r["config_json"]))
        result.append({"config": config, "created_at": r["created_at"], "updated_at": r["updated_at"],
                       "created_by": r["created_by"]})
    return result


def save_board(config: BoardConfig, by: str | None = None) -> None:
    """Add a board, or replace its settings if it already exists."""
    data = json.dumps(config.model_dump(mode="json"), ensure_ascii=False)
    now = _now()
    with _db() as db:
        db.execute(
            "INSERT INTO boards (project_key, config_json, created_at, updated_at, created_by) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (project_key) DO UPDATE SET config_json = excluded.config_json, "
            "updated_at = excluded.updated_at",
            (config.project_key, data, now, now, by),
        )
    log.info("Board %s saved%s", config.project_key, f" by {by}" if by else "")


def remove_board(project_key: str) -> None:
    with _db() as db:
        removed = db.execute("DELETE FROM boards WHERE project_key = ?", (project_key.upper(),))
        db.execute("UPDATE user_settings SET active_board = NULL WHERE active_board = ?", (project_key.upper(),))
    if removed == 0:
        raise BoardError(f"There's no board {project_key} to remove.")
    log.info("Board %s removed", project_key.upper())


def import_from_file_if_empty(path: Path) -> BoardConfig | None:
    """First start on a new database: bring in an existing settings file, once."""
    with _db() as db:
        row = db.fetchone("SELECT COUNT(*) AS n FROM boards")
    if row and int(row["n"]) > 0:
        return None
    try:
        config = load_board_config(path)
    except ConfigError:
        return None
    save_board(config, by="imported from settings file")
    log.info("Imported board %s from %s", config.project_key, path)
    return config


# ---- which board each user is working on ----------------------------------

def get_active_board(username: str) -> BoardConfig | None:
    """The user's chosen board, or the first board if they haven't chosen (or it was removed)."""
    with _db() as db:
        row = db.fetchone("SELECT active_board FROM user_settings WHERE username = ?", (username,))
    if row and row["active_board"]:
        board = get_board(row["active_board"])
        if board:
            return board
    boards = list_boards()
    return boards[0] if boards else None


def set_active_board(username: str, project_key: str) -> None:
    if get_board(project_key) is None:
        raise BoardError(f"There's no board {project_key}.")
    with _db() as db:
        db.execute(
            "INSERT INTO user_settings (username, active_board) VALUES (?, ?) "
            "ON CONFLICT (username) DO UPDATE SET active_board = excluded.active_board",
            (username, project_key.upper()),
        )


# ---- building a board from Jira -------------------------------------------

def scrum_boards(jira: JiraClient, project_key: str) -> list[dict[str, Any]]:
    return [b for b in discovery.get_boards(jira, project_key) if b["type"] == "scrum"]


def build_board_config(
    jira: JiraClient,
    project_key: str,
    board_id: int | None = None,
    excluded: list[str] | None = None,
    aliases: dict[str, list[str]] | None = None,
    default_type: str | None = None,
) -> BoardConfig:
    """Read a project's setup from Jira and turn it into a BoardConfig.

    `aliases` maps account_id -> nicknames (kept from an existing board when refreshing).
    """
    key = project_key.upper()
    project = discovery.get_project(jira, key)
    boards = scrum_boards(jira, key)
    if not boards:
        raise BoardError(f"{key} has no Scrum board. The tool needs one to manage sprints.")
    board = next((b for b in boards if b["id"] == board_id), boards[0]) if board_id else boards[0]

    excluded = [e.strip() for e in (excluded or []) if e.strip()]
    excluded_lower = {e.lower() for e in excluded}
    aliases = aliases or {}
    team = [
        {"account_id": m["account_id"], "name": m["name"], "aliases": aliases.get(m["account_id"], [])}
        for m in discovery.get_team_members(jira, key)
        if m["name"].lower() not in excluded_lower
    ]

    type_names = [t["name"] for t in project["issue_types"] if not t["subtask"]]
    chosen = default_type or ("Task" if "Task" in type_names else type_names[0])
    chosen = next((n for n in type_names if n.lower() == chosen.lower()), type_names[0])

    return BoardConfig.model_validate({
        "project_key": project["key"],
        "project_name": project["name"],
        "project_style": project["style"],
        "board_id": board["id"],
        "board_name": board["name"],
        "issue_types": project["issue_types"],
        "statuses": discovery.get_statuses(jira, key),
        "fields": discovery.get_special_fields(jira),
        "link_types": discovery.get_link_types(jira),
        "priorities": [p["name"] for p in discovery.get_priorities(jira)],
        "team": team,
        "excluded_members": excluded,
        "defaults": {"new_issue_type": chosen},
    })
