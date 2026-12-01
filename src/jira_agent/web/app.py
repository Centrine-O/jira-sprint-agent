"""Local web interface: paste updates -> review -> approve -> results.

Runs on 127.0.0.1 only (see `jira-agent serve`). Uses the same planner,
validator, executor and audit log as the command line.
"""

from __future__ import annotations

import os
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from jira_agent.audit.log import AuditLog
from jira_agent.board_config import DEFAULT_CONFIG_PATH, BoardConfig, ConfigError, load_board_config
from jira_agent.config import get_secrets
from jira_agent.executor.executor import ActionOutcome, Executor
from jira_agent.executor.validator import CheckedAction, validate_plan
from jira_agent.jira.client import JiraClient, JiraError
from jira_agent.planner.context import build_board_context
from jira_agent.planner.planner import PlannerError, PlanResult, plan_updates
from jira_agent.planner.schema import HIGH_IMPACT

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
PENDING_TTL_SECONDS = 60 * 60  # an unapplied plan expires after 1 hour
COMMON_FIELDS = {"id", "type", "target", "depends_on", "source_text", "on_behalf_of", "confidence", "reasoning"}

from jira_agent.logs import get_logger, setup_logging  # noqa: E402

setup_logging()
log = get_logger("web")

app = FastAPI(title="Jira Sprint Agent", docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def log_requests(request: Request, call_next):
    import logging as _logging
    started = time.monotonic()
    try:
        response = await call_next(request)
    except Exception:
        log.exception("Page %s %s crashed", request.method, request.url.path)
        raise
    elapsed_ms = int((time.monotonic() - started) * 1000)
    if response.status_code >= 500:
        level = _logging.ERROR
    elif response.status_code >= 400:
        level = _logging.WARNING
    else:
        level = _logging.DEBUG
    log.log(level, "%s %s -> %d (%d ms)", request.method, request.url.path, response.status_code, elapsed_ms)
    return response


@dataclass
class PendingPlan:
    id: str
    created: float
    text: str
    update_from: str | None
    runner: str
    result: PlanResult
    checked: list[CheckedAction]
    config: BoardConfig | None = None


_pending: dict[str, PendingPlan] = {}
_lock = threading.Lock()


# ---- helpers ---------------------------------------------------------------

def _config_path() -> Path:
    return Path(os.environ.get("JIRA_AGENT_CONFIG", str(DEFAULT_CONFIG_PATH)))


def _jira_url() -> str:
    try:
        return get_secrets().jira_base_url
    except Exception:
        return ""


def _render(request: Request, name: str, **context) -> HTMLResponse:
    context.setdefault("jira_url", _jira_url())
    context.setdefault("config_file", str(_config_path()))
    context.setdefault("all_boards", _safe_list_boards())
    return TEMPLATES.TemplateResponse(request, name, context)


def _cleanup() -> None:
    now = time.time()
    with _lock:
        for pid in [pid for pid, p in _pending.items() if now - p.created > PENDING_TTL_SECONDS]:
            del _pending[pid]


def _get_pending(pid: str) -> PendingPlan | None:
    _cleanup()
    with _lock:
        return _pending.get(pid)


def _make_plan(config: BoardConfig, text: str, update_from: str | None) -> PendingPlan:
    with AuditLog() as audit:
        recent = audit.recent_changes(config.project_key)
    with JiraClient() as jira:
        runner = jira.get("/rest/api/3/myself").get("displayName", "Scrum Master")
        context = build_board_context(jira, config, recent_changes=recent)
        result = plan_updates(config, context, text, runner=runner, update_from=update_from)
        checked = validate_plan(result.plan, config, context, jira)
    pending = PendingPlan(
        id=secrets.token_urlsafe(12), created=time.time(), text=text,
        update_from=update_from, runner=runner, result=result, checked=checked, config=config,
    )
    with _lock:
        _pending[pending.id] = pending
    return pending


def _execute(
    config: BoardConfig,
    pending: PendingPlan,
    approved: set[str],
    confirmed: set[str],
    dry_run: bool,
) -> tuple[int, list[ActionOutcome]]:
    status = "dry_run" if dry_run else "completed"
    if not approved:
        status = "cancelled"
    with JiraClient() as jira, AuditLog() as audit:
        result = pending.result
        run_id = audit.start_run(
            runner=pending.runner, project_key=config.project_key, updates_text=pending.text,
            plan=result.plan.model_dump(mode="json"), model=result.model,
            prompt_version=result.prompt_version, input_tokens=result.input_tokens,
            output_tokens=result.output_tokens, dry_run=dry_run,
        )
        executor = Executor(jira, config, audit, run_id, pending.runner,
                            dry_run=dry_run, confirmed_high_impact=confirmed)
        outcomes = executor.run(pending.checked, approved)
        if status == "completed" and any(o.outcome == "failed" for o in outcomes):
            status = "completed_with_errors"
        audit.finish_run(run_id, status)
    return run_id, outcomes


def _review_rows(pending: PendingPlan) -> list[dict]:
    rows = []
    for c in pending.checked:
        a = c.action
        rows.append({
            "c": c,
            "a": a,
            "details": {k: v for k, v in a.model_dump().items()
                        if k not in COMMON_FIELDS and v not in (None, [], "")},
            "high_impact": a.type in HIGH_IMPACT,
            "default_on": c.ok and a.confidence == "high" and a.type not in HIGH_IMPACT,
            "sprint_name": c.resolved.get("sprint_name") or a.sprint or "",
        })
    return rows


# ---- pages -----------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
def index(request: Request) -> HTMLResponse:
    try:
        config, error = _current_board(request), None
    except ConfigError as exc:
        config, error = None, str(exc)
    return _render(request, "index.html", config=config, error=error, text="", update_from="")


@app.post("/plan", response_class=HTMLResponse)
async def make_plan(request: Request, text: str = Form(""), update_from: str = Form("")):
    try:
        config = _current_board(request)
    except ConfigError as exc:
        return _render(request, "index.html", config=None, error=str(exc), text=text, update_from=update_from)
    if not text.strip():
        return _render(request, "index.html", config=config, error="Paste some updates first.",
                       text=text, update_from=update_from)
    try:
        pending = await run_in_threadpool(_make_plan, config, text, update_from or None)
    except (JiraError, PlannerError) as exc:
        return _render(request, "index.html", config=config, error=str(exc), text=text, update_from=update_from)
    return RedirectResponse(f"/review/{pending.id}", status_code=303)


@app.get("/review/{pid}", response_class=HTMLResponse)
def review(request: Request, pid: str) -> HTMLResponse:
    pending = _get_pending(pid)
    config = _current_board(request)
    if pending is None:
        return _render(request, "index.html", config=config, text="", update_from="",
                       error="That plan has expired or was already applied. Paste the updates again.")
    return _render(request, "review.html", config=pending.config or config, p=pending, rows=_review_rows(pending), error=None)


@app.post("/clarify/{pid}", response_class=HTMLResponse)
async def clarify(request: Request, pid: str):
    pending = _get_pending(pid)
    config = _current_board(request)
    if pending is None:
        return RedirectResponse(f"/review/{pid}", status_code=303)
    form = await request.form()
    config = pending.config or config
    answers = []
    for i, q in enumerate(pending.result.plan.clarifications):
        answer = str(form.get(f"answer_{i}", "")).strip()
        if answer:
            answers.append(f"- Question: {q.question}\n  Answer: {answer}")
    if not answers:
        return RedirectResponse(f"/review/{pid}", status_code=303)
    text = (pending.text.rstrip() + "\n\nAnswers from the Scrum Master to your earlier questions:\n"
            + "\n".join(answers))
    try:
        new_pending = await run_in_threadpool(_make_plan, config, text, pending.update_from)
    except (JiraError, PlannerError) as exc:
        return _render(request, "review.html", config=config, p=pending,
                       rows=_review_rows(pending), error=str(exc))
    with _lock:
        _pending.pop(pid, None)
    return RedirectResponse(f"/review/{new_pending.id}", status_code=303)


@app.post("/apply/{pid}", response_class=HTMLResponse)
async def apply(request: Request, pid: str):
    pending = _get_pending(pid)
    config = _current_board(request)
    if pending is None:
        return _render(request, "index.html", config=config, text="", update_from="",
                       error="That plan has expired or was already applied. Paste the updates again.")
    form = await request.form()
    config = pending.config or config
    dry_run = str(form.get("mode", "dry")) != "apply"
    ready = {c.action.id for c in pending.checked if c.ok}
    approved = {str(v) for v in form.getlist("approved")} & ready

    confirmed: set[str] = set()
    confirmations: dict[str, str] = {}
    for c in pending.checked:
        if c.action.id in approved and c.action.type in HIGH_IMPACT:
            typed = str(form.get(f"confirm_{c.action.id}", "")).strip()
            confirmations[c.action.id] = typed
            name = c.resolved.get("sprint_name") or c.action.sprint or ""
            if name and typed == name:
                confirmed.add(c.action.id)

    try:
        run_id, outcomes = await run_in_threadpool(_execute, config, pending, approved, confirmed, dry_run)
    except JiraError as exc:
        return _render(request, "review.html", config=config, p=pending,
                       rows=_review_rows(pending), error=f"Jira: {exc}")

    if not dry_run:
        with _lock:
            _pending.pop(pid, None)  # can't be applied twice

    order = {c.action.id: i for i, c in enumerate(pending.checked)}
    outcomes = sorted(outcomes, key=lambda o: order.get(o.action_id, 0))
    counts = {k: sum(1 for o in outcomes if o.outcome == k)
              for k in ("applied", "dry-run", "skipped", "failed")}
    changed_keys = list(dict.fromkeys(
        o.issue_key for o in outcomes
        if o.outcome == "applied" and o.issue_key and not o.issue_key.startswith("NEW-")
    ))
    from urllib.parse import quote
    base_url = _jira_url()
    board_url = f"{base_url}/secure/RapidBoard.jspa?rapidView={config.board_id}" if base_url else ""
    changed_url = (f"{base_url}/issues/?jql="
                   + quote(f"key in ({', '.join(changed_keys)}) ORDER BY updated DESC")) \
        if base_url and changed_keys else ""
    return _render(
        request, "results.html", config=config, p=pending, run_id=run_id, outcomes=outcomes,
        counts=counts, dry_run=dry_run, approved=sorted(approved, key=lambda i: order.get(i, 0)),
        confirmations=confirmations, board_url=board_url, changed_url=changed_url,
        changed_keys=changed_keys,
    )


@app.get("/history", response_class=HTMLResponse)
def history(request: Request) -> HTMLResponse:
    with AuditLog() as audit:
        runs = audit.list_runs(50)
    return _render(request, "history.html", runs=runs)


@app.get("/history/{run_id}", response_class=HTMLResponse)
def run_detail(request: Request, run_id: int) -> HTMLResponse:
    with AuditLog() as audit:
        run = audit.get_run(run_id)
    if run is None:
        with AuditLog() as audit:
            runs = audit.list_runs(50)
        return _render(request, "history.html", runs=runs, error=f"Run #{run_id} not found.")
    actions = {a.get("id"): a for a in (run.get("plan") or {}).get("actions", [])}
    return _render(request, "run.html", run=run, actions=actions)


# ---- monitoring ------------------------------------------------------------

from datetime import datetime as _datetime  # noqa: E402

from fastapi.responses import FileResponse, JSONResponse  # noqa: E402

from jira_agent.logs import LOG_FILE, read_logs  # noqa: E402
from jira_agent.monitoring import run_health_checks  # noqa: E402

_STATUS_ORDER = {"ok": 0, "warn": 1, "fail": 2}


@app.get("/monitor", response_class=HTMLResponse)
def monitor(request: Request) -> HTMLResponse:
    try:
        config = _current_board(request)
    except ConfigError:
        config = None
    return _render(request, "monitor.html", config=config)


@app.get("/monitor/health")
async def monitor_health(request: Request) -> JSONResponse:
    checks = await run_in_threadpool(run_health_checks, _config_path(), _current_board_or_none(request))
    overall = max((c["status"] for c in checks), key=lambda s: _STATUS_ORDER.get(s, 0), default="ok")
    return JSONResponse({
        "overall": overall,
        "checked_at": _datetime.now().isoformat(timespec="seconds"),
        "checks": checks,
    })


@app.get("/monitor/logs")
def monitor_logs(offset: int | None = None, level: str = "INFO") -> JSONResponse:
    entries, new_offset = read_logs(offset=offset, min_level=level, max_entries=500)
    return JSONResponse({"entries": entries, "offset": new_offset})


@app.get("/monitor/logs/download")
def monitor_logs_download():
    if not LOG_FILE.exists():
        return JSONResponse({"error": "No log file yet."}, status_code=404)
    return FileResponse(LOG_FILE, filename="agent.log", media_type="text/plain")


# ---- login -----------------------------------------------------------------

from urllib.parse import quote as _quote  # noqa: E402

from jira_agent import auth  # noqa: E402

SESSION_COOKIE = "sa_session"
PUBLIC_PATHS = {"/login", "/healthz"}
LOCK_AFTER_FAILURES = 5
LOCK_WINDOW_SECONDS = 15 * 60
_failures: dict[str, list[float]] = {}


def _cookie_secure() -> bool:
    return os.environ.get("COOKIE_SECURE", "0") == "1"


def _locked_out(key: str) -> bool:
    now = time.time()
    recent = [t for t in _failures.get(key, []) if now - t < LOCK_WINDOW_SECONDS]
    _failures[key] = recent
    return len(recent) >= LOCK_AFTER_FAILURES


def _safe_next(target: str | None) -> str:
    return target if target and target.startswith("/") and not target.startswith("//") else "/"


@app.middleware("http")
async def require_login(request: Request, call_next):
    if request.url.path in PUBLIC_PATHS:
        return await call_next(request)
    user = await run_in_threadpool(auth.session_user, request.cookies.get(SESSION_COOKIE))
    if user is None:
        if request.url.path.startswith("/monitor/"):
            return JSONResponse({"error": "Log in required."}, status_code=401)
        target = request.url.path if request.method == "GET" else "/"
        return RedirectResponse(f"/login?next={_quote(target)}", status_code=303)
    request.state.user = user
    return await call_next(request)


@app.get("/healthz")
def healthz() -> JSONResponse:
    return JSONResponse({"status": "ok"})


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/") -> HTMLResponse:
    no_users = auth.user_count() == 0
    return _render(request, "login.html", hide_sidebar=True, no_users=no_users,
                   error=None, next=_safe_next(next), username="")


@app.post("/login", response_class=HTMLResponse)
async def login_submit(request: Request, username: str = Form(""), password: str = Form(""),
                       next: str = Form("/")):
    client = request.client.host if request.client else "unknown"
    key = f"{username.strip().lower()}|{client}"
    if _locked_out(key):
        log.warning("Login blocked for '%s' from %s: too many failed attempts", username, client)
        return _render(request, "login.html", hide_sidebar=True, no_users=False, next=_safe_next(next),
                       username=username, error="Too many failed attempts. Try again in 15 minutes.")
    ok = await run_in_threadpool(auth.authenticate, username, password)
    if not ok:
        _failures.setdefault(key, []).append(time.time())
        log.warning("Failed login for '%s' from %s", username, client)
        return _render(request, "login.html", hide_sidebar=True, no_users=False, next=_safe_next(next),
                       username=username, error="That username and password don't match.")
    _failures.pop(key, None)
    token = await run_in_threadpool(auth.create_session, username)
    log.info("User '%s' logged in from %s", username.strip(), client)
    response = RedirectResponse(_safe_next(next), status_code=303)
    response.set_cookie(SESSION_COOKIE, token, max_age=auth.SESSION_HOURS * 3600, httponly=True,
                        samesite="lax", secure=_cookie_secure())
    return response


@app.post("/logout")
async def logout(request: Request):
    token = request.cookies.get(SESSION_COOKIE)
    user = getattr(request.state, "user", None)
    await run_in_threadpool(auth.end_session, token)
    if user:
        log.info("User '%s' logged out", user)
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE)
    return response


# ---- first account on a fresh hosted server --------------------------------

def _bootstrap_admin() -> None:
    """If no accounts exist and ADMIN_USERNAME/ADMIN_PASSWORD are set, create that account.

    For hosts without terminal access (e.g. Render free tier). Ignored once any account exists.
    """
    name = os.environ.get("ADMIN_USERNAME", "").strip()
    password = os.environ.get("ADMIN_PASSWORD", "")
    if not name or not password:
        return
    try:
        if auth.user_count() == 0:
            auth.add_user(name, password)
            log.info("Created the first account '%s' from ADMIN_USERNAME", name)
    except Exception as exc:  # never stop the app from starting
        log.error("Couldn't create the first account from ADMIN_USERNAME: %s", exc)


_bootstrap_admin()


# ---- boards: which project each user is working on --------------------------

from jira_agent import boards as boards_mod  # noqa: E402


def _current_board_or_none(request: Request) -> BoardConfig | None:
    user = getattr(request.state, "user", None)
    return boards_mod.get_active_board(user) if user else None


def _current_board(request: Request) -> BoardConfig:
    board = _current_board_or_none(request)
    if board is None:
        raise ConfigError("No boards are set up yet. Open Boards and add one.")
    return board


def _safe_list_boards() -> list[BoardConfig]:
    try:
        return boards_mod.list_boards()
    except Exception:  # never break a page because of this list
        return []


@app.post("/boards/switch")
async def switch_board(request: Request, project_key: str = Form("")):
    user = getattr(request.state, "user", None)
    try:
        await run_in_threadpool(boards_mod.set_active_board, user, project_key)
        log.info("User '%s' switched to board %s", user, project_key)
    except boards_mod.BoardError as exc:
        log.warning("Board switch failed for '%s': %s", user, exc)
    back = request.headers.get("referer", "/")
    from urllib.parse import urlparse
    path = urlparse(back).path or "/"
    if path.startswith("/review/") or path.startswith("/apply/") or path.startswith("/clarify/"):
        path = "/"  # a plan belongs to its own board; start fresh on the new one
    return RedirectResponse(path, status_code=303)


def _import_board_file_once() -> None:
    """On a fresh database, bring in an existing settings file (e.g. Render's secret file)."""
    try:
        imported = boards_mod.import_from_file_if_empty(_config_path())
        if imported:
            log.info("Imported board %s from %s on first start", imported.project_key, _config_path())
    except Exception as exc:  # never stop the app from starting
        log.error("Couldn't import the board settings file: %s", exc)


_import_board_file_once()


# ---- boards page: add, edit, refresh, remove ---------------------------------

from pydantic import ValidationError as _ValidationError  # noqa: E402

from jira_agent.jira import discovery as _discovery  # noqa: E402


def _boards_redirect(message: str) -> RedirectResponse:
    return RedirectResponse("/boards?msg=" + _quote(message), status_code=303)


@app.get("/boards", response_class=HTMLResponse)
async def boards_page(request: Request) -> HTMLResponse:
    details = await run_in_threadpool(boards_mod.board_details)
    added = {d["config"].project_key for d in details}

    def fetch_projects() -> list[dict]:
        with JiraClient() as jira:
            return list(jira.paginate("/rest/api/3/project/search"))

    projects, jira_error = [], None
    try:
        projects = await run_in_threadpool(fetch_projects)
    except JiraError as exc:
        jira_error = str(exc)
    available = [p for p in projects if p.get("key") not in added]
    return _render(request, "boards.html", config=_current_board_or_none(request), details=details,
                   available=available, jira_error=jira_error, message=request.query_params.get("msg"))


@app.get("/boards/setup", response_class=HTMLResponse)
async def board_setup(request: Request, key: str = ""):
    key = key.strip().upper()
    if not key:
        return _boards_redirect("Choose a Jira project first.")
    existing = await run_in_threadpool(boards_mod.get_board, key)

    def load() -> tuple[dict, list[dict], list[dict]]:
        with JiraClient() as jira:
            return (_discovery.get_project(jira, key), boards_mod.scrum_boards(jira, key),
                    _discovery.get_team_members(jira, key))

    try:
        project, scrum_boards, members = await run_in_threadpool(load)
    except JiraError as exc:
        return _boards_redirect(f"Couldn't read {key} from Jira: {exc}")
    if not scrum_boards:
        return _boards_redirect(f"{key} has no Scrum board in Jira. Create one there first, then try again.")

    excluded = {e.lower() for e in (existing.excluded_members if existing else [])}
    aliases = {m.account_id: m.aliases for m in existing.team} if existing else {}
    rows = [{"account_id": m["account_id"], "name": m["name"],
             "included": m["name"].lower() not in excluded,
             "aliases": ", ".join(aliases.get(m["account_id"], []))} for m in members]
    type_names = [t["name"] for t in project["issue_types"] if not t["subtask"]]
    default_type = existing.defaults.new_issue_type if existing else ("Task" if "Task" in type_names else type_names[0])
    selected_board = existing.board_id if existing else scrum_boards[0]["id"]
    return _render(request, "board_setup.html", config=_current_board_or_none(request), project=project,
                   scrum_boards=scrum_boards, rows=rows, type_names=type_names, default_type=default_type,
                   selected_board=selected_board, existing=existing)


async def _build_and_save(request: Request, key: str, board_id: int | None, excluded: list[str],
                          aliases: dict[str, list[str]], default_type: str | None) -> RedirectResponse:
    user = request.state.user
    existing = await run_in_threadpool(boards_mod.get_board, key)

    def build() -> BoardConfig:
        with JiraClient() as jira:
            return boards_mod.build_board_config(jira, key, board_id, excluded, aliases, default_type)

    try:
        config = await run_in_threadpool(build)
    except (JiraError, boards_mod.BoardError, _ValidationError) as exc:
        return _boards_redirect(f"Couldn't save {key}: {exc}")
    if existing:  # keep the tool's own settings for this board
        config.claude, config.safety, config.naming = existing.claude, existing.safety, existing.naming
    await run_in_threadpool(boards_mod.save_board, config, user)
    await run_in_threadpool(boards_mod.set_active_board, user, key)
    verb = "updated" if existing else "added"
    return _boards_redirect(f"{config.project_name} ({key}) {verb}, with {len(config.team)} team members. "
                            "You're now working on this board.")


@app.post("/boards/setup")
async def board_setup_save(request: Request):
    form = await request.form()
    key = str(form.get("project_key", "")).strip().upper()
    board_id = int(form.get("board_id") or 0) or None
    default_type = str(form.get("default_type", "")).strip() or None
    excluded: list[str] = []
    aliases: dict[str, list[str]] = {}
    for i in range(int(form.get("member_count") or 0)):
        account_id = str(form.get(f"account_id_{i}", ""))
        name = str(form.get(f"name_{i}", ""))
        if not form.get(f"include_{i}"):
            excluded.append(name)
        nicknames = [a.strip() for a in str(form.get(f"aliases_{i}", "")).split(",") if a.strip()]
        if nicknames:
            aliases[account_id] = nicknames
    return await _build_and_save(request, key, board_id, excluded, aliases, default_type)


@app.post("/boards/{key}/refresh")
async def board_refresh(request: Request, key: str):
    existing = await run_in_threadpool(boards_mod.get_board, key)
    if existing is None:
        return _boards_redirect(f"There's no board {key}.")
    aliases = {m.account_id: m.aliases for m in existing.team if m.aliases}
    return await _build_and_save(request, existing.project_key, existing.board_id, existing.excluded_members,
                                 aliases, existing.defaults.new_issue_type)


@app.post("/boards/{key}/remove")
async def board_remove(request: Request, key: str):
    try:
        await run_in_threadpool(boards_mod.remove_board, key)
    except boards_mod.BoardError as exc:
        return _boards_redirect(str(exc))
    log.info("User '%s' removed board %s", request.state.user, key)
    return _boards_redirect(f"Board {key} removed from the tool. Nothing was changed in Jira.")
