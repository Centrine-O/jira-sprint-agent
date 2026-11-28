"""Central logging for the whole tool.

Everything logs through get_logger("area"). Output goes to:
- the terminal (human-readable)
- data/logs/agent.log: one JSON object per line, rotated at 2 MB, 5 old copies kept.
  The web Monitor page reads this file, so it shows activity from both the
  web interface and command-line runs, and survives restarts.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

LOG_DIR = Path("data/logs")
LOG_FILE = LOG_DIR / "agent.log"
ROOT = "jira_agent"
LEVELS = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40, "CRITICAL": 50}
TAIL_BYTES = 300_000  # how far back the Monitor page looks on first load

_configured = False


class JsonLineFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "time": datetime.fromtimestamp(record.created).isoformat(timespec="seconds"),
            "level": record.levelname,
            "source": record.name.removeprefix(f"{ROOT}.") if record.name != ROOT else "app",
            "message": record.getMessage(),
        }
        if record.exc_info:
            entry["detail"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False)


def setup_logging(level: str = "INFO", to_console: bool = True) -> None:
    """Configure logging once per process. Safe to call more than once."""
    global _configured
    if _configured:
        return
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    file_handler = RotatingFileHandler(LOG_FILE, maxBytes=2_000_000, backupCount=5, encoding="utf-8")
    file_handler.setFormatter(JsonLineFormatter())

    logger = logging.getLogger(ROOT)
    logger.setLevel(level)
    logger.propagate = False
    logger.addHandler(file_handler)
    if to_console:
        console = logging.StreamHandler()
        console.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%H:%M:%S"))
        logger.addHandler(console)

    # Web server errors (crashes inside a page) go to the same file.
    logging.getLogger("uvicorn.error").addHandler(file_handler)
    _configured = True


def get_logger(area: str) -> logging.Logger:
    """e.g. get_logger("jira"), get_logger("planner"), get_logger("web")."""
    return logging.getLogger(f"{ROOT}.{area}")


def read_logs(
    offset: int | None = None,
    min_level: str = "DEBUG",
    max_entries: int = 500,
) -> tuple[list[dict[str, Any]], int]:
    """Read log entries from the file.

    offset=None reads the most recent entries; otherwise reads everything
    written after `offset` (the byte position returned by the previous call).
    Returns (entries, new_offset).
    """
    if not LOG_FILE.exists():
        return [], 0
    size = LOG_FILE.stat().st_size
    threshold = LEVELS.get(min_level.upper(), 0)

    if offset is None or offset > size:  # first load, or the file was rotated
        start = max(0, size - TAIL_BYTES) if offset is None else 0
    else:
        start = offset

    with LOG_FILE.open("rb") as f:
        f.seek(start)
        chunk = f.read()
    lines = chunk.decode("utf-8", errors="replace").splitlines()
    if start > 0 and offset is None and lines:
        lines = lines[1:]  # first line is probably cut in half

    entries = []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            entry = {"time": "", "level": "INFO", "source": "raw", "message": line}
        if LEVELS.get(entry.get("level", "INFO"), 20) >= threshold:
            entries.append(entry)
    return entries[-max_entries:], start + len(chunk)
