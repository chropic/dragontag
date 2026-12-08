"""FastAPI entry point.

Wires up the session middleware, mounts the templates/static dirs, kicks off
the worker thread + watcher on startup, and defines the route handlers
backing the HTMX-driven UI.

Routes are grouped:

* ``/login`` / ``/logout``           — argon2-backed session auth
* ``/`` and ``/jobs/{id}``           — dashboard and per-job detail
* ``/upload``                        — multipart file upload, kicks pipeline
* ``/queue`` and ``/review/...``     — unified queue page (review candidate
                                       picker, conflict resolver, job list);
                                       bare /review and /jobs redirect here
* ``/settings``                      — UI-editable runtime settings
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import hashlib
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import func, or_, text
from sqlmodel import select
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import album_completion, auth, logsetup, scheduler, tasks
from . import __version__
from .config import LYRICS_FALLBACK_OPTIONS, env, settings, store
from .db import dashboard_stats, session
from .identify import musicbrainz as mbq
from .ingest import pipeline, uploads, watcher
from .library.mover import move
from .library.paths import unique_path
from .timeutil import now_utc
from .models import (
    ACTIVE_JOB_STATUSES as _ACTIVE_JOB_STATUSES,
    FileChange,
    IncompleteAlbum,
    Job,
    JobStatus,
    LibraryFolder,
    MusicBrainzContribution,
    ReviewDraft,
    ReviewReason,
    ScheduledTask,
    Track,
    append_job_log,
)


# ``available_timezones`` may walk the host tzdata tree.  The catalog is
# immutable for the lifetime of a process, so keep that filesystem work out of
# every authenticated settings request (and out of unrelated request latency).
_TIMEZONE_CHOICES = tuple(sorted(available_timezones()))


def _local_tz() -> ZoneInfo:
    """Resolve the display timezone: Docker ``TZ`` env (locked, always wins),
    else the in-app ``settings().timezone`` override, else UTC."""
    tz = os.environ.get("TZ") or settings().timezone or "UTC"
    try:
        return ZoneInfo(tz)
    except (ZoneInfoNotFoundError, KeyError):
        return ZoneInfo("UTC")


def _format_local(dt: datetime | None) -> str:
    """Format a UTC datetime as a local-timezone string using the TZ env var."""
    if dt is None:
        return "—"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local = dt.astimezone(_local_tz())
    return local.strftime("%Y-%m-%d %H:%M")


async def _read_upload_capped(upload: UploadFile, max_bytes: int) -> bytes:
    """Read an UploadFile fully, raising once it exceeds *max_bytes*.

    Chunked so we never buffer more than ``max_bytes`` + one chunk in memory.
    """
    chunks: list[bytes] = []
    total = 0
    while chunk := await upload.read(1 << 20):
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(413, "uploaded file is too large")
        chunks.append(chunk)
    return b"".join(chunks)


def _toast_response(
    redirect_url: str, message: str, level: str = "success", job_id: int | None = None
) -> Response:
    """Return a redirect that also carries an HX-Trigger showToast header.

    ``job_id``, when given, makes the toast clickable to that job's detail page.

    Most callers are plain ``<form method=post>`` submits, where the browser
    follows the 303 itself and the HX-Trigger header is never seen by htmx —
    so the toast is *also* encoded into ``dt_toast``/``dt_level``/``dt_job``
    query params, which the toastManager in base.html shows on page load and
    then strips from the URL.
    """
    params: dict[str, str] = {"dt_toast": message, "dt_level": level}
    if job_id is not None:
        params["dt_job"] = str(job_id)
    sep = "&" if "?" in redirect_url else "?"
    resp = RedirectResponse(redirect_url + sep + urlencode(params), status_code=303)
    payload: dict[str, Any] = {"message": message, "level": level}
    if job_id is not None:
        payload["job_id"] = job_id
    resp.headers["HX-Trigger"] = json.dumps({"showToast": payload})
    return resp


def _toast(message: str, level: str = "success", job_id: int | None = None) -> Response:
    """Return an empty 204 carrying only a showToast trigger.

    For htmx form posts with ``hx-swap="none"``: shows an on-page toast without
    navigating, so user/validation errors surface as an alert instead of a raw
    JSON error page.
    """
    payload: dict[str, Any] = {"message": message, "level": level}
    if job_id is not None:
        payload["job_id"] = job_id
    return Response(
        status_code=204,
        headers={"HX-Trigger": json.dumps({"showToast": payload})},
    )


def _is_htmx(request: Request) -> bool:
    """True when the request came from htmx (so we answer with an in-place swap
    + toast instead of a full-page 303 redirect)."""
    return request.headers.get("HX-Request") == "true"


def _action_response(
    request: Request, back: str, message: str, level: str = "success",
    job_id: int | None = None,
) -> Response:
    """Use one result pattern for enhanced and plain POST forms."""
    if _is_htmx(request):
        return _toast(message, level, job_id)
    return _toast_response(back, message, level, job_id)


def _verified_duplicate(source: Path, destination: Path) -> tuple[bool, str]:
    """Compare bytes under locks and reject files changed during verification."""
    try:
        before_source, before_destination = source.stat(), destination.stat()
        if before_source.st_size != before_destination.st_size:
            return False, "incoming and destination sizes differ"
        source_hash, destination_hash = hashlib.sha256(), hashlib.sha256()
        with source.open("rb") as left, destination.open("rb") as right:
            while True:
                a, b = left.read(1 << 20), right.read(1 << 20)
                if a != b:
                    return False, "incoming and destination bytes differ"
                if not a:
                    break
                source_hash.update(a)
                destination_hash.update(b)
        if source_hash.digest() != destination_hash.digest():
            return False, "incoming and destination digests differ"
        after_source, after_destination = source.stat(), destination.stat()
        if (before_source.st_size, before_source.st_mtime_ns, before_source.st_ino) != (
            after_source.st_size, after_source.st_mtime_ns, after_source.st_ino
        ) or (before_destination.st_size, before_destination.st_mtime_ns, before_destination.st_ino) != (
            after_destination.st_size, after_destination.st_mtime_ns, after_destination.st_ino
        ):
            return False, "a file changed during duplicate verification"
        return True, ""
    except OSError:
        return False, "could not read both files to prove they are duplicates"


def _hx_remove(message: str, level: str = "success", extra: dict | None = None) -> Response:
    """Empty 200 that lets htmx swap a review card out of the DOM
    (``hx-swap=outerHTML``) while firing a ``showToast`` — plus any extra
    HX-Trigger events (e.g. the bulk ``reviewApplied`` id list). This is the
    no-reload apply/skip/manual-apply success response; the card disappears and
    the page never navigates."""
    trigger: dict[str, Any] = {"showToast": {"message": message, "level": level}}
    if extra:
        trigger.update(extra)
    return Response(
        status_code=200,
        content="",
        media_type="text/html",
        headers={"HX-Trigger": json.dumps(trigger)},
    )

logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)

# docs_url/redoc_url/openapi_url disabled so FastAPI's built-in Swagger UI does
# not shadow our custom user-manual route at GET /docs (see docs() below).
# Auth-guarded equivalents are served at /api-docs and /openapi.json instead.
app = FastAPI(title="dragontag", version=__version__, docs_url=None, redoc_url=None, openapi_url=None)
_allowed_hosts = [host.strip() for host in env().allowed_hosts.split(",") if host.strip()]
# Docker bridges and reverse proxies commonly supply an IP/container Host that
# cannot be predicted from inside the image. The deployment variable remains
# an explicit allowlist when the operator knows the public host.
app.add_middleware(TrustedHostMiddleware, allowed_hosts=_allowed_hosts or ["*"])


class _RestoreRequestGate:
    """Drain in-flight HTTP handlers before restore replaces shared state."""

    def __init__(self) -> None:
        self._condition = asyncio.Condition()
        self._active_requests = 0
        self._waiting_restores = 0
        self._restoring = False

    async def enter_request(self) -> None:
        async with self._condition:
            await self._condition.wait_for(
                lambda: not self._restoring and self._waiting_restores == 0
            )
            self._active_requests += 1

    async def exit_request(self) -> None:
        async with self._condition:
            self._active_requests -= 1
            self._condition.notify_all()

    async def enter_restore(self) -> None:
        async with self._condition:
            self._waiting_restores += 1
            try:
                await self._condition.wait_for(
                    lambda: not self._restoring and self._active_requests == 0
                )
                self._restoring = True
            finally:
                self._waiting_restores -= 1
                self._condition.notify_all()

    async def exit_restore(self) -> None:
        async with self._condition:
            self._restoring = False
            self._condition.notify_all()


_restore_request_gate = _RestoreRequestGate()


# Gate all HTTP handlers: restore replaces the database and settings singleton,
# so reads and synchronous mutations must finish before the swap.
@app.middleware("http")
async def _gate_restore_requests(request: Request, call_next):
    is_restore = request.method == "POST" and request.url.path == "/backup/restore"
    if is_restore:
        return await call_next(request)
    await _restore_request_gate.enter_request()
    try:
        return await call_next(request)
    finally:
        await asyncio.shield(_restore_request_gate.exit_request())

# Cookie-signing secret comes from the session-secret Docker secret. The
# middleware itself implements signed but unencrypted cookies — fine for
# storing only the username; never put sensitive data in the session.
app.add_middleware(
    SessionMiddleware,
    secret_key=env().resolve_session_secret(),
    https_only=env().session_cookie_secure,
    max_age=86400 * 7,  # 7-day cookie lifetime
    same_site="lax",
)


@app.middleware("http")
async def _web_hardening(request: Request, call_next):
    """Apply low-cost local deployment protections without proxy guesswork."""
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > env().max_request_bytes:
        return JSONResponse({"detail": "request exceeds configured size limit"}, status_code=413)
    trusted = {v.strip() for v in env().trusted_proxy_ips.split(",") if v.strip()}
    if trusted and request.client and request.client.host in trusted:
        proto = request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip()
        if proto in {"http", "https"}:
            request.scope["scheme"] = proto
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data:; font-src 'self'; "
        # Alpine evaluates its declarative x-* expressions at runtime.  Keep
        # this narrowly scoped exception until the vendored CSP Alpine build
        # can replace the expression-driven templates.
        "script-src 'self' 'unsafe-inline' 'unsafe-eval'; style-src 'self' 'unsafe-inline'; "
        "connect-src 'self'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'",
    )
    return response

# Static dir is created on first import so the StaticFiles mount doesn't
# error on a fresh checkout (we don't ship any static assets yet).
_static_dir = Path(__file__).parent / "web" / "static"
app.mount("/static", StaticFiles(directory=str(_static_dir)), name="static")

templates = Jinja2Templates(directory=str(Path(__file__).parent / "web" / "templates"))
templates.env.globals["format_local"] = _format_local
templates.env.globals["describe_cron"] = scheduler.describe_cron


def _startup() -> None:
    """Initialize config + DB, start worker, resume in-flight jobs, start watcher."""
    log.info(r"""
 ____    ____    ______  ____    _____   __  __  ______  ______  ____
/\  _`\ /\  _`\ /\  _  \/\  _`\ /\  __`\/\ \/\ \/\__  _\/\  _  \/\  _`\
\ \ \/\ \ \ \L\ \ \ \L\ \ \ \L\_\ \ \/\ \ \ `\\ \/_/\ \/\ \ \L\ \ \ \L\_\
 \ \ \ \ \ \ ,  /\ \  __ \ \ \L_L\ \ \ \ \ \ , ` \ \ \ \ \ \  __ \ \ \L_L
  \ \ \_\ \ \ \\ \\ \ \/\ \ \ \/, \ \ \_\ \ \ \`\ \ \ \ \ \ \ \/\ \ \ \/, \
   \ \____/\ \_\ \_\ \_\ \_\ \____/\ \_____\ \_\ \_\ \ \_\ \ \_\ \_\ \____/
    \/___/  \/_/\/ /\/_/\/_/\/___/  \/_____/\/_/\/_/  \/_/  \/_/\/_/\/___/
                                                        starting up...""")
    store()                       # ensure /config and SQLite are ready
    # Crash/restart cleanup belongs to startup, not a GET render path: remove
    # only local unresolved drafts whose review job no longer exists.
    from .review_state import prune_stale_review_state
    with session() as s:
        stale_drafts, stale_contributions = prune_stale_review_state(s)
        if stale_drafts or stale_contributions:
            s.commit()
            log.info(
                "pruned %d stale review draft(s) and %d preflight contribution(s)",
                stale_drafts,
                stale_contributions,
            )
    logsetup.apply(settings().log_verbosity)
    from .tagging.writers._atomic import cleanup_orphaned_temp_files
    removed = cleanup_orphaned_temp_files(env().library_path)
    if removed:
        log.warning("swept %d orphaned .dgtag-* temp file(s) from library", removed)
    pipeline.resubmit_pending()   # finish anything that was mid-flight at last shutdown
    pipeline.start_worker()
    if settings().watcher_enabled:
        watcher.start()
    scheduler.start()


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    _startup()
    try:
        yield
    finally:
        scheduler.stop()
        watcher.stop()
        tasks.stop_all()
        pipeline.stop_worker()


app.router.lifespan_context = _lifespan


@app.get("/health/live")
def health_live():
    return JSONResponse({"status": "alive"})


@app.get("/health")
@app.get("/health/ready")
def health():
    """Readiness checks are bounded and never write to mounted user storage."""
    checks: dict[str, dict[str, str]] = {}
    try:
        with session() as s:
            s.exec(text("SELECT 1")).one()
        checks["database"] = {"status": "ok"}
    except Exception:
        checks["database"] = {"status": "unavailable"}
    for name, path in (("library", env().library_path), ("drop", env().drop_path)):
        try:
            if not path.is_dir() or not os.access(path, os.R_OK | os.W_OK | os.X_OK):
                raise OSError("mount unavailable")
            with os.scandir(path):
                pass
            checks[name] = {"status": "ok"}
        except OSError:
            checks[name] = {"status": "unavailable"}
    ready = all(value["status"] == "ok" for value in checks.values())
    return JSONResponse({"status": "ok" if ready else "unavailable", "checks": checks}, status_code=200 if ready else 503)


def require_auth(request: Request) -> None:
    """FastAPI dependency: redirect unauthenticated users to /login (or /setup on first boot).

    Raising HTTPException with a 303 + Location header is the FastAPI-idiomatic
    way to do a "stop processing this handler" redirect from a dependency.
    """
    if env().resolve_password() is None:
        raise HTTPException(status_code=303, headers={"Location": "/setup"})
    if not auth.is_authenticated(request):
        raise HTTPException(status_code=303, headers={"Location": "/login"})


@app.get("/openapi.json", include_in_schema=False)
def openapi_json(request: Request, _: None = Depends(require_auth)):
    """Auth-guarded OpenAPI schema (the unauthenticated default is disabled)."""
    return JSONResponse(app.openapi())


@app.get("/api-docs", include_in_schema=False)
def api_docs(request: Request, _: None = Depends(require_auth)):
    """Swagger UI, served separately so the user manual keeps GET /docs."""
    return get_swagger_ui_html(openapi_url="/openapi.json", title="dragontag API")


def _progress_payload(active: Job | None, queued: int) -> dict[str, Any]:
    """Serialize the single active job for the shared progress indicator."""
    if active is None:
        # Queued work is intentionally not an active progress indication.  It
        # may be waiting for the single ingest worker, or be intentionally
        # held for manual review, and showing an indeterminate bar for it is
        # both misleading and visually noisy.
        return {"active": False, "label": "", "percent": None, "queued": queued}

    percent = None
    current = active.progress_current
    total = active.progress_total
    label = (active.original_name or "").strip() or active.kind or "Background task"
    if total and total > 0:
        percent = max(0, min(100, round(100 * (current or 0) / total)))
    else:
        label = f"{label} — {active.status.value}"
    return {
        "active": True,
        "label": label,
        "percent": percent,
        "current": current,
        "total": total,
        "item": active.progress_item,
        "queued": queued,
        # Running background tasks (scan/organize/…) can be stopped via
        # POST /jobs/{id}/cancel; pipeline ingest jobs cannot.
        "job_id": active.id,
        "stoppable": active.status == JobStatus.running,
    }


@app.get("/api/progress")
def api_progress(request: Request, _: None = Depends(require_auth)):
    """Lightweight poll target for the universal top-of-page progress bar."""
    with session() as s:
        active = s.exec(
            select(Job)
            .where(Job.status.in_(list(_ACTIVE_JOB_STATUSES)), Job.status != JobStatus.queued)
            .order_by(Job.updated_at.desc())
        ).first()
        queued = s.exec(
            select(func.count(Job.id)).where(Job.status == JobStatus.queued)
        ).one() or 0
    return JSONResponse(_progress_payload(active, queued))


@app.get("/api/cron-describe")
def api_cron_describe(request: Request, _: None = Depends(require_auth), expr: str = ""):
    """Live helper for the Schedule form: cron expression → human description."""
    desc = scheduler.describe_cron(expr.strip())
    return JSONResponse({"valid": desc is not None, "description": desc or ""})


# ---------------------------------------------------------------------------
# Login / logout
# ---------------------------------------------------------------------------


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    if env().resolve_password() is None:
        return RedirectResponse("/setup", status_code=303)
    return templates.TemplateResponse(request, "login.html", {"request": request, "error": None})


@app.post("/login")
def login_submit(request: Request, username: str = Form(...), password: str = Form(...)):
    if env().resolve_password() is None:
        return RedirectResponse("/setup", status_code=303)
    if username == env().username and auth.verify(password):
        auth.login(request, username)
        return RedirectResponse("/", status_code=303)
    # Generic error — don't leak whether the username or password was wrong.
    return templates.TemplateResponse(
        request,
        "login.html",
        {"request": request, "error": "Invalid credentials", "username": username},
        status_code=401,
    )


# ---------------------------------------------------------------------------
# First-run setup wizard
# ---------------------------------------------------------------------------


@app.get("/setup", response_class=HTMLResponse)
def setup_page(request: Request):
    """Show the first-run wizard. Redirects away once a password is configured."""
    if env().resolve_password() is not None:
        return RedirectResponse("/login", status_code=303)
    return templates.TemplateResponse(request, "setup.html", {"request": request, "error": None, "username": env().username})


@app.post("/setup")
def setup_submit(
    request: Request,
    password: str = Form(...),
    password_confirm: str = Form(...),
    acoustid_key: str = Form(default=""),
):
    """Persist the initial password (and optional AcoustID key) then redirect to login.

    Writes to the config volume so the credentials survive container restarts
    without needing Docker secrets pre-configured. Docker-secret paths always
    take priority over these files (see config.py resolve_password).
    """
    if env().resolve_password() is not None:
        return RedirectResponse("/login", status_code=303)

    error = None
    if not password:
        error = "Password cannot be empty."
    elif password != password_confirm:
        error = "Passwords do not match."

    if error:
        return templates.TemplateResponse(
            request,
            "setup.html",
            {"request": request, "error": error, "username": env().username},
            status_code=422,
        )

    config_dir = env().config_path
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "password.hash").write_text(auth.hash_password(password), encoding="utf-8")

    if acoustid_key.strip():
        (config_dir / "acoustid.key").write_text(acoustid_key.strip(), encoding="utf-8")

    return RedirectResponse("/login", status_code=303)


@app.post("/logout")
def logout(request: Request):
    auth.logout(request)
    return RedirectResponse("/login", status_code=303)


# ---------------------------------------------------------------------------
# Dashboard + uploads
# ---------------------------------------------------------------------------




@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request, _: None = Depends(require_auth), page: int = 1):
    page = max(1, page)
    with session() as s:
        total = s.exec(select(func.count(Job.id))).one()
        # Show only 5 recent jobs on the dashboard; the /jobs page shows all.
        recent_jobs = s.exec(
            select(Job).order_by(Job.updated_at.desc()).limit(5)
        ).all()
        # Library stats
        total_tracks = s.exec(select(func.count(Track.id))).one()
        total_albums = s.exec(select(func.count(func.distinct(Track.album)))).one()
        total_artists = s.exec(select(func.count(func.distinct(Track.artist)))).one()
        folders_count = s.exec(select(func.count(LibraryFolder.id))).one()
        review_count = s.exec(select(func.count(Job.id)).where(Job.status == JobStatus.needs_review)).one()
        failed_count = s.exec(select(func.count(Job.id)).where(Job.status == JobStatus.error)).one()
        current_task = s.exec(
            select(Job).where(Job.status.in_([JobStatus.identifying, JobStatus.tagging, JobStatus.moving, JobStatus.running]))
            .order_by(Job.updated_at.desc()).limit(1)
        ).first()
    stats = dashboard_stats()
    return templates.TemplateResponse(request, "dashboard.html", {
        "request": request,
        "jobs": recent_jobs,
        "total_jobs": total,
        "total_tracks": total_tracks,
        "total_albums": total_albums,
        "total_artists": total_artists,
        "folders_count": folders_count,
        "review_count": review_count,
        "failed_count": failed_count,
        "current_task": current_task,
        "stats": stats,
        "dry_run_default": settings().dry_run,
        "active_page": "overview",
    })


@app.get("/jobs/table", response_class=HTMLResponse)
def jobs_table(
    request: Request, _: None = Depends(require_auth),
    page: int = 1, page_size: int = 50,
):
    """HTMX partial: just the table body, polled every 5s by the dashboard."""
    page = max(1, page)
    if page_size not in _LIBRARY_PAGE_SIZES:
        page_size = 50
    with session() as s:
        total = s.exec(select(func.count(Job.id))).one()
        jobs = s.exec(
            select(Job).order_by(Job.updated_at.desc())
            .offset((page - 1) * page_size).limit(page_size)
        ).all()
    total_pages = max(1, (total + page_size - 1) // page_size)
    return templates.TemplateResponse(request, "_jobs_table.html", {
        "request": request, "jobs": jobs, "page": page, "total_pages": total_pages,
        "page_size": page_size, "page_sizes": _LIBRARY_PAGE_SIZES,
    })


@app.get("/import", response_class=HTMLResponse)
def import_page(request: Request, _: None = Depends(require_auth)):
    return templates.TemplateResponse(request, "import.html", {
        "request": request,
        "dry_run_default": settings().dry_run,
        "active_page": "import",
    })


@app.post("/upload")
async def upload(
    request: Request, _: None = Depends(require_auth), files: list[UploadFile] = [],
    return_to: str = Form("/import"),
):
    back = "/" if return_to == "/" else "/import"
    job_ids, errors = await uploads.save_uploads(files)
    n = len(job_ids)
    if not n and not errors:
        return _action_response(request, back, "No files selected.", "error")
    msg = f"Queued {n} file(s)." if n else ""
    if errors:
        msg = (msg + " " if msg else "") + f"Rejected {len(errors)}: {errors[0]}" + (" …" if len(errors) > 1 else "")
    return _action_response(
        request, back, msg, "error" if errors and not n else "success",
        job_ids[0] if job_ids else None,
    )


_QUEUE_PREFS_COOKIE = "queue_prefs"


@app.get("/queue", response_class=HTMLResponse)
def queue_page(
    request: Request,
    _: None = Depends(require_auth),
    page: int = 1,
    page_size: int = 50,
    view: str = "activity",
    job_id: int | None = None,
    reason: str = "all",
    filter: str = "all",
):
    """Activity by default, with the review workbench at ``?view=review``."""
    page = max(1, page)
    if "page_size" not in request.query_params:
        try:
            page_size = int(_prefs_cookie(request, _QUEUE_PREFS_COOKIE).get("page_size", page_size))
        except (TypeError, ValueError):
            pass
    if page_size not in _LIBRARY_PAGE_SIZES:
        page_size = 50
    if view == "review":
        valid_reasons = {r.value for r in ReviewReason}
        reason = reason if reason in valid_reasons else "all"
        where = [Job.status == JobStatus.needs_review]
        if reason != "all":
            where.append(Job.review_reason == ReviewReason(reason))
        with session() as s:
            total = s.exec(select(func.count(Job.id)).where(*where)).one() or 0
            page_rows = s.exec(
                select(Job.id, Job.original_name, Job.source_path, Job.review_reason,
                       Job.updated_at, Job.score, Job.dry_run_override)
                .where(*where).order_by(Job.updated_at.desc(), Job.id.desc())
                .offset((page - 1) * page_size).limit(page_size)
            ).all()
            items = [
                SimpleNamespace(
                    id=row[0], original_name=row[1], source_path=row[2],
                    review_reason=row[3], updated_at=row[4], score=row[5],
                    dry_run_override=row[6],
                ) for row in page_rows
            ]
            page_ids = [item.id for item in items]
            selected_job = s.get(Job, job_id) if job_id else None
            if (
                selected_job
                and (
                    selected_job.status != JobStatus.needs_review
                    or (reason != "all" and selected_job.review_reason != ReviewReason(reason))
                )
            ):
                selected_job = None
            if selected_job:
                payload = dict(selected_job.candidates_json or {})
                payload["items"] = [
                    mbq.normalize_candidate_payload(c) for c in payload.get("items", [])
                ]
                selected_job.candidates_json = payload
            detail_ids = set(page_ids)
            if selected_job:
                detail_ids.add(selected_job.id)
            review_drafts = {
                row.job_id: row.fields_json
                for row in (
                    s.exec(select(ReviewDraft).where(ReviewDraft.job_id.in_(detail_ids))).all()
                    if detail_ids else []
                )
            }
            latest_contributions: dict[int, MusicBrainzContribution] = {}
            if detail_ids:
                contribution_rows = s.exec(
                    select(MusicBrainzContribution)
                    .where(MusicBrainzContribution.job_id.in_(detail_ids))
                    .order_by(MusicBrainzContribution.id.desc())
                ).all()
                for contribution in contribution_rows:
                    latest_contributions.setdefault(contribution.job_id, contribution)
            total_pages = max(1, (total + page_size - 1) // page_size)
            current_ids = [item.id for item in items]
            current_index = current_ids.index(selected_job.id) if selected_job and selected_job.id in current_ids else -1
            reason_counts = {
                value: s.exec(select(func.count(Job.id)).where(
                    Job.status == JobStatus.needs_review, Job.review_reason == ReviewReason(value)
                )).one() or 0
                for value in valid_reasons
            }
        response = templates.TemplateResponse(request, "queue.html", {
            "request": request, "items": items, "selected_job": selected_job,
            "open_job_id": selected_job.id if selected_job else None,
            "review_drafts": review_drafts, "latest_contributions": latest_contributions,
            "page": page, "page_size": page_size, "page_sizes": _LIBRARY_PAGE_SIZES,
            "total": total, "total_pages": total_pages, "reason_filter": reason,
            "reason_counts": reason_counts,
            "previous_job_id": current_ids[current_index - 1] if current_index > 0 else None,
            "next_job_id": current_ids[current_index + 1] if 0 <= current_index < len(current_ids) - 1 else None,
            "separators": settings().separators,
            "release_type_options": ["Album", "Single", "EP", "Compilation", "Soundtrack", "Other"],
            "active_page": "review",
        })
    else:
        status_filter = filter if filter in {"all", "active", "review", "failed", "finished"} else "all"
        filter_conditions = {
            "active": Job.status.in_(list(_ACTIVE_JOB_STATUSES)),
            "review": Job.status == JobStatus.needs_review,
            "failed": Job.status == JobStatus.error,
            "finished": Job.status.in_([JobStatus.done, JobStatus.skipped]),
        }
        with session() as s:
            filter_counts = {
                "all": s.exec(select(func.count(Job.id))).one() or 0,
                "active": s.exec(select(func.count(Job.id)).where(filter_conditions["active"])).one() or 0,
                "review": s.exec(select(func.count(Job.id)).where(filter_conditions["review"])).one() or 0,
                "failed": s.exec(select(func.count(Job.id)).where(filter_conditions["failed"])).one() or 0,
                "finished": s.exec(select(func.count(Job.id)).where(filter_conditions["finished"])).one() or 0,
            }
            condition = filter_conditions.get(status_filter)
            stmt = select(Job)
            if condition is not None:
                stmt = stmt.where(condition)
            total = filter_counts[status_filter]
            jobs = s.exec(stmt.order_by(Job.updated_at.desc(), Job.id.desc())
                          .offset((page - 1) * page_size).limit(page_size)).all()
            pending = filter_counts["active"]
            review_count = filter_counts["review"]
            errors = filter_counts["failed"]
            done_count = s.exec(select(func.count(Job.id)).where(Job.status == JobStatus.done)).one() or 0
        total_pages = max(1, (total + page_size - 1) // page_size)
        response = templates.TemplateResponse(request, "activity.html", {
            "request": request, "jobs": jobs, "page": page, "page_size": page_size,
            "page_sizes": _LIBRARY_PAGE_SIZES, "total": total, "total_pages": total_pages,
            "filter_counts": filter_counts, "status_filter": status_filter,
            "pending_count": pending, "review_count": review_count,
            "error_count": errors, "done_count": done_count,
            "active_page": "activity",
        })
    response.set_cookie(
        _QUEUE_PREFS_COOKIE,
        json.dumps({"page_size": page_size}),
        max_age=60 * 60 * 24 * 365,
        httponly=False,
        samesite="lax",
    )
    return response


@app.get("/jobs", response_class=HTMLResponse)
def jobs_page(
    request: Request, page: int = 1,
    page_size: int | None = None, filter: str = "all",
):
    """Compatibility alias for Activity, retaining supported page controls."""
    values = {"page": max(1, page)}
    if filter != "all":
        values["filter"] = filter
    if page_size is not None:
        values["page_size"] = page_size
    return RedirectResponse("/queue?" + urlencode(values), status_code=308)


@app.post("/jobs/clear-completed")
def jobs_clear_completed(
    request: Request, _: None = Depends(require_auth),
    return_to: str = Form("/queue"),
):
    with session() as s:
        rows = s.exec(select(Job).where(Job.status == JobStatus.done)).all()
        for r in rows:
            from .review_state import cleanup_review_state
            cleanup_review_state(s, r.id)
            s.delete(r)
        s.commit()
    return _toast_response(_safe_queue_return(return_to), f"Cleared {len(rows)} completed job(s).")


@app.post("/jobs/clear-errors")
def jobs_clear_errors(
    request: Request, _: None = Depends(require_auth),
    return_to: str = Form("/queue"),
):
    with session() as s:
        rows = s.exec(select(Job).where(Job.status == JobStatus.error)).all()
        for r in rows:
            from .review_state import cleanup_review_state
            cleanup_review_state(s, r.id)
            s.delete(r)
        s.commit()
    return _toast_response(_safe_queue_return(return_to), f"Cleared {len(rows)} error job(s).")


@app.post("/jobs/clear-all")
def jobs_clear_all(
    request: Request, _: None = Depends(require_auth),
    return_to: str = Form("/queue"),
):
    """Delete every Job row that is not currently in-flight."""
    active = set(_ACTIVE_JOB_STATUSES)
    with session() as s:
        rows = s.exec(select(Job).where(~Job.status.in_(active))).all()
        for r in rows:
            from .review_state import cleanup_review_state
            cleanup_review_state(s, r.id)
            s.delete(r)
        s.commit()
    return _toast_response(_safe_queue_return(return_to), f"Cleared {len(rows)} job(s).")


@app.post("/jobs/clear-selected")
def jobs_clear_selected(
    request: Request,
    _: None = Depends(require_auth),
    job_ids: list[int] = Form(default=[]),
    return_to: str = Form("/queue"),
):
    """Delete specific Job rows chosen via the per-row checkboxes.

    In-flight jobs are skipped (same guard as clear-all) so a running pipeline
    isn't yanked out from under itself. DB rows only — files are never touched.
    """
    active = set(_ACTIVE_JOB_STATUSES)
    deleted = 0
    with session() as s:
        for jid in job_ids:
            r = s.get(Job, jid)
            if r and r.status not in active:
                from .review_state import cleanup_review_state
                cleanup_review_state(s, r.id)
                s.delete(r)
                deleted += 1
        s.commit()
    return _toast_response(_safe_queue_return(return_to), f"Cleared {deleted} job(s).")


@app.post("/jobs/clear-needs-review")
def jobs_clear_needs_review(
    request: Request, _: None = Depends(require_auth),
    return_to: str = Form("/queue?view=review"),
):
    with session() as s:
        rows = s.exec(select(Job).where(Job.status == JobStatus.needs_review)).all()
        for r in rows:
            from .review_state import cleanup_review_state
            cleanup_review_state(s, r.id)
            s.delete(r)
        s.commit()
    return _toast_response(_safe_queue_return(return_to, "/queue?view=review"), f"Cleared {len(rows)} needs-review job(s).")


@app.post("/jobs/cancel-queued")
def jobs_cancel_queued(
    request: Request, _: None = Depends(require_auth),
    return_to: str = Form("/queue"),
):
    with session() as s:
        rows = s.exec(select(Job).where(Job.status == JobStatus.queued)).all()
        for r in rows:
            r.status = JobStatus.skipped
            s.add(r)
        s.commit()
    return _toast_response(_safe_queue_return(return_to), f"Cancelled {len(rows)} queued job(s).")


@app.post("/jobs/{job_id}/cancel")
def job_cancel(
    job_id: int, request: Request, _: None = Depends(require_auth),
    return_to: str = Form("/queue"),
):
    with session() as s:
        job = s.get(Job, job_id)
        if not job:
            raise HTTPException(404)
        if job.status == JobStatus.running:
            # Running background task (scan, organize, …): signal it to stop;
            # the task thread marks the Job skipped at its next check.
            if not tasks.request_cancel(job_id):
                raise HTTPException(400, "task is no longer running")
            return _toast_response(_safe_queue_return(return_to), "Stop requested — the task will halt shortly.")
        if job.status != JobStatus.queued:
            raise HTTPException(400, "only queued jobs and running tasks can be cancelled")
        job.status = JobStatus.skipped
        s.add(job)
        s.commit()
    return _toast_response(_safe_queue_return(return_to), "Queued job cancelled.")


@app.get("/jobs/{job_id}", response_class=HTMLResponse)
def job_detail(job_id: int, request: Request, _: None = Depends(require_auth)):
    with session() as s:
        job = s.get(Job, job_id)
        if not job:
            raise HTTPException(404)
    return templates.TemplateResponse(request, "job_detail.html", {"request": request, "job": job, "active_page": "activity"})


@app.post("/jobs/{job_id}/requeue")
def job_requeue(job_id: int, request: Request, _: None = Depends(require_auth)):
    with session() as s:
        job = s.get(Job, job_id)
        if not job:
            raise HTTPException(404)
        if job.status not in (JobStatus.done, JobStatus.error, JobStatus.skipped):
            raise HTTPException(400, "only done/error/skipped jobs can be requeued")
        if job.kind != "ingest":
            raise HTTPException(400, "background tasks cannot be requeued; re-run them from their page")
        job.status = JobStatus.queued
        job.error = None
        job.log = ""
        s.add(job)
        s.commit()
    pipeline.submit(job_id)
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


@app.get("/jobs/{job_id}/log", response_class=HTMLResponse)
def job_log(job_id: int, request: Request, _: None = Depends(require_auth)):
    with session() as s:
        job = s.get(Job, job_id)
        if not job:
            raise HTTPException(404)
    # html.escape: this response is built outside Jinja, so nothing else
    # escapes it — log lines embed MB-sourced metadata and tracebacks, which
    # must never be interpreted as markup.
    import html as _html
    text = _html.escape(job.log or "(no log yet)")
    progress = ""
    if job.progress_item or job.progress_current is not None:
        label = _html.escape(job.progress_item or "")
        count = (
            f"{job.progress_current}/{job.progress_total} · "
            if job.progress_current is not None and job.progress_total is not None
            else f"Processed {job.progress_current} · "
            if job.progress_current is not None
            else ""
        )
        progress = (
            f'<p class="px-2 pt-2 text-xs text-[#cfcfcf]">'
            f'{_html.escape(count)}{label}</p>'
        )
    error = (
        f'<pre class="text-xs text-[#ffb4b4] whitespace-pre-wrap p-2 m-0">'
        f'{_html.escape(job.error)}</pre>'
        if job.error else ""
    )
    status = _html.escape(job.status.value.replace("_", " "))
    state = (
        f'<p class="px-2 pt-2 text-xs text-[#8a8a8a]">Status: {status}</p>'
    )
    active = job.status in _ACTIVE_JOB_STATUSES
    poll_attrs = ""
    if active:
        if request.query_params.get("source") == "activity":
            trigger = (
                f"every 2s [document.getElementById('log-details-{job.id}').open]"
            )
        else:
            trigger = "every 2s"
        poll_attrs = (
            f' hx-get="/jobs/{job.id}/log'
            f'{"?source=activity" if request.query_params.get("source") == "activity" else ""}"'
            f' hx-trigger="{_html.escape(trigger, quote=True)}" hx-swap="outerHTML"'
        )
    return HTMLResponse(
        f'<div id="job-log-fragment-{job.id}"{poll_attrs} '
        f'data-job-status="{job.status.value}">'
        f'{state}'
        f'{progress}'
        f'<pre class="text-xs text-[#8a8a8a] whitespace-pre-wrap p-2 m-0">{text}</pre>'
        f'{error}</div>'
    )


# ---------------------------------------------------------------------------
# Review queue
# ---------------------------------------------------------------------------


@app.get("/review", response_class=HTMLResponse)
def review(request: Request):
    """Legacy URL for the Review workbench."""
    query = urlencode({
        key: value for key, value in request.query_params.items()
        if key in {"page", "page_size", "job_id", "reason"}
    })
    target = _safe_queue_return(
        "/queue?view=review" + ("&" + query if query else ""),
        "/queue?view=review",
    )
    return RedirectResponse(target, status_code=308)


def _apply_review_match(
    job_id: int,
    rec: str,
    rel: str,
    cover_release_id: str,
    *,
    cover_bytes: bytes | None = None,
    cover_mime: str | None = None,
    release_type_override: str = "",
):
    """Build a background step that applies one chosen review match.

    Mirrors the single-apply path (``review_apply``): assemble tags for the
    chosen recording/release, optionally swap in a user-selected cover, then
    run the shared commit pipeline. Skips silently if the job already left the
    review state (e.g. applied by a concurrent action).

    ``cover_bytes`` (a request-scoped upload read before backgrounding) wins
    over ``cover_release_id``. Routes resolve ``cover_release_id`` to the
    newly selected tagging release unless the user explicitly chose another
    release's thumbnail, so stale browser defaults cannot retain the old
    candidate's artwork. Both are optional and fall back to the pipeline's
    own CAA fetch + local-cover fallback."""
    def step(ctx) -> None:
        with session() as s:
            job = s.get(Job, job_id)
            if not job or job.status != JobStatus.needs_review:
                return
            ctx.phase(
                "Assembling the selected MusicBrainz match",
                item=f"job {job_id} · release {rel}",
            )
            pinned = (job.candidates_json or {}).get("pinned") or {}
            if (
                pinned.get("release_id") == rel
                and pinned.get("recording_id") == rec
                and pinned.get("release_track_id")
            ):
                tags = mbq.assemble_tags(
                    release_id=rel,
                    recording_id=rec,
                    release_track_id=pinned["release_track_id"],
                )
            else:
                tags = mbq.assemble_tags(release_id=rel, recording_id=rec)
            if release_type_override:
                tags.release_type = release_type_override
            # Same schema guarantees as the auto-apply path (formatting,
            # RELEASETYPE inference, RELEASESTATUS default) — calling
            # _commit_tag_path directly would otherwise skip them.
            from .ingest.pipeline import prepare_tags
            prepare_tags(job, tags)
            if cover_bytes:
                tags.cover_bytes = cover_bytes
                tags.cover_mime = cover_mime or "image/jpeg"
            elif cover_release_id:
                from .tagging.coverart import fetch_for_release
                try:
                    ctx.phase("Fetching the selected cover art", item=f"release {cover_release_id}")
                    cover = fetch_for_release(cover_release_id)
                    if cover:
                        tags.cover_bytes = cover.data
                        tags.cover_mime = cover.mime
                except Exception:
                    pass  # fall back to the normal CAA fetch in _commit_tag_path
            from .ingest.pipeline import _commit_tag_path
            ctx.phase(
                "Writing tags, fetching artwork and lyrics, and moving into the library",
                item=Path(job.source_path).name,
            )
            _commit_tag_path(s, job, Path(job.source_path), tags, score=job.score or 1.0)
        ctx.log(f"applied job {job_id}")
    return step


def _manual_tags(fields: dict[str, Any]):
    """Build canonical manual ``TrackTags`` for preflight and background use."""
    from .tagging.schema import TrackTags

    seps = settings().separators
    artists: list[str] = [a for a in (fields.get("artists") or []) if a]
    album_artists: list[str] = [a for a in (fields.get("album_artists") or []) if a] or artists
    artist_display = seps.ARTIST.join(artists) if artists else None
    album_artist_display = seps.album_artist.join(album_artists) if album_artists else None
    genres_val = fields.get("genres") or []
    if isinstance(genres_val, str):
        genres_val = [g.strip() for g in genres_val.split(",") if g.strip()]
    return TrackTags(
        title=fields.get("title") or None,
        artist_display=artist_display,
        artists=artists,
        album=fields.get("album") or None,
        album_artist_display=album_artist_display,
        album_artists=album_artists,
        track=fields.get("track"),
        track_total=fields.get("track_total"),
        disc=fields.get("disc"),
        disc_total=fields.get("disc_total"),
        date=fields.get("date") or None,
        genres=list(genres_val),
        release_type=fields.get("release_type") or None,
        advisory=fields.get("advisory"),
    )


def _candidate_probe_tags(job: Job, rec: str, rel: str):
    """Build the metadata-only tag probe used by review duplicate preflight."""
    from .tagging.schema import TrackTags

    item = next(
        (
            candidate
            for candidate in (job.candidates_json or {}).get("items", [])
            if candidate.get("recording_id") == rec and candidate.get("release_id") == rel
        ),
        {},
    )
    item = mbq.normalize_candidate_payload(item)
    return TrackTags(
        title=item.get("title"),
        artist_display=item.get("artist"),
        album=item.get("album"),
        mb_track_id=rec,
        mb_album_id=rel,
    )


def _preflight_duplicate(s, job: Job, tags) -> list[str]:
    """Route a first duplicate attempt to review; a second is the override."""
    if job.review_reason == ReviewReason.duplicate_detected:
        return []
    from .library.paths import DestinationUnresolved

    try:
        library_root = pipeline._job_library_root(s, job)
    except DestinationUnresolved:
        return []  # Shared apply records the unavailable destination in Review.
    paths = pipeline.find_library_duplicate_paths(
        Path(job.source_path), tags, library_root=library_root,
    )
    if paths:
        pipeline.route_duplicate_to_review(s, job, tags, paths, score=job.score or 1.0)
    return paths


def _apply_manual_match(job_id: int, fields: dict[str, Any]):
    """Build a background step that applies hand-entered tags to a review job.

    Reuses the pipeline's ``prepare_tags`` + ``_commit_tag_path`` (so cover art,
    the local-cover fallback, lyrics and the library move all run exactly as for
    an MB match) — the only difference is the ``TrackTags`` come from the user's
    manual fields instead of MusicBrainz.

    ``fields['artists']`` and ``fields['album_artists']`` are lists (one entry
    per manual row); ``artist_display`` / ``album_artist_display`` are joined
    using the configured per-tag separator (``settings().separators.ARTIST`` /
    ``.album_artist``, default ``//``) so multi-value tags land natively while
    the flat display fallback still reads correctly in single-value players."""
    def step(ctx) -> None:
        with session() as s:
            job = s.get(Job, job_id)
            if not job or job.status != JobStatus.needs_review:
                return
            ctx.phase("Preparing manually entered tags", item=f"job {job_id}")
            tags = _manual_tags(fields)
            from .ingest.pipeline import prepare_tags, _commit_tag_path
            prepare_tags(job, tags)
            ctx.phase(
                "Writing tags, fetching artwork and lyrics, and moving into the library",
                item=Path(job.source_path).name,
            )
            _commit_tag_path(s, job, Path(job.source_path), tags, score=job.score or 1.0)
        ctx.log(f"manual-tagged job {job_id}")
    return step


@app.post("/review/{job_id}/draft")
async def review_draft_save(
    job_id: int,
    request: Request,
    _: None = Depends(require_auth),
):
    """Debounced server-side autosave for manual review metadata."""
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        payload = await request.json()
        fields = payload.get("fields", payload) if isinstance(payload, dict) else {}
    else:
        form = await request.form()
        fields = dict(form)
        fields["artist"] = list(form.getlist("artist"))
        fields["album_artist"] = list(form.getlist("album_artist"))
    with session() as s:
        job = s.get(Job, job_id)
        if not job:
            raise HTTPException(404)
        from .review_state import save_review_draft
        try:
            draft = save_review_draft(s, job, fields)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        s.commit()
        saved_at = draft.updated_at.isoformat()
    return JSONResponse({"ok": True, "saved_at": saved_at})


@app.post("/review/{job_id}/reset")
def review_reset(job_id: int, request: Request, _: None = Depends(require_auth)):
    """Explicitly discard manual and unresolved contribution drafts."""
    with session() as s:
        job = s.get(Job, job_id)
        if not job:
            raise HTTPException(404)
        from .review_state import cleanup_review_state
        cleanup_review_state(s, job_id)
        s.commit()
    return _toast_response("/queue", "Discarded saved manual and contribution drafts.")


def _contribution_allowed(job: Job) -> bool:
    return (
        job.status == JobStatus.needs_review
        and job.review_reason in {ReviewReason.no_match, ReviewReason.album_mismatch}
    )


def _default_contribution_snapshot(job: Job, mode: str, draft: ReviewDraft | None) -> dict[str, Any]:
    stored = dict(job.chosen_tags_json or {})
    manual = dict(draft.fields_json or {}) if draft else {}

    def first(*values, default=""):
        for value in values:
            if value not in (None, "", []):
                return value
        return default

    title = str(first(manual.get("title"), stored.get("title"), Path(job.original_name).stem))
    artists = first(manual.get("artist"), stored.get("artists"), default=[])
    if not isinstance(artists, list):
        artists = [artists]
    artists = [str(value) for value in artists if str(value).strip()] or ["Unknown artist"]
    artist_rows = [{"name": value} for value in artists]
    provenance = f"Local audio file: {job.original_name}. Verify against a reliable source before submitting."
    edit_note = "Prepared from local file metadata with dragontag; metadata and source reviewed before submission."
    if mode == "standalone":
        return {
            "title": title,
            "artists": artist_rows,
            "duration_ms": None,
            "disambiguation": "",
            "isrc": "",
            "source": provenance,
            "edit_note": edit_note,
        }
    album = str(first(manual.get("album"), stored.get("album"), title))
    album_artists = first(manual.get("album_artist"), stored.get("album_artists"), artists)
    if not isinstance(album_artists, list):
        album_artists = [album_artists]
    release_artists = [{"name": str(value)} for value in album_artists if str(value).strip()] or artist_rows
    try:
        track_position = int(first(manual.get("track_num"), stored.get("track"), default=1))
    except (TypeError, ValueError):
        track_position = 1
    try:
        medium_position = int(first(manual.get("disc_num"), stored.get("disc"), default=1))
    except (TypeError, ValueError):
        medium_position = 1
    return {
        "medium_total": 1,
        "release": {
            "title": album,
            "artists": release_artists,
            "release_group": {"title": album, "mbid": stored.get("mb_release_group_id") or ""},
            "date": str(first(manual.get("date"), stored.get("date"))),
            "country": str(stored.get("release_country") or ""),
            "type": str(first(manual.get("release_type"), stored.get("release_type"), default="Album")),
            "status": str(stored.get("release_status") or "Official"),
            "labels": [],
            "barcode": str(stored.get("barcode") or ""),
        },
        "media": [{
            "position": medium_position,
            "format": str(stored.get("media") or "Digital Media"),
            "track_total": 1,
            "tracks": [{
                "position": track_position,
                "title": title,
                "artists": artist_rows,
                "duration_ms": None,
                "recording_mbid": "",
            }],
        }],
        "provenance": provenance,
        "edit_note": edit_note,
    }


def _get_contribution(s, contribution_id: int, job_id: int) -> MusicBrainzContribution:
    contribution = s.get(MusicBrainzContribution, contribution_id)
    if not contribution or contribution.job_id != job_id:
        raise HTTPException(404)
    return contribution


@app.get("/musicbrainz/contributions", response_class=HTMLResponse)
def musicbrainz_contribution_history(
    request: Request,
    _: None = Depends(require_auth),
):
    """Read-only audit history, including outcomes whose Job row was cleared."""
    with session() as s:
        rows = s.exec(
            select(MusicBrainzContribution)
            .order_by(MusicBrainzContribution.updated_at.desc())
            .limit(500)
        ).all()
    return templates.TemplateResponse(request, "musicbrainz_contribution_history.html", {
        "request": request,
        "contributions": rows,
        "active_page": "review",
    })


@app.get("/musicbrainz/contributions/{contribution_id}", response_class=HTMLResponse)
def musicbrainz_contribution_audit(
    contribution_id: int,
    request: Request,
    _: None = Depends(require_auth),
):
    """Read-only detail for one retained contribution outcome."""
    with session() as s:
        contribution = s.get(MusicBrainzContribution, contribution_id)
        if not contribution:
            raise HTTPException(404)
    return templates.TemplateResponse(request, "musicbrainz_contribution_audit.html", {
        "request": request,
        "contribution": contribution,
        "active_page": "review",
    })


@app.get("/review/{job_id}/contribute", response_class=HTMLResponse)
def musicbrainz_contribution_page(
    job_id: int,
    request: Request,
    _: None = Depends(require_auth),
    mode: str = "release",
    contribution_id: int = 0,
):
    from .contribute import musicbrainz as mbc
    if mode not in {"release", "standalone"}:
        raise HTTPException(400, "invalid contribution mode")
    with session() as s:
        job = s.get(Job, job_id)
        if not job:
            raise HTTPException(404)
        if not _contribution_allowed(job):
            raise HTTPException(409, "MusicBrainz contribution is only available for no-match or album-mismatch review items")
        draft = s.get(ReviewDraft, job_id)
        contribution = None
        if contribution_id:
            contribution = _get_contribution(s, contribution_id, job_id)
        if contribution is None:
            contribution = s.exec(
                select(MusicBrainzContribution)
                .where(
                    MusicBrainzContribution.job_id == job_id,
                    MusicBrainzContribution.mode == mode,
                )
                .order_by(MusicBrainzContribution.id.desc())
            ).first()
        snapshot = (
            contribution.draft_snapshot_json
            if contribution and contribution.draft_snapshot_json
            else _default_contribution_snapshot(job, mode, draft)
        )
    return templates.TemplateResponse(request, "musicbrainz_contribution.html", {
        "request": request,
        "job": job,
        "mode": mode,
        "contribution": contribution,
        "draft_json": json.dumps(snapshot, indent=2, ensure_ascii=False),
        "decision_keys": mbc.plausible_decision_keys(
            contribution.duplicate_results_json if contribution else {}
        ),
        **_review_context(request),
        "active_page": "review",
    })


@app.post("/review/{job_id}/contribution/preflight")
def musicbrainz_contribution_preflight(
    job_id: int,
    request: Request,
    _: None = Depends(require_auth),
    mode: str = Form(...),
    draft_json: str = Form(...),
    contribution_id: int = Form(default=0),
):
    from .contribute import musicbrainz as mbc
    try:
        raw = json.loads(draft_json)
        snapshot = mbc.validate_draft(mode, raw)
    except (json.JSONDecodeError, mbc.ContributionValidationError) as exc:
        return _toast_response(
            _contribution_page_url(request, job_id, mode, contribution_id),
            f"Draft error: {exc}", "error"
        )
    with session() as s:
        job = s.get(Job, job_id)
        if not job:
            raise HTTPException(404)
        if not _contribution_allowed(job):
            raise HTTPException(409, "job is not eligible for contribution")
        contribution = (
            _get_contribution(s, contribution_id, job_id) if contribution_id else None
        )
        if contribution and contribution.status not in {"draft", "preflight", "preflight_error", "preflight_cancelled"}:
            return _toast_response(
                _contribution_page_url(request, job_id, mode, contribution.id),
                "That handoff snapshot is immutable; start a new draft to change it.",
                "error",
            )
        if contribution is None:
            contribution = MusicBrainzContribution(job_id=job_id, mode=mode)
        contribution.mode = mode
        contribution.status = "preflight"
        contribution.draft_snapshot_json = snapshot
        contribution.duplicate_results_json = {}
        contribution.decisions_json = {}
        contribution.warnings_json = []
        contribution.updated_at = now_utc()
        s.add(contribution)
        s.commit()
        s.refresh(contribution)
        contribution_id = contribution.id

    def run(ctx):
        try:
            ctx.phase(
                "Checking MusicBrainz for duplicate entities",
                item=f"{mode} contribution {contribution_id}",
            )
            results = mbc.search_duplicates(snapshot, mode, ctx=ctx)
            with session() as s:
                row = _get_contribution(s, contribution_id, job_id)
                row.duplicate_results_json = results
                row.status = "draft"
                row.updated_at = now_utc()
                row.log = (row.log or "") + "Duplicate preflight completed.\n"
                s.add(row)
                s.commit()
            return "duplicate preflight complete"
        except tasks.TaskCancelled:
            with session() as s:
                row = _get_contribution(s, contribution_id, job_id)
                row.status = "preflight_cancelled"
                row.updated_at = now_utc()
                row.log = (row.log or "") + "Duplicate preflight cancelled.\n"
                s.add(row)
                s.commit()
            raise
        except Exception as exc:
            with session() as s:
                row = _get_contribution(s, contribution_id, job_id)
                row.status = "preflight_error"
                row.warnings_json = list(row.warnings_json or []) + [str(exc)]
                row.updated_at = now_utc()
                s.add(row)
                s.commit()
            raise

    task_id = tasks.run_task("mb_preflight", f"MusicBrainz preflight (job {job_id})", run)
    with session() as s:
        row = _get_contribution(s, contribution_id, job_id)
        row.task_id = task_id
        row.task_ids_json = list(row.task_ids_json or []) + [task_id]
        s.add(row)
        s.commit()
    return _toast_response(
        _contribution_page_url(request, job_id, mode, contribution_id),
        "Duplicate preflight started; refresh this page when the tracked task finishes.",
        job_id=task_id,
    )


@app.post("/review/{job_id}/contribution/{contribution_id}/handoff", response_class=HTMLResponse)
def musicbrainz_contribution_handoff(
    job_id: int,
    contribution_id: int,
    request: Request,
    _: None = Depends(require_auth),
    decisions_json: str = Form(default="{}"),
):
    from .contribute import musicbrainz as mbc
    with session() as s:
        job = s.get(Job, job_id)
        if not job or not _contribution_allowed(job):
            raise HTTPException(409, "job is not eligible for contribution")
        contribution = _get_contribution(s, contribution_id, job_id)
        if contribution.status != "draft":
            raise HTTPException(409, "duplicate preflight must finish before handoff")
        try:
            decisions_raw = json.loads(decisions_json or "{}")
            decisions = mbc.validate_decisions(
                contribution.duplicate_results_json, decisions_raw
            )
        except (json.JSONDecodeError, mbc.ContributionValidationError) as exc:
            return _toast_response(
                _contribution_page_url(request, job_id, contribution.mode, contribution.id),
                f"Duplicate decisions required: {exc}",
                "error",
            )
        callback = (
            str(request.base_url).rstrip("/")
            + f"/musicbrainz/return?job_id={job_id}&contribution_id={contribution_id}"
        )
        review_context = _review_context(request)
        callback += "&" + urlencode({
            "page": review_context["return_page"],
            "page_size": review_context["return_page_size"],
            **({"reason": review_context["return_reason"]} if review_context["return_reason"] else {}),
        })
        if contribution.mode == "release":
            reused_entity = mbc.reused_id(
                decisions, "releases", contribution.draft_snapshot_json["release"]["title"]
            )
        else:
            reused_entity = mbc.reused_id(
                decisions, "recordings", contribution.draft_snapshot_json["title"]
            )
        if reused_entity:
            contribution.decisions_json = decisions
            contribution.returned_mbids_json = {
                "release": reused_entity if contribution.mode == "release" else "",
                "recording": reused_entity if contribution.mode == "standalone" else "",
            }
            contribution.status = "submitted"
            contribution.handed_off_at = now_utc()
            contribution.updated_at = now_utc()
            contribution.log = (contribution.log or "") + "Existing MusicBrainz entity selected for reuse.\n"
            mode = contribution.mode
            s.add(contribution)
            s.commit()
            return _toast_response(
                _contribution_page_url(request, job_id, mode, contribution_id),
                "Existing MusicBrainz entity selected. Refresh it before local apply.",
            )
        if contribution.mode == "release":
            seed_payload = mbc.build_release_seed_payload(
                contribution.draft_snapshot_json, decisions, callback
            )
        else:
            seed_payload = mbc.build_standalone_seed_payload(
                contribution.draft_snapshot_json, decisions
            )
        contribution.decisions_json = decisions
        contribution.seed_payload_json = seed_payload
        contribution.status = "handoff"
        contribution.handed_off_at = now_utc()
        contribution.updated_at = now_utc()
        contribution.log = (contribution.log or "") + "Official editor handoff prepared.\n"
        s.add(contribution)
        s.commit()
        s.refresh(job)
        s.refresh(contribution)
        mode = contribution.mode
    seed_fields = [
        (name, value)
        for name, values in seed_payload.items()
        for value in (values if isinstance(values, list) else [values])
    ]
    response = templates.TemplateResponse(request, "musicbrainz_handoff.html", {
        "request": request,
        "job": job,
        "contribution": contribution,
        "mode": mode,
        "editor_url": mbc.editor_url(mode),
        "seed_fields": seed_fields,
        **_review_context(request),
        "active_page": "review",
    })
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' data:; font-src 'self'; "
        "script-src 'self' 'unsafe-inline' 'unsafe-eval'; style-src 'self' 'unsafe-inline'; "
        "connect-src 'self'; base-uri 'self'; "
        "form-action 'self' https://musicbrainz.org; frame-ancestors 'none'"
    )
    return response


@app.get("/musicbrainz/return", response_class=HTMLResponse)
def musicbrainz_return(
    request: Request,
    _: None = Depends(require_auth),
    job_id: int = 0,
    contribution_id: int = 0,
    release_mbid: str = "",
):
    """Non-mutating return page; recording the MBID always requires POST."""
    with session() as s:
        contribution = _get_contribution(s, contribution_id, job_id)
        job = s.get(Job, job_id)
        if not job:
            raise HTTPException(404)
    return templates.TemplateResponse(request, "musicbrainz_return.html", {
        "request": request,
        "job": job,
        "contribution": contribution,
        "release_mbid": release_mbid,
        **_review_context(request),
        "active_page": "review",
    })


@app.post("/review/{job_id}/contribution/{contribution_id}/result")
def musicbrainz_contribution_result(
    job_id: int,
    contribution_id: int,
    request: Request,
    _: None = Depends(require_auth),
    release_mbid: str = Form(default=""),
    recording_mbid: str = Form(default=""),
    release_url: str = Form(default=""),
    recording_url: str = Form(default=""),
):
    from .contribute import musicbrainz as mbc
    return_mode = request.query_params.get("mode", "release")
    if return_mode not in {"release", "standalone"}:
        return_mode = "release"
    release_mbid = release_mbid.strip()
    recording_mbid = recording_mbid.strip()
    if release_mbid and not mbc.valid_mbid(release_mbid):
        return _toast_response(
            _contribution_page_url(request, job_id, return_mode, contribution_id),
            "Release MBID is invalid.", "error"
        )
    if recording_mbid and not mbc.valid_mbid(recording_mbid):
        return _toast_response(
            _contribution_page_url(request, job_id, return_mode, contribution_id),
            "Recording MBID is invalid.", "error"
        )
    with session() as s:
        contribution = _get_contribution(s, contribution_id, job_id)
        if contribution.mode == "release" and not release_mbid:
            return _toast_response(
                _contribution_page_url(request, job_id, "release", contribution_id),
                "A release MBID is required.", "error"
            )
        if contribution.mode == "standalone" and not recording_mbid:
            return _toast_response(
                _contribution_page_url(request, job_id, "standalone", contribution_id),
                "A recording MBID is required.", "error"
            )
        contribution.returned_mbids_json = {
            "release": release_mbid,
            "recording": recording_mbid,
        }
        contribution.returned_urls_json = {
            "release": release_url.strip(),
            "recording": recording_url.strip(),
        }
        contribution.status = "submitted"
        contribution.updated_at = now_utc()
        contribution.log = (contribution.log or "") + "User recorded returned MusicBrainz identifiers.\n"
        mode = contribution.mode
        s.add(contribution)
        s.commit()
    return _toast_response(
        _contribution_page_url(request, job_id, mode, contribution_id),
        "Recorded as submitted/pending. Refresh MusicBrainz metadata before local apply.",
    )


@app.post("/review/{job_id}/contribution/{contribution_id}/refresh")
def musicbrainz_contribution_refresh(
    job_id: int,
    contribution_id: int,
    request: Request,
    _: None = Depends(require_auth),
):
    from .contribute import musicbrainz as mbc
    with session() as s:
        contribution = _get_contribution(s, contribution_id, job_id)
        if contribution.status not in {"submitted", "ambiguous", "refresh_error", "refresh_cancelled", "verified"}:
            raise HTTPException(409, "record a returned result before refreshing")
        snapshot = dict(contribution.draft_snapshot_json)
        mbids = dict(contribution.returned_mbids_json)
        mode = contribution.mode
        contribution.status = "refreshing"
        contribution.updated_at = now_utc()
        s.add(contribution)
        s.commit()

    def run(ctx):
        try:
            ctx.check_cancelled()
            ctx.phase(
                f"Refreshing the submitted {mode} in MusicBrainz",
                item=f"contribution {contribution_id}",
            )
            preview = mbc.refresh_result(mode, snapshot, mbids)
            ctx.check_cancelled()
            with session() as s:
                row = _get_contribution(s, contribution_id, job_id)
                row.preview_json = preview
                row.status = preview["state"]
                if preview["state"] == "verified":
                    row.verified_at = now_utc()
                warning = preview.get("warning")
                row.warnings_json = [warning] if warning else []
                row.updated_at = now_utc()
                row.log = (row.log or "") + f"Refresh result: {preview['state']}.\n"
                s.add(row)
                s.commit()
            return preview["state"]
        except tasks.TaskCancelled:
            with session() as s:
                row = _get_contribution(s, contribution_id, job_id)
                row.status = "refresh_cancelled"
                row.updated_at = now_utc()
                row.log = (row.log or "") + "MusicBrainz refresh cancelled.\n"
                s.add(row)
                s.commit()
            raise
        except Exception as exc:
            with session() as s:
                row = _get_contribution(s, contribution_id, job_id)
                row.status = "refresh_error"
                row.warnings_json = list(row.warnings_json or []) + [str(exc)]
                row.updated_at = now_utc()
                s.add(row)
                s.commit()
            raise

    task_id = tasks.run_task("mb_refresh", f"Refresh MusicBrainz result (job {job_id})", run)
    with session() as s:
        row = _get_contribution(s, contribution_id, job_id)
        row.task_id = task_id
        row.task_ids_json = list(row.task_ids_json or []) + [task_id]
        s.add(row)
        s.commit()
    return _toast_response(
        _contribution_page_url(request, job_id, mode, contribution_id),
        "MusicBrainz refresh started; no file will change until you review and confirm.",
        job_id=task_id,
    )


@app.post("/review/{job_id}/contribution/{contribution_id}/apply")
def musicbrainz_contribution_apply(
    job_id: int,
    contribution_id: int,
    request: Request,
    _: None = Depends(require_auth),
):
    with session() as s:
        contribution = _get_contribution(s, contribution_id, job_id)
        job = s.get(Job, job_id)
        if not job or job.status != JobStatus.needs_review:
            raise HTTPException(409, "job is not awaiting review")
        if contribution.status != "verified" or not contribution.preview_json.get("tags"):
            raise HTTPException(409, "verified MusicBrainz metadata is required")
        tags_json = dict(contribution.preview_json["tags"])
        contribution.status = "apply_queued"
        contribution.updated_at = now_utc()
        s.add(contribution)
        s.commit()
        contribution_mode = contribution.mode

    def step(ctx):
        from .tagging.schema import TrackTags
        try:
            ctx.check_cancelled()
            with session() as s:
                row = _get_contribution(s, contribution_id, job_id)
                job = s.get(Job, job_id)
                if not job or job.status != JobStatus.needs_review:
                    return
                ctx.phase("Preparing verified MusicBrainz tags for local apply", item=f"job {job_id}")
                tags = TrackTags(**tags_json)
                from .ingest.pipeline import prepare_tags, _commit_tag_path
                prepare_tags(job, tags)
                ctx.phase(
                    "Writing tags, fetching artwork and lyrics, and moving into the library",
                    item=Path(job.source_path).name,
                )
                _commit_tag_path(s, job, Path(job.source_path), tags, score=1.0)
                if job.status == JobStatus.done:
                    row.status = "applied"
                    row.applied_at = now_utc()
                    row.updated_at = now_utc()
                    row.log = (row.log or "") + "Verified metadata applied locally.\n"
                    from .review_state import cleanup_review_state
                    cleanup_review_state(s, job_id, keep_contribution_id=contribution_id)
                    s.add(row)
                    s.commit()
                else:
                    row.status = "apply_blocked"
                    row.updated_at = now_utc()
                    s.add(row)
                    s.commit()
        except tasks.TaskCancelled:
            with session() as s:
                row = _get_contribution(s, contribution_id, job_id)
                row.status = "verified"
                row.updated_at = now_utc()
                row.log = (row.log or "") + "Local apply cancelled before file mutation.\n"
                s.add(row)
                s.commit()
            raise
        except Exception as exc:
            with session() as s:
                row = _get_contribution(s, contribution_id, job_id)
                row.status = "apply_failed"
                row.warnings_json = list(row.warnings_json or []) + [str(exc)]
                row.updated_at = now_utc()
                s.add(row)
                s.commit()
            raise
        ctx.log(f"applied verified MusicBrainz contribution {contribution_id}")

    task_id = tasks.run_task(
        "mb_contribution_apply", f"Apply MusicBrainz contribution (job {job_id})", step
    )
    with session() as s:
        row = _get_contribution(s, contribution_id, job_id)
        row.task_id = task_id
        row.task_ids_json = list(row.task_ids_json or []) + [task_id]
        s.add(row)
        s.commit()
    return _toast_response(
        _contribution_page_url(request, job_id, contribution_mode, contribution_id),
        "Applying reviewed MusicBrainz metadata in the background.", job_id=task_id
    )


@app.post("/review/bulk-apply")
async def review_bulk_apply(request: Request, _: None = Depends(require_auth)):
    """Apply the user's chosen candidate for each selected review job, as one
    background job so the page returns immediately and the slow (MB-rate-
    limited) work doesn't block the request.

    Per job the chosen recording/release comes from a ``pick_{id}`` field
    ("recording|release", from the candidate radio or a manual MB search),
    falling back to the job's stored top candidate when the user left it
    untouched. ``cover_{id}`` is honored as an alternate release only when
    ``cover_explicit_{id}`` is true; otherwise artwork follows the selected
    tagging release. This server-side rule prevents a stale hidden input from
    retaining the original candidate's cover after a different match is picked.
    """
    form = await request.form()
    job_ids = [int(v) for v in form.getlist("job_ids") if str(v).strip().isdigit()]

    def _int(v: str) -> int | None:
        return int(v) if v.strip().isdigit() else None

    steps: list[tuple[str, Any]] = []
    applied_ids: list[int] = []
    duplicate_ids: list[int] = []
    with session() as s:
        for job_id in job_ids:
            job = s.get(Job, job_id)
            if not job or job.status != JobStatus.needs_review:
                continue
            # Per-job manual override takes priority: if the manual form for this
            # card has a title and at least one artist, apply it as a manual match
            # so a mixed MB-pick + manual batch still resolves each card correctly.
            m_title = str(form.get(f"manual_{job_id}_title", "")).strip()
            m_artists = [
                str(v).strip() for v in form.getlist(f"manual_{job_id}_artist") if str(v).strip()
            ]
            if m_title and m_artists:
                m_album_artists = [
                    str(v).strip()
                    for v in form.getlist(f"manual_{job_id}_album_artist")
                    if str(v).strip()
                ]
                adv_raw = str(form.get(f"manual_{job_id}_advisory", "")).strip()
                advisory = int(adv_raw) if adv_raw in ("0", "1") else None
                fields = _manual_fields_from_form(
                    title=m_title,
                    artists=m_artists,
                    album_artists=m_album_artists,
                    album=str(form.get(f"manual_{job_id}_album", "")).strip(),
                    track=_int(str(form.get(f"manual_{job_id}_track_num", ""))),
                    track_total=_int(str(form.get(f"manual_{job_id}_track_total", ""))),
                    disc=_int(str(form.get(f"manual_{job_id}_disc_num", ""))),
                    disc_total=_int(str(form.get(f"manual_{job_id}_disc_total", ""))),
                    date=str(form.get(f"manual_{job_id}_date", "")).strip(),
                    release_type=str(form.get(f"manual_{job_id}_release_type", "")).strip(),
                    advisory=advisory,
                    genres=str(form.get(f"manual_{job_id}_genres", "")).strip(),
                )
                if _preflight_duplicate(s, job, _manual_tags(fields)):
                    duplicate_ids.append(job_id)
                    continue
                steps.append((f"Manual job {job_id}", _apply_manual_match(job_id, fields)))
                applied_ids.append(job_id)
                continue

            rec = rel = ""
            pick = str(form.get(f"pick_{job_id}", "")).strip()
            if "|" in pick:
                p_rec, _, p_rel = pick.partition("|")
                rec, rel = p_rec.strip(), p_rel.strip()
            if not rec or not rel:
                candidates = (job.candidates_json or {}).get("items", [])
                if not candidates:
                    # No user pick and nothing stored to fall back on (e.g. a
                    # dry-run/conflict item mixed into the batch). Skip it rather
                    # than error the whole apply, and log why so a "fewer applied
                    # than selected" outcome is explainable.
                    log.info(
                        "bulk-apply: skipping job %s (%s) — no pick and no stored candidate",
                        job_id,
                        job.review_reason.value if job.review_reason else "review",
                    )
                    continue
                rec, rel = candidates[0]["recording_id"], candidates[0]["release_id"]
            if _preflight_duplicate(s, job, _candidate_probe_tags(job, rec, rel)):
                duplicate_ids.append(job_id)
                continue
            submitted_cover_release_id = str(form.get(f"cover_{job_id}", "")).strip()
            cover_explicit = str(form.get(f"cover_explicit_{job_id}", "")).strip().lower()
            cover_release_id = (
                submitted_cover_release_id
                if cover_explicit in {"1", "true", "yes", "on"}
                and submitted_cover_release_id
                else rel
            )
            steps.append((
                f"Apply job {job_id}",
                _apply_review_match(job_id, rec, rel, cover_release_id),
            ))
            applied_ids.append(job_id)

    if not steps:
        msg = (
            f"Found {len(duplicate_ids)} duplicate(s) — review and apply again to override."
            if duplicate_ids
            else "Nothing to apply — select review items first."
        )
        return _toast(msg, "error") if _is_htmx(request) else _toast_response("/queue", msg, "error")
    n = len(steps)
    new_job_id = tasks.run_chain("review_bulk", f"Apply {n} review match(es)", steps)
    msg = f"Applying {n} match(es) in the background…"
    if duplicate_ids:
        msg += f" {len(duplicate_ids)} duplicate(s) left for review."
    if _is_htmx(request):
        # hx-swap=none on the bulk form: the card removal is driven by the
        # reviewApplied event (a JS listener drops those cards + their persisted
        # selection), not by swapping this response into the DOM.
        return _hx_remove(msg, extra={"reviewApplied": {"ids": applied_ids}})
    return _toast_response("/queue", msg, job_id=new_job_id)


@app.post("/review/{job_id}/apply")
async def review_apply(
    job_id: int,
    request: Request,
    _: None = Depends(require_auth),
    recording_id: str = Form(default=""),
    release_id: str = Form(default=""),
    pick: str = Form(default=""),
    manual_recording_id: str = Form(default=""),
    manual_release_id: str = Form(default=""),
    release_type_override: str | None = Form(None),
    cover_release_id: str = Form(default=""),
    cover_release_explicit: str = Form(default=""),
    cover_art_file: UploadFile = File(default=None),
):
    """Apply a user-chosen MB candidate to a job stuck in review.

    Re-uses the pipeline's ``_commit_tag_path`` so the cover-art fetch /
    write / move flow is identical to the auto-apply path. Importing it
    inside the function avoids an import cycle at module load time.

    The MB ids are resolved server-side from whichever control the user used so
    the request can't 422 even if the client-side JS didn't populate the hidden
    fields: explicit ``recording_id``/``release_id`` (JS-populated) → a selected
    radio submitted as ``pick`` ("recording|release", from the candidate list OR
    a manual MB search) → the manual id-entry inputs. If none resolve we bounce
    back to /review with a toast instead of raising.

    If the user explicitly selected a cover from the thumbnail strip
    (``cover_release_id`` plus ``cover_release_explicit``), or uploaded a
    custom image (``cover_art_file``), those bytes are set on
    the tags object before calling ``_commit_tag_path`` — which skips its own
    CAA fetch when ``tags.cover_bytes`` is already populated.
    """
    rec = recording_id.strip()
    rel = release_id.strip()
    if (not rec or not rel) and "|" in pick:
        p_rec, _, p_rel = pick.partition("|")
        rec = rec or p_rec.strip()
        rel = rel or p_rel.strip()
    rec = rec or manual_recording_id.strip()
    rel = rel or manual_release_id.strip()
    if not rec or not rel:
        msg = "Pick a candidate or enter MB ids first."
        return _toast(msg, "error") if _is_htmx(request) else _toast_response("/queue", msg, "error")

    with session() as s:
        job = s.get(Job, job_id)
        if not job:
            raise HTTPException(404)
        if job.status != JobStatus.needs_review:
            # A stale form / double-submit on an already-resolved job must not
            # re-run the commit path — the source has moved, so a second run
            # would fail and flip a done job to error.
            msg = f"Job {job_id} is not awaiting review."
            return _toast(msg, "error") if _is_htmx(request) else _toast_response("/queue", msg, "error")
        if _preflight_duplicate(s, job, _candidate_probe_tags(job, rec, rel)):
            msg = "Duplicate found in the destination library. Review it, then Apply again to override."
            return _toast(msg, "error") if _is_htmx(request) else _toast_response("/queue", msg, "error")

    # Read any uploaded cover bytes now (request-scoped upload), then hand the
    # slow commit — MB assemble, cover/lyrics fetch, tag write, library move —
    # to the background worker. The request returns immediately so the page
    # never blocks on the ~10s commit or reloads; the card is swapped out and a
    # toast confirms. A custom upload wins over the thumbnail-strip URL.
    cover_bytes = None
    cover_mime = None
    if cover_art_file and cover_art_file.filename:
        # Cap the in-memory read so an oversized upload can't OOM the worker.
        cover_bytes = await _read_upload_capped(cover_art_file, 32 * 1024 * 1024)
        cover_mime = cover_art_file.content_type or "image/jpeg"

    explicit_cover = cover_release_explicit.strip().lower() in {"1", "true", "yes", "on"}
    effective_cover_release_id = cover_release_id.strip() if explicit_cover else rel
    effective_cover_release_id = effective_cover_release_id or rel

    step = _apply_review_match(
        job_id, rec, rel, effective_cover_release_id,
        cover_bytes=cover_bytes, cover_mime=cover_mime,
        release_type_override=(release_type_override or ""),
    )
    tasks.run_chain(
        "review_apply", f"Apply review match (job {job_id})", [(f"Apply job {job_id}", step)]
    )
    msg = "Applying match in the background…"
    return _hx_remove(msg) if _is_htmx(request) else _toast_response("/queue", msg)


@app.post("/review/{job_id}/skip")
def review_skip(job_id: int, request: Request, _: None = Depends(require_auth)):
    """Remove an item from the review queue without touching the file.

    Marks the job ``skipped`` — reversible: it stays in the jobs list and can be
    re-queued. Mirrors the ``resolve_conflict`` ``action=="skip"`` branch but
    works for any review item and needs no recorded destination."""
    with session() as s:
        job = s.get(Job, job_id)
        if not job:
            raise HTTPException(404)
        if job.status != JobStatus.needs_review:
            msg = f"Job {job_id} is not awaiting review."
            return _toast(msg, "error") if _is_htmx(request) else _toast_response("/queue", msg, "error")
        job.status = JobStatus.skipped
        from .review_state import cleanup_review_state
        cleanup_review_state(s, job_id)
        s.add(job)
        s.commit()
    msg = "Removed from review."
    return _hx_remove(msg) if _is_htmx(request) else _toast_response("/queue?view=review", msg)


@app.post("/review/{job_id}/delete")
def review_delete(job_id: int, request: Request, _: None = Depends(require_auth)):
    """Delete the source audio (and lyric sidecar) for one review item."""
    from .library.filelock import path_lock

    with session() as s:
        job = s.get(Job, job_id)
        if not job:
            raise HTTPException(404)
        if job.status != JobStatus.needs_review:
            msg = f"Job {job_id} is not awaiting review."
            return _toast(msg, "error") if _is_htmx(request) else _toast_response("/queue", msg, "error")
        source = Path(job.source_path)
        if source.is_symlink() or source.is_dir() or not source.is_file():
            msg = f"Refusing to delete {source.name or 'review source'}: it is not a regular audio file."
            return _toast(msg, "error") if _is_htmx(request) else _toast_response("/queue", msg, "error")

        sidecar_error: OSError | None = None
        try:
            # A review file can also be an in-library manual re-tag target;
            # serialize its removal against every other file mutator.
            with path_lock(source):
                source.unlink()
                sidecar = source.with_suffix(".lrc")
                try:
                    sidecar.unlink(missing_ok=True)
                except OSError as exc:
                    sidecar_error = exc
        except OSError as exc:
            msg = f"Could not delete {source.name}: {exc}"
            return _toast(msg, "error") if _is_htmx(request) else _toast_response("/queue", msg, "error")

        job.status = JobStatus.skipped
        job.log = append_job_log(job.log, f"Review source deleted: {source}\n")
        # A re-tag review can point at an indexed library file. Remove its
        # stale index row and detach historical jobs before retaining this
        # skipped audit row.
        indexed = s.exec(select(Track).where(Track.path == str(source))).first()
        if indexed is not None:
            for linked_job in s.exec(select(Job).where(Job.track_id == indexed.id)).all():
                linked_job.track_id = None
                s.add(linked_job)
            s.delete(indexed)
        from .review_state import cleanup_review_state
        cleanup_review_state(s, job_id)
        s.add(job)
        try:
            s.commit()
        except Exception as exc:
            # The unlink is already complete, so surface any database failure
            # as divergence instead of implying that the review state is clean.
            s.rollback()
            log.critical("review-delete: DIVERGED — %s was deleted but job %s was not updated", source, job_id, exc_info=True)
            msg = f"Deleted {source.name}, but the database update failed: {exc}"
            return _toast(msg, "error") if _is_htmx(request) else _toast_response("/queue", msg, "error")
    if sidecar_error:
        msg = f"Deleted {source.name}, but its lyric sidecar could not be deleted: {sidecar_error}"
        return _hx_remove(msg, "error") if _is_htmx(request) else _toast_response("/queue", msg, "error")
    msg = f"Deleted {source.name} from review."
    return _hx_remove(msg) if _is_htmx(request) else _toast_response("/queue", msg)


@app.post("/review/{job_id}/manual-apply")
async def review_manual_apply(
    job_id: int,
    request: Request,
    _: None = Depends(require_auth),
):
    """Apply hand-entered tags to a review item (the manual-tag interface).

    Builds a ``TrackTags`` from the manual fields and runs the SAME background
    commit as an MB match (``prepare_tags`` + ``_commit_tag_path``): write tags,
    fetch cover art with the local-cover fallback, fetch lyrics, and move into
    the library. Requires at least a title and one artist so a destination path
    can be built.

    Artist and album-artist rows are read via ``form.getlist`` — the manual UI
    lets the user add several rows (one artist per row) that become a native
    multi-value list on the file (Vorbis ARTIST / ID3 TPE1 / MP4 aART), with
    the ``//``-joined display strings as the single-value fallback."""
    form = await request.form()

    def _int(v: str) -> int | None:
        return int(v) if v.strip().isdigit() else None

    def _list(name: str) -> list[str]:
        return [str(v).strip() for v in form.getlist(name) if str(v).strip()]

    title = str(form.get("title", "")).strip()
    artists = _list("artist")
    album_artists = _list("album_artist")
    if not title or not artists:
        msg = "Manual tag needs at least a title and an artist."
        return _action_response(request, f"/queue?view=review&job_id={job_id}", msg, "error")

    advisory_raw = str(form.get("advisory", "")).strip()
    advisory: int | None
    if advisory_raw in ("0", "1"):
        advisory = int(advisory_raw)
    else:
        advisory = None

    with session() as s:
        job = s.get(Job, job_id)
        if not job:
            raise HTTPException(404)
        if job.status != JobStatus.needs_review:
            msg = f"Job {job_id} is not awaiting review."
            return _toast(msg, "error") if _is_htmx(request) else _toast_response("/queue", msg, "error")

    fields = _manual_fields_from_form(
        title=title,
        artists=artists,
        album_artists=album_artists,
        album=str(form.get("album", "")).strip(),
        track=_int(str(form.get("track_num", ""))),
        track_total=_int(str(form.get("track_total", ""))),
        disc=_int(str(form.get("disc_num", ""))),
        disc_total=_int(str(form.get("disc_total", ""))),
        date=str(form.get("date", "")).strip(),
        release_type=str(form.get("release_type", "")).strip(),
        advisory=advisory,
        genres=str(form.get("genres", "")).strip(),
    )
    with session() as s:
        job = s.get(Job, job_id)
        if job and _preflight_duplicate(s, job, _manual_tags(fields)):
            msg = "Duplicate found in the destination library. Review it, then Apply again to override."
            return _action_response(request, f"/queue?view=review&job_id={job_id}", msg, "error")
    tasks.run_chain(
        "review_manual", f"Manual tag (job {job_id})",
        [(f"Manual job {job_id}", _apply_manual_match(job_id, fields))],
    )
    msg = "Applying manual tags in the background…"
    return _hx_remove(msg) if _is_htmx(request) else _toast_response("/queue?view=review", msg)


def _manual_fields_from_form(
    *,
    title: str,
    artists: list[str],
    album_artists: list[str],
    album: str,
    track: int | None,
    track_total: int | None,
    disc: int | None,
    disc_total: int | None,
    date: str,
    release_type: str,
    advisory: int | None,
    genres: str,
) -> dict[str, Any]:
    """Assemble the ``fields`` dict ``_apply_manual_match`` consumes.

    Shared between the single manual-apply route and the bulk gather so both
    paths carry the same optional fields (date / release_type / advisory /
    genre) plus the artist lists."""
    return {
        "title": title,
        "artists": artists,
        "album_artists": album_artists,
        "album": album,
        "track": track,
        "track_total": track_total,
        "disc": disc,
        "disc_total": disc_total,
        "date": date,
        "release_type": release_type,
        "advisory": advisory,
        "genres": genres,
    }


@app.post("/review/{job_id}/resolve_conflict")
def resolve_conflict(
    job_id: int,
    request: Request,
    _: None = Depends(require_auth),
    action: str = Form(...),  # "replace" | "rename" | "skip" | "skip_delete"
):
    """Handle a destination-exists conflict per user choice."""
    from .library.filelock import path_lock, paths_lock

    allowed_actions = {"replace", "rename", "skip", "skip_delete"}
    if action not in allowed_actions:
        raise HTTPException(400, "invalid conflict action")

    with session() as s:
        job = s.get(Job, job_id)
        if not job or not job.destination_path:
            raise HTTPException(400, "no destination recorded")
        if job.status != JobStatus.needs_review:
            # A stale form / double-submit after the conflict was already
            # resolved must not re-run the move — the source has moved on, so
            # a second attempt would 500 or clobber the resolved file.
            return _toast_response(
                "/queue", f"Job {job_id} is not awaiting review.", "error"
            )
        src = Path(job.source_path)
        dest = Path(job.destination_path)

        # The dry-run card reuses this endpoint for its non-destructive Skip
        # action. Every action that touches a physical file is valid only for
        # a real destination conflict; a crafted form must not turn another
        # kind of review into an overwrite, rename, or deletion.
        if action != "skip" and job.review_reason != ReviewReason.destination_conflict:
            raise HTTPException(400, "job is not a destination conflict")

        if action == "skip":
            job.status = JobStatus.skipped
            from .review_state import cleanup_review_state
            cleanup_review_state(s, job_id)
            s.add(job)
            s.commit()
            return RedirectResponse("/queue", status_code=303)

        if action == "skip_delete":
            # Refuse to unlink when stale/corrupt job state aliases the
            # destination. Symlinks and differently-spelled equivalent paths
            # are covered by samefile when both paths still exist.
            same_file = False
            try:
                same_file = src.resolve(strict=False) == dest.resolve(strict=False)
                if not same_file and src.exists() and dest.exists():
                    same_file = os.path.samefile(src, dest)
            except OSError:
                pass
            if same_file:
                return _toast_response(
                    "/queue",
                    "Refusing to delete: the incoming and destination paths refer to the same file.",
                    "error",
                )

            sidecar_error: OSError | None = None
            try:
                # Lock in stable order so simultaneous conflict forms cannot
                # race comparison/deletion or deadlock each other.
                with paths_lock((src, dest)):
                    duplicate, reason = _verified_duplicate(src, dest)
                    if not duplicate:
                        job.log = append_job_log(job.log, f"Skip + Delete refused: {reason}\n")
                        s.add(job)
                        s.commit()
                        return _toast_response(
                            "/queue", f"Kept {src.name}: {reason}. The conflict remains in review.", "error"
                        )
                    src.unlink(missing_ok=True)
                    sidecar = src.with_suffix(".lrc")
                    try:
                        sidecar.unlink(missing_ok=True)
                    except OSError as exc:
                        # The requested audio deletion has already succeeded;
                        # retain an honest warning about the orphaned sidecar.
                        sidecar_error = exc
            except OSError as exc:
                return _toast_response(
                    "/queue", f"Could not delete incoming file {src.name}: {exc}", "error"
                )

            job.status = JobStatus.skipped
            job.log = append_job_log(
                job.log,
                f"Incoming destination-conflict file deleted: {src}\n",
            )
            # A conflict can come from an explicit in-library re-tag, not only
            # from the drop folder. If the incoming path was already indexed,
            # remove that now-phantom Track row and detach historical jobs.
            indexed = s.exec(select(Track).where(Track.path == str(src))).first()
            if indexed is not None:
                for linked_job in s.exec(
                    select(Job).where(Job.track_id == indexed.id)
                ).all():
                    linked_job.track_id = None
                    s.add(linked_job)
                s.delete(indexed)
            from .review_state import cleanup_review_state
            cleanup_review_state(s, job_id)
            s.add(job)
            try:
                s.commit()
            except Exception as exc:
                # The requested unlink is irreversible. If SQLite fails now,
                # report the physical truth loudly instead of returning a raw
                # 500 or implying that the review row was resolved.
                s.rollback()
                log.critical(
                    "skip-delete: DIVERGED — %s was deleted but job %s could not be updated",
                    src,
                    job_id,
                    exc_info=True,
                )
                return _toast_response(
                    "/queue",
                    f"Deleted {src.name}, but the database update failed; the review row may still be present: {exc}",
                    "error",
                )
            if sidecar_error:
                return _toast_response(
                    "/queue",
                    f"Deleted {src.name}, but its lyric sidecar could not be deleted: {sidecar_error}",
                    "error",
                )
            return _toast_response("/queue", f"Skipped and deleted {src.name}.")

        # This handler mutates a physical file just like the pipeline /
        # organizer / revert — hold the per-path lock so it can't interleave
        # with the worker or a concurrent revert touching the same file.
        with path_lock(src):
            if action == "replace":
                res = move(src, dest, overwrite=True)
            else:  # "rename" — append "-1", "-2", … until a free slot is found
                dest = unique_path(dest)
                res = move(src, dest, overwrite=False)

            if res.moved:
                from .library.mover import move_lyric_sidecar
                move_lyric_sidecar(src, dest)

        if not res.moved:
            # A rename slot raced away / replace refused — the file is still
            # at ``src``. Say so instead of silently leaving the job in review.
            return _toast_response(
                "/queue",
                f"Could not move {src.name}: {dest} is occupied. Try again.",
                "error",
            )

        from .library.scanner import _upsert_from_disk

        # The tags were already written before the conflict was detected —
        # index the moved file now so it shows up in the library without a
        # manual rescan. For "replace" this also refreshes the row that
        # still described the overwritten file's old metadata.
        folders = s.exec(select(LibraryFolder)).all()
        folder_row = max(
            (folder for folder in folders if dest.is_relative_to(Path(folder.path))),
            key=lambda folder: len(Path(folder.path).parts), default=None,
        )
        try:
            with s.begin_nested():
                track = _upsert_from_disk(s, dest, folder_row.id if folder_row else None)
                s.flush()
                job.track_id = track.id
        except Exception as exc:
            log.exception("resolve_conflict: failed to index %s", dest)
            job.log = append_job_log(
                job.log,
                f"Warning: conflict-moved file could not be indexed at {dest}: "
                f"{type(exc).__name__}: {exc}\n",
            )
        job.status = JobStatus.done
        from .review_state import cleanup_review_state
        cleanup_review_state(s, job_id)
        job.destination_path = str(dest)
        # Re-point this job's conflict-time FileChange audit row (recorded by
        # the pipeline with file_path = the blocked source) at the file's
        # final location so revert / move-back keep working after the move.
        for change in s.exec(
            select(FileChange).where(
                FileChange.job_id == job.id, FileChange.file_path == str(src)
            )
        ).all():
            change.file_path = str(dest)
            s.add(change)
        s.add(job)
        s.commit()
    return RedirectResponse("/queue", status_code=303)


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, _: None = Depends(require_auth), saved: str = ""):
    tz_env = os.environ.get("TZ")
    return templates.TemplateResponse(
        request, "settings.html", {
            "request": request,
            "settings": settings(),
            "active_page": "settings",
            "saved": bool(saved),
            "tz_env_locked": bool(tz_env),
            "tz_current": tz_env or settings().timezone or "UTC",
            "tz_choices": _TIMEZONE_CHOICES,
            "lyrics_fallback_options": LYRICS_FALLBACK_OPTIONS,
        }
    )


@app.post("/settings")
def settings_update(
    request: Request,
    _: None = Depends(require_auth),
    acoustid_enabled: str | None = Form(None),
    lyrics_enabled: str | None = Form(None),
    lyrics_fetch_native: str | None = Form(None),
    lyrics_fetch_synced: str | None = Form(None),
    lyrics_fetch_unsynced: str | None = Form(None),
    lyrics_upgrade_native: str | None = Form(None),
    lyrics_fallback_providers: list[str] = Form(default=[]),
    lyrics_skip_existing: str | None = Form(None),
    dry_run: str | None = Form(None),
    format_title_case: str | None = Form(None),
    format_fix_qualifiers: str | None = Form(None),
    format_grammar_correct: str | None = Form(None),
    format_grammar_fix_allcaps: str | None = Form(None),
    format_grammar_fix_contractions: str | None = Form(None),
    format_grammar_fix_possessives: str | None = Form(None),
    format_grammar_fix_punct_spacing: str | None = Form(None),
    score_threshold: float = Form(...),
    network_timeout_seconds: float = Form(15.0),
    fingerprint_timeout_seconds: float = Form(30.0),
    filename_template_single: str = Form(...),
    filename_template_multidisc: str = Form(...),
    multidisc_folder_template: str = Form(...),
    folder_artist_split_separators: str = Form(""),
    fold_edition_suffixes: str | None = Form(None),
    quarantine_path: str = Form(""),
    cover_allow_release_group_fallback: str | None = Form(None),
    cover_min_overwrite_pixels: int = Form(1000),
    replaygain_tool_path: str = Form(""),
    watcher_enabled: str | None = Form(None),
    watcher_settle_seconds: float = Form(2.0),
    watcher_ignore_patterns_raw: str = Form(""),
    genre_limit: int = Form(3),
    genre_casing: str = Form("title"),
    genre_whitelist_enabled: str | None = Form(None),
    skip_fields: list[str] = Form(default=[]),
    sep_ARTIST: str = Form(...),
    sep_album_artist: str = Form(...),
    sep_ARTISTS: str = Form(...),
    sep_ARTISTSORT: str = Form(...),
    sep_ALBUMARTISTSORT: str = Form(...),
    sep_GENRE: str = Form(...),
    sep_LABEL: str = Form(...),
    sep_ISRC: str = Form(...),
    sep_COMPOSER: str = Form(...),
    sep_CONDUCTOR: str = Form(...),
    sep_LYRICIST: str = Form(...),
    sep_ARRANGER: str = Form(...),
    webhook_url: str = Form(""),
    webhook_on_done: str | None = Form(None),
    webhook_on_error: str | None = Form(None),
    musicbrainz_user_agent: str = Form(""),
    musicbrainz_server: str = Form("musicbrainz.org"),
    max_recent_changes: int = Form(500),
    log_verbosity: int = Form(3),
    scan_filter_patterns_raw: str = Form(""),
    scan_exclude_dirs_raw: str = Form(""),
    scan_exclude_files_raw: str = Form(""),
    timezone: str = Form(""),
):
    """Persist a settings patch from the UI form.

    Unchecked checkboxes don't send a value at all, so checkbox fields arrive
    as ``None`` when off (hence the ``bool(...)`` coercion). Separators are
    merged on top of the existing dict so untouched keys keep their defaults.
    """
    patch = {
        "acoustid_enabled": bool(acoustid_enabled),
        "lyrics_enabled": bool(lyrics_enabled),
        "lyrics_fetch_native": bool(lyrics_fetch_native),
        "lyrics_fetch_synced": bool(lyrics_fetch_synced),
        "lyrics_fetch_unsynced": bool(lyrics_fetch_unsynced),
        "lyrics_upgrade_native": bool(lyrics_upgrade_native),
        "lyrics_fallback_providers": lyrics_fallback_providers,
        "lyrics_skip_existing": bool(lyrics_skip_existing),
        "dry_run": bool(dry_run),
        "format_title_case": bool(format_title_case),
        "format_fix_qualifiers": bool(format_fix_qualifiers),
        "format_grammar_correct": bool(format_grammar_correct),
        "format_grammar_fix_allcaps": bool(format_grammar_fix_allcaps),
        "format_grammar_fix_contractions": bool(format_grammar_fix_contractions),
        "format_grammar_fix_possessives": bool(format_grammar_fix_possessives),
        "format_grammar_fix_punct_spacing": bool(format_grammar_fix_punct_spacing),
        "score_threshold": score_threshold,
        "network_timeout_seconds": network_timeout_seconds,
        "fingerprint_timeout_seconds": fingerprint_timeout_seconds,
        "filename_template_single": filename_template_single,
        "filename_template_multidisc": filename_template_multidisc,
        "multidisc_folder_template": multidisc_folder_template,
        "folder_artist_split_separators": folder_artist_split_separators,
        "fold_edition_suffixes": bool(fold_edition_suffixes),
        "quarantine_path": quarantine_path.strip(),
        "cover_allow_release_group_fallback": bool(cover_allow_release_group_fallback),
        "cover_min_overwrite_pixels": cover_min_overwrite_pixels,
        "replaygain_tool_path": replaygain_tool_path.strip(),
        "watcher_enabled": bool(watcher_enabled),
        "watcher_settle_seconds": watcher_settle_seconds,
        "watcher_ignore_patterns": [
            ln.strip() for ln in watcher_ignore_patterns_raw.splitlines() if ln.strip()
        ],
        "genre_limit": genre_limit,
        "genre_casing": genre_casing,
        "genre_whitelist_enabled": bool(genre_whitelist_enabled),
        "skip_fields": skip_fields,
        "separators": {
            **settings().separators.model_dump(),
            "ARTIST": sep_ARTIST,
            "album_artist": sep_album_artist,
            "ARTISTS": sep_ARTISTS,
            "ARTISTSORT": sep_ARTISTSORT,
            "ALBUMARTISTSORT": sep_ALBUMARTISTSORT,
            "GENRE": sep_GENRE,
            "LABEL": sep_LABEL,
            "ISRC": sep_ISRC,
            "COMPOSER": sep_COMPOSER,
            "CONDUCTOR": sep_CONDUCTOR,
            "LYRICIST": sep_LYRICIST,
            "ARRANGER": sep_ARRANGER,
        },
        "webhook_url": webhook_url,
        "webhook_on_done": bool(webhook_on_done),
        "webhook_on_error": bool(webhook_on_error),
        "musicbrainz_user_agent": musicbrainz_user_agent.strip(),
        "musicbrainz_server": musicbrainz_server.strip(),
        "max_recent_changes": max_recent_changes,
        "log_verbosity": log_verbosity,
        "scan_filter_patterns": [
            ln.strip() for ln in scan_filter_patterns_raw.splitlines() if ln.strip()
        ],
        "scan_exclude_dirs": [
            ln.strip() for ln in scan_exclude_dirs_raw.splitlines() if ln.strip()
        ],
        "scan_exclude_files": [
            ln.strip() for ln in scan_exclude_files_raw.splitlines() if ln.strip()
        ],
        # The Docker TZ env var always wins and locks the field in the UI —
        # ignore whatever the (disabled/absent) form field sent in that case
        # rather than persist a value that can never take effect.
        "timezone": "" if os.environ.get("TZ") else timezone,
    }
    try:
        store().update(patch)
    except PydanticValidationError as e:
        # Out-of-range / invalid values (crafted POST or a value the HTML
        # min/max didn't guard) must come back as a toast, not a raw 500.
        first = e.errors()[0] if e.errors() else {}
        field = ".".join(str(x) for x in first.get("loc", ())) or "settings"
        return _toast_response(
            "/settings", f"Settings not saved — invalid {field}: {first.get('msg', e)}", "error"
        )
    logsetup.apply(settings().log_verbosity)
    # Apply the watcher toggle immediately — it used to be read only at
    # startup, leaving the observer silently running (or off) until restart.
    if settings().watcher_enabled:
        watcher.start()
    else:
        watcher.stop()
    back = request.headers.get("referer", "/settings")
    sep = "&" if "?" in back else "?"
    resp = RedirectResponse(f"{back}{sep}saved=1", status_code=303)
    resp.headers["HX-Trigger"] = json.dumps({"showToast": {"message": "Settings saved.", "level": "success"}})
    return resp


def _library_index_rebuild_state(exclude_job_id: int | None = None) -> tuple[int, int]:
    with session() as s:
        active_stmt = select(func.count(Job.id)).where(
            Job.status.in_(list(_ACTIVE_JOB_STATUSES))
        )
        if exclude_job_id is not None:
            active_stmt = active_stmt.where(Job.id != exclude_job_id)
        active = s.exec(active_stmt).one() or 0
        folder_count = s.exec(select(func.count(LibraryFolder.id))).one() or 0
    return active, folder_count


@app.post("/settings/rebuild-library-index")
def settings_rebuild_library_index(
    request: Request,
    _: None = Depends(require_auth),
    confirm_rebuild: str = Form(""),
):
    if confirm_rebuild != "1":
        return _action_response(
            request, "/settings", "Confirm the library-index rebuild in Settings.", "error",
        )
    active, folder_count = _library_index_rebuild_state()
    if active:
        return _action_response(
            request, "/settings",
            f"Library-index rebuild refused while {active} job(s) are active. Stop or wait for them first.",
            "error",
        )
    if not folder_count:
        return _action_response(request, "/settings", "No configured library folders to rebuild.", "error")

    def rebuild(ctx):
        active, folder_count = _library_index_rebuild_state(ctx.job_id)
        if active:
            raise RuntimeError("Library-index rebuild refused because another job started before it began")
        from .library.rebuild import rebuild_library_index
        ctx.phase(
            f"Scanning {folder_count} configured library folder(s) and rebuilding the index",
            item=f"{folder_count} folder(s)",
        )
        return rebuild_library_index(ctx=ctx)

    job_id = tasks.run_task(
        "library_index_rebuild", "Rebuild library index", rebuild,
        source_path="library:index-rebuild", deduplicate=True,
    )
    return _action_response(
        request, "/settings",
        "Library index rebuild queued. Audio files are not modified; check Activity for results.",
        job_id=job_id,
    )


@app.post("/settings/test-webhook")
def settings_test_webhook(request: Request, _: None = Depends(require_auth)):
    """Fire a sample payload to the configured webhook URL."""
    url = settings().webhook_url
    if not url:
        return HTMLResponse(
            '<span class="text-[#ffb4b4]">No webhook URL configured.</span>',
            status_code=200,
        )
    from .notify import WebhookDeliveryError, deliver
    dummy_job = Job(
        id=0, source_path="test.flac", original_name="test.flac",
        status=JobStatus.done, score=1.0,
    )
    from .tagging.schema import TrackTags
    dummy_tags = TrackTags(title="Test Track", artist_display="dragontag Test", album="Test Album")
    try:
        deliver(url, {"embeds": [{
            "title": dummy_tags.title,
            "description": f"{dummy_tags.artist_display} â€” {dummy_tags.album}",
        }]})
        return HTMLResponse('<span class="text-[#c7f0c7]">Webhook delivered successfully.</span>')
    except WebhookDeliveryError as e:
        return HTMLResponse(f'<span class="text-[#ffb4b4]">Webhook error: {e}</span>')


# ---------------------------------------------------------------------------
# Library
# ---------------------------------------------------------------------------


_LIBRARY_PAGE_SIZES = (10, 25, 50, 100, 250)
_LIBRARY_SORT_COLS = {
    "title": Track.title,
    "artist": Track.artist,
    "album": Track.album,
    "disc": Track.disc_num,
    "track": Track.track_num,
    "duration": Track.duration,
    "path": Track.path,
}


_LIB_PREFS_COOKIE = "lib_prefs"


def _prefs_cookie(request: Request, name: str) -> dict:
    """Read a small JSON view-preferences cookie, tolerating absence/garbage."""
    raw = request.cookies.get(name)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def _library_prefs_from_cookie(request: Request) -> dict:
    """Sort/pagination remembered across visits to /library (folder and
    search are intentionally not persisted)."""
    return _prefs_cookie(request, _LIB_PREFS_COOKIE)


def _library_return_url(
    folder_id: int | str | None, q: str = "", page: int = 1,
    page_size: int = 50, sort: str = "album", direction: str = "asc",
    track_id: int | None = None,
) -> str:
    """Build a local return URL from the supported, validated library context."""
    values: dict[str, str | int] = {}
    if folder_id is not None and str(folder_id).isdigit():
        values["folder_id"] = int(folder_id)
    if q:
        values["q"] = q
    values["page"] = max(1, page)
    values["page_size"] = page_size if page_size in _LIBRARY_PAGE_SIZES else 50
    values["sort"] = sort if sort in _LIBRARY_SORT_COLS else "album"
    values["dir"] = direction if direction in ("asc", "desc") else "asc"
    if track_id is not None:
        values["track_id"] = track_id
    return "/library?" + urlencode(values)


def _safe_ui_return_url(value: str, fallback: str) -> str:
    """Rebuild a return URL from the small set of supported local UI routes."""
    parsed = urlsplit(value)
    if parsed.scheme or parsed.netloc or parsed.path not in {"/library", "/library/tools", "/completions", "/import"}:
        return fallback
    params = parse_qs(parsed.query)
    if parsed.path == "/import":
        return "/import"
    if parsed.path == "/library/tools":
        folder = params.get("folder_id", [""])[0]
        return "/library/tools?" + urlencode({"folder_id": int(folder)}) if folder.isdigit() else fallback
    if parsed.path == "/library":
        def value_int(name: str, default: int) -> int:
            raw = params.get(name, [str(default)])[0]
            return int(raw) if raw.isdigit() else default
        return _library_return_url(
            params.get("folder_id", [None])[0], params.get("q", [""])[0],
            value_int("page", 1), value_int("page_size", 50),
            params.get("sort", ["album"])[0], params.get("dir", ["asc"])[0],
            value_int("track_id", 0) or None,
        )
    section = params.get("section", ["missing-tracks"])[0]
    if section not in _COMPLETIONS_SECTIONS:
        section = "missing-tracks"
    page = params.get("page", ["1"])[0]
    page_size = params.get("page_size", ["50"])[0]
    return "/completions?" + urlencode({
        "section": section, "page": max(1, int(page)) if page.isdigit() else 1,
        "page_size": int(page_size) if page_size.isdigit() and int(page_size) in _LIBRARY_PAGE_SIZES else 50,
    })


def _library_tools_url(folder_id: int) -> str:
    return "/library/tools?" + urlencode({"folder_id": folder_id})


def _safe_queue_return(value: str, fallback: str = "/queue") -> str:
    parsed = urlsplit(value)
    if parsed.path != "/queue" or parsed.scheme or parsed.netloc:
        return fallback
    params = parse_qs(parsed.query)
    view = params.get("view", ["activity"])[0]
    if view not in {"activity", "review"}:
        return fallback
    allowed = {"view": view} if view == "review" else {}
    for name in ("page", "page_size", "job_id"):
        raw = params.get(name, [""])[0]
        if raw.isdigit():
            allowed[name] = int(raw)
    status_filter = params.get("filter", [""])[0]
    if status_filter in {"all", "active", "review", "failed", "finished"}:
        allowed["filter"] = status_filter
    reason = params.get("reason", [""])[0]
    if reason == "all" or reason in {r.value for r in ReviewReason}:
        allowed["reason"] = reason
    return "/queue?" + urlencode(allowed) if allowed else "/queue"


def _review_context(request: Request) -> dict[str, Any]:
    params = request.query_params
    raw_page = params.get("page", "1")
    raw_page_size = params.get("page_size", "50")
    reason = params.get("reason", "")
    return {
        "return_page": max(1, int(raw_page)) if raw_page.isdigit() else 1,
        "return_page_size": int(raw_page_size)
        if raw_page_size.isdigit() and int(raw_page_size) in _LIBRARY_PAGE_SIZES else 50,
        "return_reason": reason if reason in {value.value for value in ReviewReason} else "",
    }


def _contribution_page_url(
    request: Request, job_id: int, mode: str, contribution_id: int | None = None,
) -> str:
    context = _review_context(request)
    params = {
        "mode": mode if mode in {"release", "standalone"} else "release",
        "page": context["return_page"],
        "page_size": context["return_page_size"],
    }
    if contribution_id:
        params["contribution_id"] = contribution_id
    if context["return_reason"]:
        params["reason"] = context["return_reason"]
    return f"/review/{job_id}/contribute?" + urlencode(params)


@app.get("/library", response_class=HTMLResponse)
def library(
    request: Request,
    _: None = Depends(require_auth),
    folder_id: str | None = None,
    q: str = "",
    page: int = 1,
    page_size: int = 50,
    sort: str = "album",
    dir: str = "asc",
    track_id: str | None = None,
):
    from .library.actions import LIBRARY_ACTIONS
    # Only fall back to the saved cookie for params the URL didn't specify —
    # FastAPI fills in the function defaults either way, so we have to check
    # the raw query string to tell "absent" from "explicitly default".
    prefs = _library_prefs_from_cookie(request)
    qp = request.query_params
    if "sort" not in qp and "sort" in prefs:
        sort = prefs["sort"]
    if "dir" not in qp and "dir" in prefs:
        dir = prefs["dir"]
    if "page_size" not in qp and "page_size" in prefs:
        try:
            page_size = int(prefs["page_size"])
        except (TypeError, ValueError):
            pass
    if "page" not in qp and "page" in prefs:
        try:
            page = int(prefs["page"])
        except (TypeError, ValueError):
            pass

    fid: int | None = int(folder_id) if folder_id and folder_id.strip().isdigit() else None
    if page_size not in _LIBRARY_PAGE_SIZES:
        page_size = 50
    if sort not in _LIBRARY_SORT_COLS:
        sort = "album"
    if dir not in ("asc", "desc"):
        dir = "asc"
    page = max(1, page)
    with session() as s:
        folders = s.exec(select(LibraryFolder).order_by(LibraryFolder.priority, LibraryFolder.id)).all()
        active_id = fid if fid is not None else (folders[0].id if folders else None)
        open_track = s.get(Track, int(track_id)) if track_id and track_id.isdigit() else None
        tracks, total = _query_tracks(s, active_id, q, page, page_size, sort, dir)
    folder_available = active_id is None or any(f.id == active_id for f in folders)
    total_pages = max(1, (total + page_size - 1) // page_size)
    response = templates.TemplateResponse(
        request,
        "library.html",
        {
            "request": request,
            "folders": folders,
            "active_id": active_id,
            "folder_available": folder_available,
            "open_track": open_track,
            "albums": _existing_albums() if open_track else [],
            "form_values": getattr(request.state, "library_form_values", None),
            "action_error": getattr(request.state, "library_action_error", None),
            "library_actions": [(k, v[0], v[1]) for k, v in LIBRARY_ACTIONS.items()],
            "tracks": tracks,
            "q": q,
            "page": page,
            "page_size": page_size,
            "page_sizes": _LIBRARY_PAGE_SIZES,
            "total": total,
            "total_pages": total_pages,
            "sort": sort,
            "dir": dir,
            "active_page": "tracks",
            "settings": settings(),
        },
    )
    response.set_cookie(
        _LIB_PREFS_COOKIE,
        json.dumps({"sort": sort, "dir": dir, "page_size": page_size, "page": page}),
        max_age=60 * 60 * 24 * 365,
        httponly=False,
        samesite="lax",
    )
    return response


@app.get("/library/tracks", response_class=HTMLResponse)
def library_tracks(
    request: Request,
    _: None = Depends(require_auth),
    folder_id: str | None = None,
    q: str = "",
    page: int = 1,
    page_size: int = 50,
    sort: str = "album",
    dir: str = "asc",
):
    """HTMX partial: filtered track table."""
    fid: int | None = int(folder_id) if folder_id and folder_id.strip().isdigit() else None
    if page_size not in _LIBRARY_PAGE_SIZES:
        page_size = 50
    if sort not in _LIBRARY_SORT_COLS:
        sort = "album"
    if dir not in ("asc", "desc"):
        dir = "asc"
    page = max(1, page)
    with session() as s:
        tracks, total = _query_tracks(s, fid, q, page, page_size, sort, dir)
    total_pages = max(1, (total + page_size - 1) // page_size)
    return templates.TemplateResponse(request, "_library_tracks.html", {
        "request": request, "tracks": tracks,
        "page": page, "page_size": page_size, "page_sizes": _LIBRARY_PAGE_SIZES,
        "total": total, "total_pages": total_pages,
        "sort": sort, "dir": dir,
        "folder_id": fid, "q": q,
    })


def _query_tracks(s, folder_id, q, page, page_size, sort, dir):
    stmt = select(Track)
    count_stmt = select(func.count(Track.id))
    if folder_id is not None:
        stmt = stmt.where(Track.library_folder_id == folder_id)
        count_stmt = count_stmt.where(Track.library_folder_id == folder_id)
    if q:
        like = f"%{q}%"
        cond = or_(Track.title.ilike(like), Track.artist.ilike(like), Track.album.ilike(like))
        stmt = stmt.where(cond)
        count_stmt = count_stmt.where(cond)
    col = _LIBRARY_SORT_COLS[sort]
    stmt = stmt.order_by(col.desc() if dir == "desc" else col.asc())
    stmt = stmt.offset((page - 1) * page_size).limit(page_size)
    total = s.exec(count_stmt).one() or 0
    return s.exec(stmt).all(), total


@app.get("/library/folders", response_class=HTMLResponse)
def library_folders(request: Request, _: None = Depends(require_auth)):
    with session() as s:
        folders = s.exec(select(LibraryFolder).order_by(LibraryFolder.priority, LibraryFolder.id)).all()
    return templates.TemplateResponse(request, "library_folders.html", {"request": request, "folders": folders, "active_page": "tracks"})


@app.get("/library/tools", response_class=HTMLResponse)
def library_tools(
    request: Request, _: None = Depends(require_auth), folder_id: str | None = None,
):
    from .library.actions import LIBRARY_ACTIONS

    selected_id = int(folder_id) if folder_id and folder_id.isdigit() else None
    with session() as s:
        folders = s.exec(select(LibraryFolder).order_by(LibraryFolder.priority, LibraryFolder.id)).all()
    if selected_id is None and folders:
        selected_id = folders[0].id
    return templates.TemplateResponse(request, "library_tools.html", {
        "request": request,
        "folders": folders,
        "active_id": selected_id,
        "folder_available": selected_id is None or any(f.id == selected_id for f in folders),
        "library_actions": [(key, *value[:2]) for key, value in LIBRARY_ACTIONS.items()],
        "settings": settings(),
        "active_page": "tools",
    })


@app.post("/library/folders")
def library_folders_add(
    request: Request,
    _: None = Depends(require_auth),
    path: str = Form(...),
    label: str = Form(""),
    priority: int = Form(0),
):
    with session() as s:
        s.add(LibraryFolder(path=path.strip(), label=label.strip(), priority=priority))
        s.commit()
    return RedirectResponse("/library/folders", status_code=303)


@app.post("/library/folders/{folder_id}/delete")
def library_folders_delete(folder_id: int, request: Request, _: None = Depends(require_auth)):
    from .models import HealthItem, IncompleteAlbum
    with session() as s:
        f = s.get(LibraryFolder, folder_id)
        if not f:
            raise HTTPException(404)
        track_ids = select(Track.id).where(Track.library_folder_id == folder_id)
        prefix = f.path.rstrip("/\\") + os.sep + "%"
        dependencies = {
            "indexed tracks": s.exec(select(func.count(Track.id)).where(Track.library_folder_id == folder_id)).one() or 0,
            "scheduled tasks": s.exec(select(func.count(ScheduledTask.id)).where(
                func.json_extract(ScheduledTask.params_json, "$.folder_id") == folder_id
            )).one() or 0,
            "jobs": s.exec(select(func.count(Job.id)).where(
                or_(Job.track_id.in_(track_ids), Job.source_path.like(prefix), Job.destination_path.like(prefix))
            )).one() or 0,
            "health records": s.exec(select(func.count(HealthItem.id)).where(HealthItem.library_folder_id == folder_id)).one() or 0,
            "incomplete-album records": s.exec(select(func.count(IncompleteAlbum.id)).where(IncompleteAlbum.library_folder_id == folder_id)).one() or 0,
        }
        present = [f"{count} {name}" for name, count in dependencies.items() if count]
        if present:
            return _toast_response(
                "/library/folders",
                "Cannot remove this library folder; first remove or reassign " + ", ".join(present) + ". Files on disk were not touched.",
                "error",
            )
        s.delete(f)
        s.commit()
    return RedirectResponse("/library/folders", status_code=303)


@app.post("/library/scan")
def library_scan(
    request: Request, _: None = Depends(require_auth), folder_id: int = Form(...),
    return_to: str = Form("/library"),
):
    back = ("/library/tools?" + urlencode({"folder_id": folder_id})
            if return_to == "/library/tools" else "/library")
    with session() as s:
        f = s.get(LibraryFolder, folder_id)
        if not f:
            raise HTTPException(404)
        folder_path, fid, label = Path(f.path), f.id, (f.label or f.path)

    from .library.scanner import scan_folder
    def _run(ctx):
        ctx.phase("Scanning audio files and refreshing the folder index", item=label)
        return scan_folder(folder_path, fid, ctx=ctx)

    job_id = tasks.run_task("scan", f"Scan {label}", _run)
    return _action_response(request, back, "Folder scan queued.", job_id=job_id)


@app.post("/library/organize")
def library_organize(
    request: Request, _: None = Depends(require_auth), folder_id: int = Form(...),
    return_to: str = Form("/library"),
):
    back = ("/library/tools?" + urlencode({"folder_id": folder_id})
            if return_to == "/library/tools" else "/library")
    # Same guard as the batches: organize moves files, and two file-moving
    # background tasks racing over one folder is what the guard prevents.
    if msg := _batch_guard():
        return _action_response(request, back, msg, "error")
    with session() as s:
        f = s.get(LibraryFolder, folder_id)
        if not f:
            raise HTTPException(404)
        fid, label = f.id, (f.label or f.path)

    from .library.organizer import organize_folder
    def _run(ctx):
        ctx.phase("Organizing files into the canonical library layout", item=label)
        return organize_folder(fid, ctx=ctx)

    job_id = tasks.run_task("organize", f"Organize {label}", _run)
    return _action_response(request, back, "Organization queued. Files move without re-tagging.", job_id=job_id)


@app.post("/library/bulk-retag")
def library_bulk_retag(
    request: Request,
    _: None = Depends(require_auth),
    source_path: str = Form(""),
    folder_id: str = Form(""),
    dry_run_mode: str | None = Form(None),
    dry_run: str | None = Form(None),
    return_to: str = Form("/library"),
):
    """THE re-tag entry point: every file goes through the one tagging pass
    (identify → tag → move, album-first). Takes either an explicit server
    path (dashboard form) or a library folder id (Library page card).

    The enqueue walk runs as a background task — a large folder means
    thousands of per-file DB inserts, and doing them in the request thread
    hung the browser until the walk finished. Path validation stays
    in-request so a typo still gets an immediate error toast."""
    from .ingest.bulk import enqueue_folder
    if return_to not in {"/library", "/library/tools", "/import"}:
        return_to = "/library"
    back = (
        return_to + "?" + urlencode({"folder_id": int(folder_id)})
        if return_to == "/library/tools" and folder_id.isdigit()
        else return_to
    )
    # source_path is optional at the API layer so a blank submit surfaces a
    # friendly toast instead of a raw 422 validation page.
    sp = source_path.strip()
    if not sp and folder_id.strip().isdigit():
        with session() as s:
            f = s.get(LibraryFolder, int(folder_id))
            if f:
                sp = f.path
    if not sp:
        return _action_response(request, back, "Enter a server folder path first.", "error")
    src = Path(sp)
    if not src.exists() or not src.is_dir():
        return _action_response(request, back, f"Not a server directory: {src}", "error")
    try:
        use_dry_run = _dry_run_override(dry_run_mode, dry_run)
    except ValueError as exc:
        return _action_response(request, back, str(exc), "error")

    def _run(ctx) -> str:
        run_mode = (
            "preview only" if use_dry_run is True
            else "write changes" if use_dry_run is False
            else "configured default"
        )
        ctx.phase(
            "Walking the source folder and queueing files for ingest",
            item=f"{src} · {run_mode}",
        )
        count = enqueue_folder(src, dry_run=use_dry_run, ctx=ctx)
        return f"{count} file(s) enqueued"

    job_id = tasks.run_task("retag", f"Re-tag {sp}", _run)
    msg = "Re-tag queued — identification, tag writes, and moves follow the selected run mode and review gates."
    return _action_response(request, back, msg, job_id=job_id)


@app.post("/library/retag-selected")
def library_retag_selected(
    request: Request,
    _: None = Depends(require_auth),
    track_ids: list[int] = Form(default=[]),
    dry_run_mode: str | None = Form(None),
    dry_run: str | None = Form(None),
    select_all_folder: str = Form(default=""),
    folder_id: str = Form(""),
    q: str = Form(""),
    page: int = Form(1),
    page_size: int = Form(50),
    sort: str = Form("album"),
    dir: str = Form("asc"),
    return_to: str = Form("/library"),
):
    """Enqueue specific tracks by their Track.id for re-tagging.

    When ``select_all_folder`` is set the entire folder is enqueued,
    bypassing the per-page checkbox selection.
    """
    back = (
        "/library/tools?" + urlencode({"folder_id": int(folder_id)})
        if return_to == "/library/tools" and folder_id.isdigit()
        else _library_return_url(folder_id or None, q, page, page_size, sort, dir)
    )
    try:
        use_dry_run = _dry_run_override(dry_run_mode, dry_run)
    except ValueError as exc:
        return _action_response(request, back, str(exc), "error")
    if select_all_folder and track_ids:
        return _action_response(request, back, "Choose page tracks or the whole folder, not both.", "error")
    if not track_ids and not select_all_folder:
        return _action_response(request, back, "Select at least one track.", "error")
    if select_all_folder.isdigit() and folder_id.isdigit() and select_all_folder != folder_id:
        return _action_response(request, back, "The selected folder changed. Review the scope and try again.", "error")

    def _run(ctx) -> str:
        if select_all_folder.strip().isdigit():
            ctx.phase(
                "Selecting tracks for re-tagging",
                item=f"folder {select_all_folder}",
            )
            stmt = select(Track.id).where(
                Track.library_folder_id == int(select_all_folder)
            )
            with session() as s:
                ids_to_process = s.exec(stmt).all()
        elif select_all_folder == "all":
            ctx.phase("Selecting tracks for re-tagging", item="all indexed tracks")
            with session() as s:
                ids_to_process = s.exec(select(Track.id)).all()
        else:
            ids_to_process = track_ids

        from .library.filelock import path_lock

        queued = 0
        for index, tid in enumerate(ids_to_process, 1):
            ctx.check_cancelled()
            with session() as s:
                track = s.get(Track, tid)
                if not track:
                    continue
                path_str = track.path
            path = Path(path_str)
            ctx.phase(
                f"Checking and queueing track {index}/{len(ids_to_process)} for re-tagging",
                item=path.name,
            )
            with path_lock(path):
                with session() as s:
                    track = s.get(Track, tid)
                    if (not track or track.protected or track.path != path_str
                            or (folder_id.isdigit() and track.library_folder_id != int(folder_id))):
                        continue
                    if not path.exists():
                        continue
                job = pipeline.enqueue(
                    path,
                    dry_run=use_dry_run,
                    requeue_reviews=True,
                    manual_selection=True,
                )
            pipeline.submit(job.id)
            queued += 1
            ctx.progress(queued, len(ids_to_process), item=path.name)
        return f"{queued} track(s) queued for re-tagging"

    job_id = tasks.run_task("retag", "Re-tag selected tracks", _run)
    return _action_response(request, back, "Selected tracks queued for re-tagging.", job_id=job_id)


def _dry_run_override(mode: str | None, legacy: str | None) -> bool | None:
    """Map the explicit run-mode control; omitted legacy forms inherit default."""
    choices = {"default": None, "preview": True, "write": False}
    if mode is not None:
        try:
            return choices[mode.strip().lower()]
        except KeyError as exc:
            raise ValueError("Choose Use default, Preview only, or Write changes.") from exc
    if legacy is None:
        return None
    value = legacy.strip().lower()
    if value in {"on", "true", "1", "preview"}:
        return True
    if value in {"off", "false", "0", "write"}:
        return False
    raise ValueError("Choose Use default, Preview only, or Write changes.")


@app.post("/library/tracks/{track_id}/delete")
def library_track_delete(
    track_id: int, request: Request, _: None = Depends(require_auth),
    folder_id: str = Form(""), q: str = Form(""), page: int = Form(1),
    page_size: int = Form(50), sort: str = Form("album"), dir: str = Form("asc"),
):
    """Remove a Track row from the library DB. The file on disk is untouched.

    Useful for "stuck" entries whose file was moved or deleted outside
    dragontag; a re-scan re-adds anything still on disk.
    """
    with session() as s:
        track = s.get(Track, track_id)
        if not track:
            raise HTTPException(404)
        name = Path(track.path).name
        back = _library_return_url(
            folder_id or track.library_folder_id, q, page, page_size, sort, dir
        )
        # Detach any jobs referencing this track so the FK doesn't dangle.
        for j in s.exec(select(Job).where(Job.track_id == track_id)).all():
            j.track_id = None
            s.add(j)
        s.delete(track)
        s.commit()
    return _toast_response(back, f"Removed {name} from the library list (file not touched).")


def _existing_albums() -> list[dict[str, Any]]:
    """Distinct albums already in the library, for the edit-modal album picker.

    Deduped on ``mb_album_id`` when present, else ``(album, album_artist)`` —
    a plain SELECT DISTINCT over every column would surface the same album
    more than once if its tracks disagree on disc/track totals or MB ids.
    """
    with session() as s:
        rows = s.exec(
            select(
                Track.album,
                Track.album_artist,
                Track.mb_album_id,
                Track.mb_release_group_id,
                Track.disc_total,
                Track.track_total,
            )
            .where(Track.album.is_not(None))
            .distinct()
            .order_by(Track.album_artist, Track.album)
        ).all()
    seen: set[Any] = set()
    albums = []
    for r in rows:
        key = r[2] or (r[0], r[1])
        if key in seen:
            continue
        seen.add(key)
        albums.append({
            "album": r[0], "album_artist": r[1], "mb_album_id": r[2],
            "mb_release_group_id": r[3], "disc_total": r[4], "track_total": r[5],
        })
    return albums


@app.get("/library/tracks/{track_id}/edit", response_class=HTMLResponse)
def library_track_edit_modal(
    track_id: int, request: Request, _: None = Depends(require_auth),
    folder_id: str | None = None, q: str = "", page: int = 1, page_size: int = 50,
    sort: str = "album", dir: str = "asc",
):
    """HTMX partial: the per-track edit menu (manual tags, MB/AcoustID pull,
    protect-from-overwrite, synced lyrics, link-to-album) opened by clicking
    a track title."""
    with session() as s:
        track = s.get(Track, track_id)
        if not track:
            raise HTTPException(404)
        track_folder_id = track.library_folder_id
    if not _is_htmx(request):
        selected_folder = folder_id if folder_id and folder_id.isdigit() else track_folder_id
        return RedirectResponse(
            _library_return_url(selected_folder, q, page, page_size, sort, dir, track_id),
            status_code=303,
        )
    return templates.TemplateResponse(request, "_track_edit_modal.html", {
        "request": request, "t": track, "albums": _existing_albums(),
        "folder_id": folder_id or track_folder_id, "q": q, "page": page,
        "page_size": page_size, "sort": sort, "dir": dir,
    })


@app.get("/musicbrainz/cover-preview/{release_id}")
def musicbrainz_cover_preview(
    release_id: str, _: None = Depends(require_auth),
):
    """Same-origin, size-capped front-cover thumbnail by validated release MBID."""
    if not re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", release_id):
        raise HTTPException(404)
    from .tagging.coverart import fetch_preview_for_release
    try:
        cover = fetch_preview_for_release(release_id)
    except Exception as exc:
        log.info("cover preview unavailable for release %s: %s", release_id, exc)
        raise HTTPException(502, "Cover preview unavailable") from exc
    if not cover:
        raise HTTPException(404, "No cover preview available")
    return Response(
        cover.data, media_type=cover.mime,
        headers={"Cache-Control": "private, max-age=300"},
    )


@app.post("/library/tracks/{track_id}/edit")
def library_track_edit_save(
    track_id: int,
    request: Request,
    _: None = Depends(require_auth),
    title: str = Form(""),
    artist: str = Form(""),
    album: str = Form(""),
    album_artist: str = Form(""),
    track_num: str = Form(""),
    track_total: str = Form(""),
    disc_num: str = Form(""),
    disc_total: str = Form(""),
    folder_id: str = Form(""),
    q: str = Form(""),
    page: int = Form(1),
    page_size: int = Form(50),
    sort: str = Form("album"),
    dir: str = Form("asc"),
):
    """Save a manual tag correction — updates only these fields on disk,
    leaving the rest of the file's tags (genres, dates, MB ids, lyrics)
    untouched, then refreshes the denormalized Track row to match."""
    from .tagging.partial import write_basic_tags

    def _int(v: str) -> int | None:
        return int(v) if v.strip().isdigit() else None

    with session() as s:
        track = s.get(Track, track_id)
        if not track:
            raise HTTPException(404)
        selected_folder = folder_id if folder_id.isdigit() else track.library_folder_id
        back = _library_return_url(selected_folder, q, page, page_size, sort, dir, track_id)
        p = Path(track.path)
        if not p.exists():
            request.state.library_form_values = {
                "title": title, "artist": artist, "album": album, "album_artist": album_artist,
                "track_num": track_num, "track_total": track_total,
                "disc_num": disc_num, "disc_total": disc_total,
            }
            request.state.library_action_error = f"{p.name}: file not found on disk."
            response = library(request, None, folder_id=str(selected_folder or ""), q=q, page=page,
                               page_size=page_size, sort=sort, dir=dir, track_id=str(track_id))
            response.status_code = 422
            return response
        fields = dict(
            title=title.strip() or None,
            artist=artist.strip() or None,
            album=album.strip() or None,
            album_artist=album_artist.strip() or None,
            track=_int(track_num),
            track_total=_int(track_total),
            disc=_int(disc_num),
            disc_total=_int(disc_total),
        )
        try:
            # clear_blanks: the modal pre-fills every field, so a blank is a
            # deliberate clear — the file tag must go too, or the next scan
            # would resurrect it and silently undo the edit.
            # path_lock: this is an in-place file mutation, serialized against
            # the ingest worker / organizer / revert like every other mutator.
            from .library.filelock import path_lock
            with path_lock(p):
                write_basic_tags(p, **fields, clear_blanks=True)
        except Exception as e:
            request.state.library_form_values = {
                "title": title, "artist": artist, "album": album, "album_artist": album_artist,
                "track_num": track_num, "track_total": track_total,
                "disc_num": disc_num, "disc_total": disc_total,
            }
            request.state.library_action_error = f"{p.name}: tag write failed: {e}"
            response = library(request, None, folder_id=str(selected_folder or ""), q=q, page=page,
                               page_size=page_size, sort=sort, dir=dir, track_id=str(track_id))
            response.status_code = 422
            return response
        track.title = fields["title"]
        track.artist = fields["artist"]
        track.album = fields["album"]
        track.album_artist = fields["album_artist"]
        track.track_num = fields["track"]
        track.track_total = fields["track_total"]
        track.disc_num = fields["disc"]
        track.disc_total = fields["disc_total"]
        s.add(track)
        s.commit()
        folder_id = track.library_folder_id
    return _toast_response(back, f"Tags updated for {p.name}.")


@app.post("/library/tracks/{track_id}/link-album")
def library_track_link_album(
    track_id: int,
    request: Request,
    _: None = Depends(require_auth),
    mb_album_id: str = Form(""),
    album: str = Form(""),
    album_artist: str = Form(""),
    album_index: int | None = Form(None),
    folder_id: str = Form(""),
    q: str = Form(""),
    page: int = Form(1),
    page_size: int = Form(50),
    sort: str = Form("album"),
    dir: str = Form("asc"),
):
    """Inherit album-shared fields from an existing library album onto this
    track — for an orphan/mistagged single that actually belongs to an album
    the user already has. Looks up a representative track of the chosen
    album (preferring ``mb_album_id``, else the ``album``/``album_artist``
    pair) and copies its album-level fields onto both the file and the
    denormalized Track row. The track's own title/artist/track number are
    left untouched."""
    from .tagging.partial import write_album_link_tags

    with session() as s:
        track = s.get(Track, track_id)
        if not track:
            raise HTTPException(404)
        back = _library_return_url(folder_id or track.library_folder_id, q, page, page_size, sort, dir, track_id)
        if album_index is not None:
            albums = _existing_albums()
            if album_index < 0 or album_index >= len(albums):
                return _toast_response(back, "Choose an album from the list.", "error")
            choice = albums[album_index]
            mb_album_id = choice["mb_album_id"] or ""
            album = choice["album"] or ""
            album_artist = choice["album_artist"] or ""
        query = select(Track)
        if mb_album_id.strip():
            query = query.where(Track.mb_album_id == mb_album_id.strip())
        elif album.strip():
            query = query.where(Track.album == album.strip(), Track.album_artist == (album_artist.strip() or None))
        else:
            return _toast_response(back, "Pick an album first.", "error")
        rep = s.exec(query).first()
        if not rep:
            return _toast_response(back, "Album not found.", "error")
        p = Path(track.path)
        if not p.exists():
            return _toast_response(back, f"{p.name}: file not found on disk.", "error")
        fields = dict(
            album=rep.album,
            album_artist=rep.album_artist,
            disc_total=rep.disc_total,
            track_total=rep.track_total,
            mb_album_id=rep.mb_album_id,
            mb_release_group_id=rep.mb_release_group_id,
        )
        try:
            from .library.filelock import path_lock
            with path_lock(p):
                write_album_link_tags(p, **fields)
        except Exception as e:
            return _toast_response(back, f"{p.name}: tag write failed: {e}", "error")
        track.album = fields["album"]
        track.album_artist = fields["album_artist"]
        track.disc_total = fields["disc_total"]
        track.track_total = fields["track_total"]
        track.mb_album_id = fields["mb_album_id"]
        track.mb_release_group_id = fields["mb_release_group_id"]
        s.add(track)
        s.commit()
    return _toast_response(back, f"Linked {p.name} to album.")


@app.post("/library/tracks/{track_id}/protect")
def library_track_protect_toggle(
    track_id: int, request: Request, _: None = Depends(require_auth),
    return_folder_id: str = Form("", alias="folder_id"), q: str = Form(""), page: int = Form(1),
    page_size: int = Form(50), sort: str = Form("album"), dir: str = Form("asc"),
):
    """Toggle overwrite protection for one track.

    Sets ``Track.protected`` (so library batch actions in actions.py skip it)
    and mirrors the path into ``scan_exclude_files`` for scanner/watcher filtering.
    Bulk and selected re-tag also check ``Track.protected`` directly, so the capped
    filter list is not their only guard.
    """
    from .library.filelock import path_lock
    while True:
        with session() as s:
            track = s.get(Track, track_id)
            if not track:
                raise HTTPException(404)
            path_str = track.path
            p = Path(path_str)
        with path_lock(p):
            with session() as s:
                track = s.get(Track, track_id)
                if not track:
                    raise HTTPException(404)
                if track.path != path_str:
                    continue
                track.protected = not track.protected
                s.add(track)
                s.commit()
                now_protected = track.protected
                path_str = track.path
                folder_id = track.library_folder_id
            break
    if now_protected:
        def _add(cur):
            excluded = list(cur.scan_exclude_files)
            if path_str not in excluded:
                excluded.append(path_str)
            return {"scan_exclude_files": excluded[-500:]}
        store().transact(_add)
    else:
        def _remove(cur):
            excluded = list(cur.scan_exclude_files)
            if path_str in excluded:
                excluded.remove(path_str)
            return {"scan_exclude_files": excluded}
        store().transact(_remove)

    msg = "Protected from overwrite." if now_protected else "Protection removed."
    return _toast_response(_library_return_url(return_folder_id or folder_id, q, page, page_size, sort, dir, track_id), msg)


@app.post("/library/tracks/{track_id}/identify", response_class=HTMLResponse)
def library_track_identify(track_id: int, request: Request, _: None = Depends(require_auth)):
    """AcoustID fingerprint lookup (falling back to a plain MB text search on
    the track's current tags) — renders the same candidate-picker list used
    by the manual search box, into the track-edit modal."""
    from .identify.relookup import candidates_for_file

    with session() as s:
        track = s.get(Track, track_id)
        if not track:
            raise HTTPException(404)
    p = Path(track.path)
    cands = []
    if p.exists():
        cands, _ = candidates_for_file(
            p, title=track.title, artist=track.artist, album=track.album, limit=10
        )
    return templates.TemplateResponse(request, "_track_mb_results.html", {
        "request": request, "track_id": track_id, "searched": True,
        "cands": [
            {
                "recording_id": c.recording_id, "release_id": c.release_id, "score": c.score,
                "title": c.raw_recording.get("title", ""),
                "artist": c.raw_recording.get("artist-credit-phrase", ""),
                "album": c.raw_release.get("title", ""),
            } for c in cands
        ],
    })


@app.get("/library/tracks/{track_id}/mb-search", response_class=HTMLResponse)
def library_track_mb_search(
    track_id: int,
    request: Request,
    _: None = Depends(require_auth),
    title: str = "",
    artist: str = "",
    album: str = "",
    mbid: str = "",
):
    """HTMX partial: manual MusicBrainz search from the track-edit modal."""
    search_error = None
    try:
        if mbid.strip():
            cands = mbq.candidates_from_mbid(mbid.strip(), title_hint=title or None)
            searched = True
        else:
            cands = mbq.search_candidates(title=title, artist=artist or None, album=album or None, limit=10, raise_on_error=True) if title.strip() else []
            searched = bool(title.strip())
    except Exception as e:
        log.warning("track mb-search failed: %s", e)
        cands, searched = [], True
        search_error = "MusicBrainz search failed — network error. Try again."
    return templates.TemplateResponse(request, "_track_mb_results.html", {
        "request": request, "track_id": track_id, "searched": searched,
        "search_error": search_error,
        "cands": [
            {
                "recording_id": c.recording_id, "release_id": c.release_id, "score": c.score,
                "title": c.raw_recording.get("title", ""),
                "artist": c.raw_recording.get("artist-credit-phrase", ""),
                "album": c.raw_release.get("title", ""),
            } for c in cands
        ],
    })


@app.post("/library/tracks/{track_id}/apply-match")
def library_track_apply_match(
    track_id: int,
    request: Request,
    _: None = Depends(require_auth),
    pick: str = Form(default=""),
    manual_recording_id: str = Form(default=""),
    manual_release_id: str = Form(default=""),
    folder_id: str = Form(default=""),
    q: str = Form(default=""),
    page: int = Form(1),
    page_size: int = Form(50),
    sort: str = Form("album"),
    dir: str = Form("asc"),
):
    """Write the chosen MusicBrainz recording/release onto this file in place
    (tags + cover art) and refresh its Track row. The file is not moved —
    this is a metadata correction for a file already in the library."""
    rec = rel = ""
    if "|" in pick:
        p_rec, _, p_rel = pick.partition("|")
        rec, rel = p_rec.strip(), p_rel.strip()
    rec = rec or manual_recording_id.strip()
    rel = rel or manual_release_id.strip()
    if not rec or not rel:
        return _toast_response(_library_return_url(folder_id or None, q, page, page_size, sort, dir, track_id), "Pick a match first.", "error")

    with session() as s:
        track = s.get(Track, track_id)
        if not track:
            raise HTTPException(404)
        folder_id = folder_id or track.library_folder_id

    from .library.retag import apply_match
    ok, msg = apply_match(track_id, rec, rel)
    return _toast_response(
        _library_return_url(folder_id, q, page, page_size, sort, dir, track_id), msg, "success" if ok else "error"
    )


@app.post("/library/tracks/{track_id}/fetch-lyrics")
def library_track_fetch_lyrics(
    track_id: int,
    request: Request,
    _: None = Depends(require_auth),
    next: str = Form(default=""),
):
    """Fetch the best configured lyrics for this one track.

    ``next`` optionally overrides the redirect target so pages other than the
    Library (the Completions page's per-row button) return to themselves;
    only local paths are honored.
    """
    with session() as s:
        track = s.get(Track, track_id)
        if not track:
            raise HTTPException(404)
        folder_id = track.library_folder_id
        filename = Path(track.path).name

    back = _safe_ui_return_url(
        next, _library_return_url(folder_id, track_id=track_id)
    )
    from .library.actions import fetch_lyrics_for_track

    def _run(ctx):
        ctx.phase("Fetching and embedding lyrics", item=filename)
        return fetch_lyrics_for_track(track_id, ctx=ctx)

    job_id = tasks.run_task(
        "fetch_lyrics",
        f"Fetch lyrics ({filename})",
        _run,
    )
    return _toast_response(
        back,
        f"Lyrics fetch started for {filename} — track it on the Jobs page.",
        job_id=job_id,
    )


@app.post("/library/fetch-lyrics")
def library_fetch_lyrics(
    request: Request,
    _: None = Depends(require_auth),
    folder_id: int = Form(...),
):
    """Fetch and embed lyrics for all tracks in a folder without re-tagging."""
    from .library.actions import fetch_lyrics_for_folder

    def _run(ctx):
        ctx.phase("Fetching and embedding lyrics for eligible tracks", item=f"folder {folder_id}")
        return fetch_lyrics_for_folder(folder_id, ctx=ctx)

    job_id = tasks.run_task("fetch_lyrics", f"Fetch lyrics (folder {folder_id})", _run)
    return _action_response(request, _library_tools_url(folder_id), "Lyrics fetch queued.", job_id=job_id)


@app.post("/library/actions")
async def library_actions_run(
    request: Request,
    _: None = Depends(require_auth),
    folder_id: int = Form(...),
):
    """Queue each selected helper/report as its own concurrent background job."""
    from .library.actions import LIBRARY_ACTIONS

    form = await request.form()
    requested = list(dict.fromkeys(form.getlist("action_keys")))
    selected = [(key, LIBRARY_ACTIONS[key]) for key in requested if key in LIBRARY_ACTIONS]
    back = "/library/tools?" + urlencode({"folder_id": folder_id})
    with session() as s:
        if not s.get(LibraryFolder, folder_id):
            return _action_response(request, back, "That library folder is unavailable.", "error")
    if not selected:
        return _action_response(request, back, "Select at least one library action.", "error")

    queued_ids = []
    for key, (label, _description, fn) in selected:
        def _run(ctx, action=fn, operation=label):
            ctx.phase(f"{operation} for library folder {folder_id}", item=f"folder {folder_id}")
            return action(folder_id, ctx=ctx)

        queued_ids.append(tasks.run_task(
            key,
            f"{label} (folder {folder_id})",
            _run,
        ))
    count = len(selected)
    return _action_response(
        request, back,
        f"Queued {count} library action(s). Open the linked job or Activity for status.",
        job_id=queued_ids[0],
    )


@app.post("/library/tag-advisories")
def library_tag_advisories(
    request: Request,
    _: None = Depends(require_auth),
    folder_id: int = Form(...),
):
    """Re-evaluate advisory rating from existing embedded lyrics."""
    from .library.actions import tag_advisories_for_folder

    def _run(ctx):
        ctx.phase("Re-evaluating advisory ratings from embedded lyrics", item=f"folder {folder_id}")
        return tag_advisories_for_folder(folder_id, ctx=ctx)

    job_id = tasks.run_task("tag_advisories", f"Tag advisories (folder {folder_id})", _run)
    return _action_response(request, _library_tools_url(folder_id), "Advisory tagging queued.", job_id=job_id)


@app.post("/library/fix-genres")
def library_fix_genres(
    request: Request,
    _: None = Depends(require_auth),
    folder_id: int = Form(...),
    section: str = Form("genres"),
    page: int = Form(1),
    page_size: int = Form(50),
):
    """Backfill missing genres from MusicBrainz for tracks that have none."""
    from .library.actions import fix_genres_for_folder

    def _run(ctx):
        ctx.phase("Fetching MusicBrainz genres for tracks with no genre", item=f"folder {folder_id}")
        return fix_genres_for_folder(folder_id, ctx=ctx)

    job_id = tasks.run_task("fix_genres", f"Fix genres (folder {folder_id})", _run)
    back = f"/completions?{urlencode({'section': section if section in _COMPLETIONS_SECTIONS else 'genres', 'page': max(1, page), 'page_size': page_size if page_size in _LIBRARY_PAGE_SIZES else 50})}"
    return _action_response(request, back, "Genre backfill queued.", job_id=job_id)


@app.post("/library/fetch-covers")
def library_fetch_covers(
    request: Request,
    _: None = Depends(require_auth),
    folder_id: int = Form(...),
    section: str = Form("covers"),
    page: int = Form(1),
    page_size: int = Form(50),
):
    """Fetch and embed cover art for tracks that have MB IDs."""
    from .library.actions import fetch_covers_for_folder

    def _run(ctx):
        ctx.phase("Fetching and embedding cover art for eligible tracks", item=f"folder {folder_id}")
        return fetch_covers_for_folder(folder_id, ctx=ctx)

    job_id = tasks.run_task("fetch_covers", f"Fetch covers (folder {folder_id})", _run)
    back = f"/completions?{urlencode({'section': section if section in _COMPLETIONS_SECTIONS else 'covers', 'page': max(1, page), 'page_size': page_size if page_size in _LIBRARY_PAGE_SIZES else 50})}"
    return _action_response(request, back, "Cover-art fetch queued.", job_id=job_id)


@app.post("/library/extract-covers")
def library_extract_covers(request: Request, _: None = Depends(require_auth), folder_id: int = Form(...)):
    from .library.actions import extract_embedded_covers

    def _run(ctx):
        ctx.phase("Extracting embedded cover art into album folders", item=f"folder {folder_id}")
        return extract_embedded_covers(folder_id, ctx=ctx)

    job_id = tasks.run_task("extract_covers", f"Extract embedded covers (folder {folder_id})", _run)
    return _action_response(request, _library_tools_url(folder_id), "Embedded-cover extraction queued.", job_id=job_id)


@app.post("/library/replaygain")
def library_replaygain(request: Request, _: None = Depends(require_auth), folder_id: int = Form(...)):
    from .library.actions import recompute_replaygain

    def _run(ctx):
        ctx.phase("Analyzing audio and writing ReplayGain tags", item=f"folder {folder_id}")
        return recompute_replaygain(folder_id, ctx=ctx)

    job_id = tasks.run_task("replaygain", f"Recompute ReplayGain (folder {folder_id})", _run)
    return _action_response(request, _library_tools_url(folder_id), "ReplayGain queued (requires rsgain or loudgain).", job_id=job_id)


@app.post("/library/verify-integrity")
def library_verify_integrity(request: Request, _: None = Depends(require_auth), folder_id: int = Form(...)):
    from .library.actions import verify_integrity

    def _run(ctx):
        ctx.phase("Reading audio files to verify integrity", item=f"folder {folder_id}")
        return verify_integrity(folder_id, ctx=ctx)

    job_id = tasks.run_task("verify_integrity", f"Verify integrity (folder {folder_id})", _run)
    return _action_response(request, _library_tools_url(folder_id), "File-integrity check queued.", job_id=job_id)


@app.post("/library/find-missing-tracks")
def library_find_missing_tracks(
    request: Request, _: None = Depends(require_auth), folder_id: int = Form(...),
    page: int = Form(1), page_size: int = Form(50),
):
    from .library.actions import find_missing_tracks

    def _run(ctx):
        ctx.phase("Comparing local albums with MusicBrainz tracklists", item=f"folder {folder_id}")
        return find_missing_tracks(folder_id, ctx=ctx)

    job_id = tasks.run_task("find_missing_tracks", f"Find missing tracks (folder {folder_id})", _run)
    back = f"/completions?{urlencode({'section': 'missing-tracks', 'page': max(1, page), 'page_size': page_size if page_size in _LIBRARY_PAGE_SIZES else 50})}"
    return _action_response(request, back, "Incomplete-album comparison queued.", job_id=job_id)


@app.post("/library/incomplete/{album_id}/complete")
def library_complete_album(
    album_id: int,
    request: Request,
    _: None = Depends(require_auth),
    page: int = Form(1),
    page_size: int = Form(50),
):
    back = f"/completions?{urlencode({'section': 'missing-tracks', 'page': max(1, page), 'page_size': page_size if page_size in _LIBRARY_PAGE_SIZES else 50})}"
    if not album_completion.configured():
        return _action_response(
            request, back, "Album completion is disabled or not configured.", "error"
        )
    with session() as s:
        album = s.get(IncompleteAlbum, album_id)
        if (
            not album
            or album.library_folder_id is None
            or album.stale
            or not album.inventory_complete
            or not album.release_tracks_json
            or not any(slot.get("status") == "missing" for slot in album.release_tracks_json)
        ):
            return _action_response(
                request,
                back,
                "This album has no fresh, definite missing slots. Refresh Library Health first.",
                "error",
            )
        folder_id, release_id, title = (
            album.library_folder_id, album.mb_album_id, album.album
        )
    try:
        job_id = album_completion.queue(folder_id, release_id, title)
    except Exception:
        log.exception("failed to queue album completion for %s", release_id)
        return _action_response(
            request, back, "Album completion could not be queued; check the configuration.", "error"
        )
    return _action_response(
        request,
        back,
        "Album completion queued. Downloads are staged and passed through the normal ingest and Review gates.",
        job_id=job_id,
    )


@app.post("/library/find-duplicates")
def library_find_duplicates(request: Request, _: None = Depends(require_auth), folder_id: int = Form(...)):
    from .library.actions import find_duplicates

    def _run(ctx):
        ctx.phase("Comparing indexed tracks to find duplicate groups", item=f"folder {folder_id}")
        return find_duplicates(folder_id, ctx=ctx)

    job_id = tasks.run_task("find_duplicates", f"Find duplicates (folder {folder_id})", _run)
    return _action_response(request, _library_tools_url(folder_id), "Duplicate report queued; no files are changed.", job_id=job_id)


@app.post("/library/prune")
def library_prune(request: Request, _: None = Depends(require_auth), folder_id: int = Form(...)):
    if msg := _batch_guard():
        return _action_response(request, _library_tools_url(folder_id), msg, "error")
    from .library.actions import prune_library

    def _run(ctx):
        ctx.phase("Removing known junk files and empty directories", item=f"folder {folder_id}")
        return prune_library(folder_id, ctx=ctx)

    job_id = tasks.run_task("prune", f"Prune junk & empty folders (folder {folder_id})", _run)
    return _action_response(
        request, _library_tools_url(folder_id),
        "Prune queued: known junk will be deleted, dead-folder leftovers quarantined, "
        "and empty directories removed. Audio is never moved or deleted.",
        job_id=job_id,
    )


@app.post("/library/cleanup")
def library_cleanup(
    request: Request,
    _: None = Depends(require_auth),
    folder_id: int = Form(...),
    apply: str | None = Form(None),
):
    """Report (default) or apply library cleanup: merge edition-suffix twin
    folders, dedupe covers, quarantine dead folders/leftovers. Nothing deleted."""
    from .library.actions import cleanup_library
    do_apply = bool(apply)
    if do_apply and (msg := _batch_guard()):
        return _action_response(request, _library_tools_url(folder_id), msg, "error")
    mode = "apply" if do_apply else "report"

    def _run(ctx):
        phase = (
            "Merging eligible folders and quarantining leftovers"
            if do_apply else "Building the non-mutating library cleanup report"
        )
        ctx.phase(phase, item=f"folder {folder_id}")
        return cleanup_library(folder_id, ctx=ctx, apply=do_apply)

    job_id = tasks.run_task("cleanup", f"Library cleanup [{mode}] (folder {folder_id})", _run)
    return _action_response(
        request, _library_tools_url(folder_id),
        "Cleanup queued: eligible folders may be merged and leftovers quarantined; no audio is deleted."
        if do_apply else "Cleanup report queued; no files are changed.",
        job_id=job_id,
    )


@app.post("/library/scan-health")
def library_scan_health(
    request: Request, _: None = Depends(require_auth), folder_id: int = Form(...),
    section: str = Form("covers"), page: int = Form(1), page_size: int = Form(50),
):
    """Refresh the Completions page's covers/genres snapshot (read-only)."""
    from .library.actions import scan_health

    def _run(ctx):
        ctx.phase("Scanning tracks for cover and genre findings", item=f"folder {folder_id}")
        return scan_health(folder_id, ctx=ctx)

    job_id = tasks.run_task("health_scan", f"Health scan (folder {folder_id})", _run)
    section = section if section in {"covers", "genres"} else "covers"
    back = f"/completions?{urlencode({'section': section, 'page': max(1, page), 'page_size': page_size if page_size in _LIBRARY_PAGE_SIZES else 50})}"
    return _action_response(request, back, f"Cover/genre snapshot refresh queued for folder {folder_id}.", job_id=job_id)


@app.post("/library/validate-tags")
def library_validate_tags(
    request: Request, _: None = Depends(require_auth), folder_id: int = Form(...),
):
    from .library.actions import validate_tags

    def _run(ctx):
        ctx.phase("Reading tags and validating indexed tracks", item=f"folder {folder_id}")
        return validate_tags(folder_id, ctx=ctx)

    job_id = tasks.run_task("validate_tags", f"Validate tags (folder {folder_id})", _run)
    return _action_response(request, _library_tools_url(folder_id), "Tag validation queued; report only.", job_id=job_id)


def _batch_guard() -> str | None:
    """Refuse a new batch while another background task is running.

    Batches move files around; two running at once on the same folder could
    race. Ingest jobs are fine — the pipeline worker is independent — and so
    is a running "retag" job: it only *enqueues* ingest rows (the file work
    happens in the pipeline worker, which this guard already ignores).
    """
    with session() as s:
        running = s.exec(select(Job).where(
            Job.status == JobStatus.running,
            Job.kind.not_in(["ingest", "retag"]),
        )).first()
    if running:
        return f"'{running.original_name}' is still running — wait for it to finish first."
    return None


@app.get("/library/incomplete")
def library_incomplete_redirect(request: Request, _: None = Depends(require_auth)):
    """The old Incomplete tab lives on the Completions page now."""
    return RedirectResponse("/completions#missing-tracks", status_code=308)


@app.post("/library/incomplete/{row_id}/delete")
def library_incomplete_delete(
    row_id: int, request: Request, _: None = Depends(require_auth),
    page: int = Form(1), page_size: int = Form(50),
):
    from .models import IncompleteAlbum
    with session() as s:
        row = s.get(IncompleteAlbum, row_id)
        if row:
            s.delete(row)
            s.commit()
    return _toast_response(
        f"/completions?{urlencode({'section': 'missing-tracks', 'page': max(1, page), 'page_size': page_size if page_size in _LIBRARY_PAGE_SIZES else 50})}",
        "Dismissed finding.",
    )


# ---------------------------------------------------------------------------
# Completions page — library-health report
# ---------------------------------------------------------------------------

# Section name -> fragment template. Live sections query the DB on render;
# snapshot sections read rows refreshed by background jobs (find_missing_tracks
# for IncompleteAlbum, scan_health for HealthItem).
_COMPLETIONS_SECTIONS = {
    "missing-tracks": "_completions_missing_tracks.html",
    "duplicates": "_completions_duplicates.html",
    "no-lyrics": "_completions_no_lyrics.html",
    "covers": "_completions_covers.html",
    "genres": "_completions_genres.html",
    "untagged": "_completions_untagged.html",
    "tag-problems": "_completions_tag_problems.html",
}


def _completions_counts() -> dict:
    """Cheap summary counts for the Completions tile row."""
    from .models import HealthItem, IncompleteAlbum
    with session() as s:
        total = s.exec(select(func.count(Track.id))).one() or 0
        with_lyrics = s.exec(
            select(func.count(Track.id)).where(Track.has_lyrics == True)  # noqa: E712
        ).one() or 0
        untagged = s.exec(
            select(func.count(Track.id)).where(
                or_(Track.mb_track_id.is_(None), Track.mb_album_id.is_(None))
            )
        ).one() or 0
        incomplete = s.exec(select(func.count(IncompleteAlbum.id))).one() or 0
        missing_cover = s.exec(
            select(func.count(HealthItem.id)).where(HealthItem.category == "missing_cover")
        ).one() or 0
        missing_genre = s.exec(
            select(func.count(HealthItem.id)).where(HealthItem.category == "missing_genre")
        ).one() or 0
        health_checked_at = s.exec(select(func.max(HealthItem.checked_at))).one()
        incomplete_checked_at = s.exec(select(func.max(IncompleteAlbum.checked_at))).one()
        no_lyrics = total - with_lyrics

        from .library.actions import duplicate_groups, tag_problems
        from .library.duplicate_management import filter_ignored_duplicate_groups
        tracks = s.exec(select(Track)).all()
        dup_groups = filter_ignored_duplicate_groups(duplicate_groups(tracks))
        problems = tag_problems(tracks)

    def pct(part: int) -> int:
        return int(round(100 * part / total)) if total else 100

    return {
        "total": total,
        "no_lyrics": no_lyrics,
        "lyrics_pct": pct(with_lyrics),
        "untagged": untagged,
        "tagged_pct": pct(total - untagged),
        "incomplete": incomplete,
        "missing_cover": missing_cover,
        "covers_pct": pct(total - missing_cover),
        "missing_genre": missing_genre,
        "genres_pct": pct(total - missing_genre),
        "dup_groups": len(dup_groups),
        "dup_files": sum(len(g) for g in dup_groups),
        "tag_problems": len(problems),
        "health_checked_at": health_checked_at,
        "incomplete_checked_at": incomplete_checked_at,
    }


@app.get("/completions", response_class=HTMLResponse)
def completions(
    request: Request, _: None = Depends(require_auth),
    section: str = "missing-tracks", page: int = 1, page_size: int = 50,
):
    """Library Health index and the one selected server-rendered report."""
    section = section if section in _COMPLETIONS_SECTIONS else "missing-tracks"
    page = max(1, page)
    if page_size not in _LIBRARY_PAGE_SIZES:
        page_size = 50
    with session() as s:
        folders = s.exec(
            select(LibraryFolder).order_by(LibraryFolder.priority, LibraryFolder.id)
        ).all()
    report_response = completions_section(section, request, None, page, page_size)
    return templates.TemplateResponse(request, "completions.html", {
        "request": request,
        "counts": _completions_counts(),
        "folders": folders,
        "sections": list(_COMPLETIONS_SECTIONS),
        "section": section,
        "page": page,
        "page_size": page_size,
        "report_html": report_response.body.decode("utf-8"),
        "active_page": "health",
    })


@app.get("/completions/section/{name}", response_class=HTMLResponse)
def completions_section(
    name: str,
    request: Request,
    _: None = Depends(require_auth),
    page: int = 1,
    page_size: int = 50,
):
    """HTMX fragment: one Completions section, paginated."""
    from .models import HealthItem, IncompleteAlbum
    template = _COMPLETIONS_SECTIONS.get(name)
    if template is None:
        raise HTTPException(404)
    page = max(1, page)
    if page_size not in _LIBRARY_PAGE_SIZES:
        page_size = 50
    offset = (page - 1) * page_size
    ctx: dict[str, Any] = {"request": request, "name": name, "page": page,
                           "page_size": page_size, "page_sizes": _LIBRARY_PAGE_SIZES}

    with session() as s:
        folders = s.exec(
            select(LibraryFolder).order_by(LibraryFolder.priority, LibraryFolder.id)
        ).all()
        ctx["folders"] = folders
        ctx["folder_labels"] = {f.id: (f.label or f.path) for f in folders}
        ctx["album_completion_enabled"] = album_completion.configured()

        if name == "missing-tracks":
            total = s.exec(select(func.count(IncompleteAlbum.id))).one() or 0
            ctx["rows"] = s.exec(
                select(IncompleteAlbum)
                .order_by(IncompleteAlbum.artist, IncompleteAlbum.album)
                .offset(offset).limit(page_size)
            ).all()
            ctx["eligible_completion_count"] = len({
                (album.library_folder_id, album.mb_album_id)
                for album in s.exec(select(IncompleteAlbum)).all()
                if _album_can_complete(album)
            })
        elif name in ("covers", "genres"):
            cat = "missing_cover" if name == "covers" else "missing_genre"
            total = s.exec(
                select(func.count(HealthItem.id)).where(HealthItem.category == cat)
            ).one() or 0
            ctx["rows"] = s.exec(
                select(HealthItem).where(HealthItem.category == cat)
                .order_by(HealthItem.path, HealthItem.id)
                .offset(offset).limit(page_size)
            ).all()
        elif name == "no-lyrics":
            cond = Track.has_lyrics == False  # noqa: E712
            total = s.exec(select(func.count(Track.id)).where(cond)).one() or 0
            ctx["rows"] = s.exec(
                select(Track).where(cond)
                .order_by(Track.album_artist, Track.album, Track.track_num, Track.id)
                .offset(offset).limit(page_size)
            ).all()
        elif name == "untagged":
            cond = or_(Track.mb_track_id.is_(None), Track.mb_album_id.is_(None))
            total = s.exec(select(func.count(Track.id)).where(cond)).one() or 0
            ctx["rows"] = s.exec(
                select(Track).where(cond)
                .order_by(Track.album_artist, Track.album, Track.track_num, Track.id)
                .offset(offset).limit(page_size)
            ).all()
        elif name == "duplicates":
            from .library.actions import duplicate_album_groups, duplicate_groups
            from .library.duplicate_management import filter_ignored_duplicate_groups
            tracks = s.exec(select(Track)).all()
            groups = filter_ignored_duplicate_groups(duplicate_groups(tracks))
            total = len(groups)
            ctx["groups"] = groups[offset:offset + page_size]
            ctx["album_groups"] = duplicate_album_groups(tracks)[:25]
        else:  # tag-problems
            from .library.actions import tag_problems
            tracks = s.exec(select(Track)).all()
            problems = tag_problems(tracks)
            total = len(problems)
            ctx["rows"] = problems[offset:offset + page_size]

    ctx["total"] = total
    ctx["total_pages"] = max(1, (total + page_size - 1) // page_size)
    return templates.TemplateResponse(request, template, ctx)


_COMPLETIONS_FIX_SECTIONS = {"no-lyrics", "covers", "genres", "untagged"}


def _completions_fix_track_ids(
    issue: str, page: int, page_size: int, track_id: int | None = None,
    requested_track_ids: list[int] | None = None,
) -> list[int]:
    """Resolve a row on the current page or recheck the IDs submitted by that page."""
    from .models import HealthItem

    offset = (page - 1) * page_size

    with session() as s:
        if requested_track_ids is not None:
            requested = list(dict.fromkeys(requested_track_ids))
            if not requested or len(requested) > page_size:
                return []
            if issue == "no-lyrics":
                eligible = set(s.exec(
                    select(Track.id).where(
                        Track.id.in_(requested), Track.has_lyrics == False,  # noqa: E712
                    )
                ).all())
            elif issue == "untagged":
                eligible = set(s.exec(
                    select(Track.id).where(
                        Track.id.in_(requested),
                        or_(Track.mb_track_id.is_(None), Track.mb_album_id.is_(None)),
                    )
                ).all())
            else:
                category = "missing_cover" if issue == "covers" else "missing_genre"
                eligible = set(s.exec(
                    select(HealthItem.track_id).where(
                        HealthItem.category == category,
                        HealthItem.track_id.in_(requested),
                    )
                ).all())
            return [tid for tid in requested if tid in eligible]

        if issue == "no-lyrics":
            stmt = select(Track.id).where(Track.has_lyrics == False)  # noqa: E712
            stmt = stmt.order_by(
                Track.album_artist, Track.album, Track.track_num, Track.id,
            )
            page_ids = [tid for tid in s.exec(
                stmt.offset(offset).limit(page_size)
            ).all() if tid is not None]
            return [track_id] if track_id in page_ids else []

        if issue == "untagged":
            stmt = select(Track.id).where(
                or_(Track.mb_track_id.is_(None), Track.mb_album_id.is_(None))
            )
            stmt = stmt.order_by(
                Track.album_artist, Track.album, Track.track_num, Track.id,
            )
            page_ids = [tid for tid in s.exec(
                stmt.offset(offset).limit(page_size)
            ).all() if tid is not None]
            return [track_id] if track_id in page_ids else []

        category = "missing_cover" if issue == "covers" else "missing_genre"
        stmt = select(HealthItem.track_id).where(
            HealthItem.category == category,
        )
        stmt = stmt.order_by(HealthItem.path, HealthItem.id).offset(offset).limit(page_size)
        page_ids = list(dict.fromkeys(
            tid for tid in s.exec(stmt).all() if tid is not None
        ))
        return [track_id] if track_id in page_ids else []


def _completions_all_fix_track_ids(issue: str) -> list[int]:
    """Select every current finding for one health issue, across all pages."""
    from .models import HealthItem

    with session() as s:
        if issue == "no-lyrics":
            stmt = select(Track.id).where(Track.has_lyrics == False).order_by(Track.id)  # noqa: E712
        else:
            category = "missing_cover" if issue == "covers" else "missing_genre"
            stmt = (
                select(HealthItem.track_id)
                .where(HealthItem.category == category, HealthItem.track_id.is_not(None))
                .order_by(HealthItem.track_id)
            )
        return list(dict.fromkeys(tid for tid in s.exec(stmt).all() if tid is not None))


def _run_completions_fix(issue: str, track_ids: tuple[int, ...], ctx) -> dict:
    """Run only the selected health issue for the supplied track IDs."""
    from .library import actions
    from .library.filelock import path_lock

    if issue == "no-lyrics":
        fetched = 0
        outcomes: dict[str, int] = {}
        for i, track_id in enumerate(track_ids, 1):
            ctx.check_cancelled()
            ctx.phase(
                f"Fetching lyrics for track {i}/{len(track_ids)}",
                item=f"track {track_id}",
            )
            try:
                outcome = actions.fetch_lyrics_for_track(
                    track_id, ctx=ctx, only_missing=True,
                )
                outcomes[outcome] = outcomes.get(outcome, 0) + 1
                if outcome == "fetched":
                    fetched += 1
            except tasks.TaskCancelled:
                raise
            except Exception as exc:
                log.exception("completions: lyrics fetch failed for track %s", track_id)
                ctx.log(f"Lyrics fetch failed for track {track_id}: {exc}")
            ctx.progress(i, len(track_ids))
        for outcome, count in sorted(outcomes.items()):
            if outcome != "fetched":
                ctx.log(f"Lyrics not fetched: {count} track(s) {outcome.replace('_', ' ')}.")
        ctx.log(f"Lyrics fetched for {fetched}/{len(track_ids)} track(s)")
        return {"processed": len(track_ids), "fetched": fetched}

    if issue == "untagged":
        queued = 0
        for i, track_id in enumerate(track_ids, 1):
            ctx.check_cancelled()
            ctx.progress(i, len(track_ids))
            with session() as s:
                track = s.get(Track, track_id)
                if not track or (track.mb_track_id and track.mb_album_id):
                    continue
                path_str = track.path
            path = Path(path_str)
            ctx.phase(
                f"Queueing untagged track {i}/{len(track_ids)} for re-tagging",
                item=path.name,
            )
            with path_lock(path):
                with session() as s:
                    track = s.get(Track, track_id)
                    if (not track or track.protected or track.path != path_str
                            or (track.mb_track_id and track.mb_album_id) or not path.is_file()):
                        continue
                job = pipeline.enqueue(
                    path, requeue_reviews=True, manual_selection=True,
                )
            pipeline.submit(job.id)
            queued += 1
            ctx.progress(i, len(track_ids), item=path.name)
        ctx.log(f"{queued} track(s) queued for re-tagging")
        return {"processed": len(track_ids), "queued": queued}

    if issue == "covers":
        from .config import settings
        from .tagging.coverart import fetch_for_release, fetch_for_release_group
        from .tagging.partial import write_cover
        from .library.mover import write_cover_jpg

        fetched = 0
        for i, track_id in enumerate(track_ids, 1):
            ctx.check_cancelled()
            ctx.progress(i, len(track_ids))
            with session() as s:
                track = s.get(Track, track_id)
                if not track:
                    ctx.log(f"Cover skipped for track {track_id}: track no longer exists.")
                    continue
                path_str = track.path
                mb_album_id, mb_rg_id = track.mb_album_id, track.mb_release_group_id
            path = Path(path_str)
            ctx.phase(
                f"Checking and fetching cover art for track {i}/{len(track_ids)}",
                item=path.name,
            )
            try:
                with path_lock(path):
                    blocked = actions._track_mutation_blocked(track_id, path)
                    if blocked:
                        ctx.log(f"Cover skipped for {path}: {blocked.replace('_', ' ')}.")
                        continue
                    sidecar_exists = actions._find_cover(path.parent)
                    if sidecar_exists or actions._read_embedded_picture(path)[0]:
                        _resolve_health_findings(
                            "missing_cover", track_id, path.parent if sidecar_exists else None,
                        )
                        ctx.log(f"Cover skipped for {path}: cover art is already present.")
                        continue
                cover = fetch_for_release(mb_album_id) if mb_album_id else None
                if not cover and mb_rg_id and settings().cover_allow_release_group_fallback:
                    cover = fetch_for_release_group(mb_rg_id)
                ctx.check_cancelled()
                if not cover:
                    if not mb_album_id and not mb_rg_id:
                        ctx.log(f"Cover not found for {path}: no MusicBrainz release or release-group ID.")
                    elif mb_rg_id and not settings().cover_allow_release_group_fallback:
                        ctx.log(
                            f"Cover not found for {path}: no release-specific art; "
                            "release-group fallback is disabled in Settings."
                        )
                    else:
                        ctx.log(f"Cover not found for {path}: MusicBrainz has no usable front-cover image.")
                    continue
                ctx.phase(f"Embedding fetched cover art for track {i}/{len(track_ids)}", item=path.name)
                with path_lock(path):
                    blocked = actions._track_mutation_blocked(track_id, path)
                    if blocked:
                        ctx.log(f"Cover skipped for {path}: {blocked.replace('_', ' ')}.")
                        continue
                    sidecar_exists = actions._find_cover(path.parent)
                    if sidecar_exists or actions._read_embedded_picture(path)[0]:
                        _resolve_health_findings(
                            "missing_cover", track_id, path.parent if sidecar_exists else None,
                        )
                        ctx.log(f"Cover skipped for {path}: cover art appeared while fetching.")
                        continue
                    write_cover(path, cover.data, cover.mime)
                    sidecar = None
                    try:
                        with path_lock(path.parent / "cover.jpg"):
                            sidecar = actions._find_cover(path.parent)
                            if not sidecar:
                                sidecar = write_cover_jpg(
                                    path.parent, cover.data,
                                    min_overwrite_pixels=settings().cover_min_overwrite_pixels,
                                    new_width=cover.width,
                                )
                    except Exception as exc:
                        ctx.log(f"Cover was embedded in {path}, but sidecar write failed: {exc}")
                    _resolve_health_findings(
                        "missing_cover", track_id, path.parent if sidecar else None,
                    )
                fetched += 1
                ctx.log(f"Fetched cover art for {path}.")
            except tasks.TaskCancelled:
                raise
            except Exception as exc:
                log.exception("completions: cover fetch failed for %s", path)
                ctx.log(f"Cover fetch failed for {path}: {exc}")
            ctx.progress(i, len(track_ids), item=path.name)
        ctx.log(f"Covers fetched for {fetched}/{len(track_ids)} track(s)")
        return {"processed": len(track_ids), "fetched": fetched}

    from .identify import musicbrainz as mbq
    from .tagging.partial import read_genre, write_genre

    filled = 0
    for i, track_id in enumerate(track_ids, 1):
        ctx.check_cancelled()
        ctx.progress(i, len(track_ids))
        with session() as s:
            track = s.get(Track, track_id)
            if not track:
                ctx.log(f"Genre skipped for track {track_id}: track no longer exists.")
                continue
            path_str = track.path
            mb_track_id, mb_rg_id = track.mb_track_id, track.mb_release_group_id
        path = Path(path_str)
        ctx.phase(
            f"Checking and fetching genres for track {i}/{len(track_ids)}",
            item=path.name,
        )
        try:
            with path_lock(path):
                blocked = actions._track_mutation_blocked(track_id, path)
                if blocked:
                    ctx.log(f"Genre skipped for {path}: {blocked.replace('_', ' ')}.")
                    continue
                if read_genre(path):
                    _resolve_health_findings("missing_genre", track_id)
                    ctx.log(f"Genre skipped for {path}: a genre is already present.")
                    continue
            if not (mb_track_id or mb_rg_id):
                ctx.log(f"Genre not found for {path}: no MusicBrainz recording or release-group ID.")
                continue
            genres: list[str] = []
            if mb_track_id:
                try:
                    ctx.phase(f"Fetching recording genres for track {i}/{len(track_ids)}", item=path.name)
                    rec = mbq.fetch_recording(mb_track_id)
                    genres = mbq.derive_genres(rec.get("tag-list") or [])
                except Exception as exc:
                    log.exception("completions: recording genre lookup failed for %s", path)
                    ctx.log(f"Recording genre lookup failed for {path}: {exc}")
            if not genres and mb_rg_id:
                try:
                    ctx.phase(f"Fetching release-group genres for track {i}/{len(track_ids)}", item=path.name)
                    rg = mbq.fetch_release_group(mb_rg_id)
                    genres = mbq.derive_genres(rg.get("tag-list") or [])
                except Exception as exc:
                    log.exception("completions: release-group genre lookup failed for %s", path)
                    ctx.log(f"Release-group genre lookup failed for {path}: {exc}")
            ctx.check_cancelled()
            if genres:
                with path_lock(path):
                    blocked = actions._track_mutation_blocked(track_id, path)
                    if blocked:
                        ctx.log(f"Genre skipped for {path}: {blocked.replace('_', ' ')}.")
                        continue
                    if read_genre(path):
                        _resolve_health_findings("missing_genre", track_id)
                        ctx.log(f"Genre skipped for {path}: a genre appeared while fetching.")
                        continue
                    ctx.phase(f"Writing fetched genres for track {i}/{len(track_ids)}", item=path.name)
                    write_genre(path, genres)
                    _resolve_health_findings("missing_genre", track_id)
                filled += 1
                ctx.log(f"Filled genres for {path}: {', '.join(genres)}.")
            else:
                ctx.log(f"No usable MusicBrainz genres were found for {path}.")
        except tasks.TaskCancelled:
            raise
        except Exception as exc:
            log.exception("completions: genre fix failed for %s", path)
            ctx.log(f"Genre fix failed for {path}: {exc}")
        ctx.progress(i, len(track_ids), item=path.name)
    ctx.log(f"Genres filled for {filled}/{len(track_ids)} track(s)")
    return {"processed": len(track_ids), "tagged": filled}


def _resolve_health_findings(category: str, track_id: int, directory: Path | None = None) -> None:
    """Remove only findings proven resolved by the just-completed disk check."""
    from .models import HealthItem

    matching = HealthItem.track_id == track_id
    if directory is not None:
        prefix = str(directory).rstrip("/") + "/"
        matching = matching | HealthItem.path.startswith(prefix, autoescape=True)
    with session() as s:
        findings = s.exec(
            select(HealthItem).where(
                HealthItem.category == category,
                HealthItem.track_id.is_not(None),
                matching,
            )
        ).all()
        for finding in findings:
            if finding.track_id == track_id or (
                directory is not None and Path(finding.path).parent == directory
            ):
                s.delete(finding)
        s.commit()


@app.post("/completions/fix/{issue}")
def completions_fix(
    issue: str,
    request: Request,
    _: None = Depends(require_auth),
    track_id: int | None = Form(None),
    track_ids: list[int] = Form(default=[]),
    page_action: str = Form(""),
    page: int = Form(1),
    page_size: int = Form(50),
):
    """Queue a per-row or current-page fix, scoped to one health issue."""
    if issue not in _COMPLETIONS_FIX_SECTIONS:
        raise HTTPException(404)
    page = max(1, page)
    if page_size not in _LIBRARY_PAGE_SIZES:
        page_size = 50
    back = f"/completions?{urlencode({'section': issue, 'page': page, 'page_size': page_size})}"
    if page_action == "1":
        if track_id is not None or not track_ids:
            return _action_response(
                request, back, "Choose tracks from the current report page.", "error",
            )
        ids = _completions_fix_track_ids(
            issue, page, page_size, requested_track_ids=track_ids,
        )
    elif page_action or track_ids or track_id is None:
        return _action_response(
            request, back, "Choose one track or the current report page.", "error",
        )
    else:
        ids = _completions_fix_track_ids(issue, page, page_size, track_id)
    if not ids:
        return _action_response(request, back, "No matching tracks to process.", "error")

    ids = tuple(ids)
    kinds = {
        "no-lyrics": ("fetch_lyrics", "Fetch lyrics"),
        "covers": ("fetch_covers", "Fetch cover art"),
        "genres": ("fix_genres", "Fix genres"),
        "untagged": ("retag", "Re-tag untagged"),
    }
    kind, label = kinds[issue]
    scope = f"page {page}" if page_action else f"track {ids[0]}"
    job_id = tasks.run_task(
        kind, f"{label} ({scope})",
        lambda ctx: _run_completions_fix(issue, ids, ctx),
    )
    return _action_response(
        request, back, f"{label} queued for {len(ids)} track(s).", job_id=job_id,
    )


@app.post("/completions/fix-all/{issue}")
def completions_fix_all(
    issue: str,
    request: Request,
    _: None = Depends(require_auth),
    confirm_all: str = Form(""),
):
    """Queue a missing-only fix for all current findings across report pages."""
    if issue not in {"no-lyrics", "covers", "genres"}:
        raise HTTPException(404)
    back = f"/completions?{urlencode({'section': issue})}"
    if confirm_all != "1":
        return _action_response(
            request, back, "Confirm the all-items action in the report page.", "error",
        )
    ids = _completions_all_fix_track_ids(issue)
    if not ids:
        return _action_response(request, back, "There are no current findings to process.", "error")
    labels = {
        "no-lyrics": ("fetch_lyrics", "Fetch lyrics"),
        "covers": ("fetch_covers", "Fetch covers"),
        "genres": ("fix_genres", "Fix genres"),
    }
    kind, label = labels[issue]
    count = len(ids)
    job_id = tasks.run_task(
        kind,
        f"{label} for all health findings ({count})",
        lambda ctx: _run_completions_fix(issue, tuple(ids), ctx),
        source_path=f"completions:all:{issue}",
        deduplicate=True,
    )
    return _action_response(
        request, back, f"{label} queued for {count} affected track(s) across all pages.",
        job_id=job_id,
    )


def _album_can_complete(album: IncompleteAlbum) -> bool:
    return (
        album.library_folder_id is not None and bool(album.mb_album_id)
        and not album.stale and album.inventory_complete
        and any(slot.get("status") == "missing" for slot in (album.release_tracks_json or []))
    )


def _run_complete_all(album_refs: tuple[tuple[int, int, str, str], ...], ctx) -> dict:
    """Queue eligible releases sequentially, retaining per-release completion jobs."""
    finished = skipped = failed = 0
    for index, (album_row_id, folder_id, release_id, title) in enumerate(album_refs, 1):
        ctx.check_cancelled()
        with session() as s:
            album = s.get(IncompleteAlbum, album_row_id)
            eligible = bool(
                album and album.library_folder_id == folder_id
                and album.mb_album_id == release_id and _album_can_complete(album)
            )
        if not eligible:
            skipped += 1
            ctx.log(f"Skipped {title or release_id}: report row is no longer eligible.")
            ctx.progress(index, len(album_refs), item=title or release_id)
            continue
        try:
            ctx.phase(
                f"Queueing album completion {index}/{len(album_refs)}",
                item=title or release_id,
            )
            child_id = album_completion.queue(folder_id, release_id, title)
        except Exception as exc:
            failed += 1
            ctx.log(f"Could not queue {title or release_id}: {exc}")
            ctx.progress(index, len(album_refs), item=title or release_id)
            continue

        ctx.log(f"Queued album completion for {title or release_id} (job {child_id}).")
        ctx.phase(
            f"Waiting for album completion {index}/{len(album_refs)}",
            item=title or release_id,
        )
        while True:
            # A deduplicated child can predate the batch and has its own Stop control.
            ctx.check_cancelled()
            with session() as s:
                child = s.get(Job, child_id)
                status = child.status if child else None
                error = child.error if child else None
            if status not in _ACTIVE_JOB_STATUSES:
                break
            ctx.progress(index - 1, len(album_refs), item=f"Waiting: {title or release_id}")
            time.sleep(1)
        if status is None:
            failed += 1
            ctx.log(f"Album completion job {child_id} disappeared before finishing.")
        elif status == JobStatus.error:
            failed += 1
            ctx.log(f"Album completion failed for {title or release_id}: {error or 'see job log'}")
        elif status == JobStatus.skipped:
            skipped += 1
            ctx.log(f"Album completion stopped or skipped for {title or release_id}.")
        else:
            finished += 1
            ctx.log(
                f"Album completion job {child_id} finished. Check its log and Activity "
                "to see which tracks entered ingest or Review."
            )
        ctx.progress(index, len(album_refs), item=title or release_id)
    ctx.log(
        f"Complete all finished: {finished} album job(s) finished, "
        f"{skipped} skipped, {failed} failed. Completion does not mean ingest succeeded."
    )
    return {"albums": len(album_refs), "finished": finished, "skipped": skipped, "failed": failed}


@app.post("/library/incomplete/complete-all")
def library_incomplete_complete_all(
    request: Request,
    _: None = Depends(require_auth),
    confirm_all: str = Form(""),
    page: int = Form(1),
    page_size: int = Form(50),
):
    if page_size not in _LIBRARY_PAGE_SIZES:
        page_size = 50
    back = "/completions?" + urlencode({
        "section": "missing-tracks", "page": max(1, page), "page_size": page_size,
    })
    if confirm_all != "1":
        return _action_response(
            request, back, "Confirm the all-albums action in the report page.", "error",
        )
    if not album_completion.configured():
        return _action_response(
            request, back, "Album completion is disabled or not configured.", "error",
        )
    with session() as s:
        albums = s.exec(select(IncompleteAlbum)).all()
    refs_by_release = {
        (album.library_folder_id, album.mb_album_id):
        (album.id, album.library_folder_id, album.mb_album_id, album.album)
        for album in albums
        if album.id is not None and _album_can_complete(album)
    }
    refs = tuple(refs_by_release.values())
    if not refs:
        return _action_response(request, back, "There are no eligible albums to complete.", "error")
    count = len(refs)
    job_id = tasks.run_task(
        "complete_all",
        f"Complete all eligible albums ({count})",
        lambda ctx: _run_complete_all(refs, ctx),
        source_path="completions:missing-tracks:all",
        deduplicate=True,
    )
    return _action_response(
        request, back,
        f"Completion queued for {count} eligible album(s), one at a time. "
        "Stopping this batch prevents later albums from starting; the current album job continues.",
        job_id=job_id,
    )


def _active_duplicate_groups():
    from .library.actions import duplicate_groups
    from .library.duplicate_management import filter_ignored_duplicate_groups

    with session() as s:
        tracks = s.exec(select(Track)).all()
    return filter_ignored_duplicate_groups(duplicate_groups(tracks))


def _duplicate_report_url(page: int, page_size: int) -> str:
    safe_size = page_size if page_size in _LIBRARY_PAGE_SIZES else 50
    page_count = max(1, (len(_active_duplicate_groups()) + safe_size - 1) // safe_size)
    return "/completions?" + urlencode({
        "section": "duplicates", "page": min(max(1, page), page_count),
        "page_size": safe_size,
    })


@app.post("/completions/duplicates/ignore")
def completions_duplicate_ignore(
    request: Request, _: None = Depends(require_auth),
    track_ids: list[int] = Form(default=[]),
    page: int = Form(1), page_size: int = Form(50),
):
    ids = set(track_ids)
    if len(ids) < 2:
        return _action_response(
            request, _duplicate_report_url(page, page_size),
            "Choose a current duplicate group to ignore.", "error",
        )
    group = next(
        (group for group in _active_duplicate_groups()
         if {track.id for track in group} == ids),
        None,
    )
    if not group:
        return _action_response(
            request, _duplicate_report_url(page, page_size),
            "That duplicate group changed; refresh the report before ignoring it.",
            "error",
        )

    from .library.duplicate_management import ignore_duplicate_group
    ignore_duplicate_group(group)
    return _action_response(
        request, _duplicate_report_url(page, page_size),
        "Duplicate group will stay hidden from future reports.",
    )


@app.post("/library/tracks/{track_id}/delete-duplicate")
def library_duplicate_delete(
    track_id: int, request: Request, _: None = Depends(require_auth),
    confirm_delete: str = Form(""),
    expected_path: str = Form(""),
    page: int = Form(1), page_size: int = Form(50),
):
    back = _duplicate_report_url(page, page_size)
    if confirm_delete != "yes":
        return _action_response(
            request, back, "Confirm permanent audio deletion first.", "error",
        )
    group = next(
        (group for group in _active_duplicate_groups()
         if any(track.id == track_id for track in group)),
        None,
    )
    if not group:
        return _action_response(
            request, back,
            "That track is no longer in an active duplicate group.",
            "error",
        )
    track = next(track for track in group if track.id == track_id)
    if track.path != expected_path:
        return _action_response(
            request, back, "Track location changed; refresh the report before deleting.", "error",
        )
    if track.protected:
        return _action_response(
            request, back, "Unprotect this track before deleting it.", "error",
        )
    if msg := _batch_guard():
        return _action_response(request, back, msg, "error")

    from .library.duplicate_management import delete_duplicate_track
    path = track.path

    def _run(ctx):
        ctx.phase("Permanently deleting the confirmed duplicate audio file", item=Path(path).name)
        return delete_duplicate_track(track_id, expected_path=path, ctx=ctx)

    job_id = tasks.run_task(
        "duplicate_delete",
        f"Permanently delete duplicate {Path(path).name}",
        _run,
    )
    with session() as s:
        job = s.get(Job, job_id)
        if job:
            job.source_path = path
            s.add(job)
            s.commit()
    return _action_response(
        request, _duplicate_report_url(1, page_size),
        "Permanent duplicate deletion queued; follow its job log.",
        job_id=job_id,
    )


@app.post("/completions/item/{row_id}/delete")
def completions_item_delete(
    row_id: int, request: Request, _: None = Depends(require_auth),
    section: str = Form("covers"), page: int = Form(1),
    page_size: int = Form(50),
):
    """Dismiss one snapshot health finding (advisory only, never touches files)."""
    from .models import HealthItem
    with session() as s:
        row = s.get(HealthItem, row_id)
        if row:
            s.delete(row)
            s.commit()
    section = section if section in {"covers", "genres"} else "covers"
    back = f"/completions?{urlencode({'section': section, 'page': max(1, page), 'page_size': page_size if page_size in _LIBRARY_PAGE_SIZES else 50})}"
    return _toast_response(back, "Dismissed finding.")


@app.get("/api/mb-search", response_class=HTMLResponse)
def api_mb_search(
    request: Request,
    _: None = Depends(require_auth),
    mb_title: str = "",
    mb_artist: str = "",
    mb_album: str = "",
    mb_mbid: str = "",
    job_id: int = 0,
):
    """HTMX partial: search MusicBrainz from the review page.

    Supports three input modes:
    * a direct MusicBrainz URL / ID (``mbid``) — resolved via
      ``candidates_from_mbid`` (recording → its releases, release → its tracks);
    * title + optional artist + album fields;
    * title only, in which case the job's known artist and album are seeded so
      results stay scoped to the right artist for common titles.
    """
    try:
        return _api_mb_search_inner(request, mb_title, mb_artist, mb_album, mb_mbid, job_id)
    except Exception as e:
        log.warning("mb-search failed: %s", e)
        return templates.TemplateResponse(request, "_mb_search_results.html", {
            "request": request, "job_id": job_id, "cands": [], "searched": True,
            "search_error": "MusicBrainz search failed — network error. Try again.",
        })


def _api_mb_search_inner(request: Request, title: str, artist: str, album: str, mbid: str, job_id: int):
    if mbid.strip():
        cands = mbq.candidates_from_mbid(mbid.strip(), title_hint=title or None)
        searched = True
    else:
        seed_artist = artist.strip() or None
        seed_album = album.strip() or None
        if job_id and not (seed_artist and seed_album):
            with session() as s:
                job = s.get(Job, job_id)
                if job:
                    stored = job.chosen_tags_json or {}
                    stored_artists = stored.get("artists")
                    seed_artist = seed_artist or stored.get("artist_display") or (
                        stored_artists[0]
                        if isinstance(stored_artists, list) and stored_artists else None
                    )
                    seed_album = seed_album or stored.get("album")
        cands = (
            mbq.search_candidates(
                title=title, artist=seed_artist, album=seed_album, limit=10,
                raise_on_error=True,
            )
            if title.strip()
            else []
        )
        searched = bool(title.strip())

    return templates.TemplateResponse(request, "_mb_search_results.html", {
        "request": request,
        "job_id": job_id,
        "cands": [mbq.normalize_candidate_payload(c) for c in cands],
        "searched": searched,
    })


@app.get("/docs", response_class=HTMLResponse)
def docs(request: Request, _: None = Depends(require_auth)):
    return templates.TemplateResponse(request, "docs.html", {"request": request, "active_page": "docs"})


@app.get("/changes", response_class=HTMLResponse)
def changes(request: Request, _: None = Depends(require_auth)):
    """Recent file changes (tag write + move) with a per-row revert action."""
    with session() as s:
        rows = s.exec(select(FileChange).order_by(FileChange.id.desc()).limit(200)).all()
    return templates.TemplateResponse(
        request, "changes.html", {"request": request, "changes": rows, "active_page": "changes"}
    )


@app.post("/changes/{change_id}/revert")
def changes_revert(change_id: int, request: Request, _: None = Depends(require_auth)):
    from .library.revert import revert_change

    ok, message = revert_change(change_id)
    return _toast_response("/changes", message, "success" if ok else "error")


@app.post("/changes/{change_id}/move-back")
def changes_move_back(change_id: int, request: Request, _: None = Depends(require_auth)):
    from .library.revert import move_back

    ok, message = move_back(change_id)
    return _toast_response("/changes", message, "success" if ok else "error")


@app.post("/changes/clear")
def changes_clear(request: Request, _: None = Depends(require_auth)):
    return _toast_response(
        "/changes", "Audit history is permanent; it cannot be cleared here.", "error"
    )


@app.post("/settings/clear-scan-filters")
def settings_clear_scan_filters(request: Request, _: None = Depends(require_auth)):
    """Empty all three scan filter lists (patterns, excluded dirs, excluded files)."""
    cfg = settings()
    n = (
        len(cfg.scan_filter_patterns)
        + len(cfg.scan_exclude_dirs)
        + len(cfg.scan_exclude_files)
    )
    store().update(
        {"scan_filter_patterns": [], "scan_exclude_dirs": [], "scan_exclude_files": []}
    )
    return _toast_response("/settings", f"Cleared {n} scan filter entries.")


# ---------------------------------------------------------------------------
# Schedule
# ---------------------------------------------------------------------------


@app.get("/schedule", response_class=HTMLResponse)
def schedule_page(request: Request, _: None = Depends(require_auth)):
    with session() as s:
        rows = s.exec(select(ScheduledTask).order_by(ScheduledTask.id)).all()
        folders = s.exec(select(LibraryFolder).order_by(LibraryFolder.priority, LibraryFolder.id)).all()
    return templates.TemplateResponse(request, "schedule.html", {
        "request": request,
        "schedules": rows,
        "folders": folders,
        "task_types": scheduler.TASK_TYPES,
        # Cron expressions fire in the display timezone (scheduler._cron_tz),
        # not UTC — tell the user which one so "0 6 * * *" means what it says.
        "tz_name": getattr(_local_tz(), "key", None) or "UTC",
        "active_page": "schedule",
    })


@app.post("/schedule")
def schedule_create(
    request: Request,
    _: None = Depends(require_auth),
    name: str = Form(...),
    cron: str = Form(...),
    task_type: str = Form(...),
    folder_id: str = Form(default=""),
    source_path: str = Form(default=""),
    dry_run: str | None = Form(None),
    apply: str | None = Form(None),
):
    cron = cron.strip()
    if task_type not in scheduler.TASK_TYPES:
        return _toast_response("/schedule", f"Unknown task type: {task_type}", "error")
    if not scheduler.is_valid_cron(cron):
        return _toast_response("/schedule", f"Invalid cron expression: {cron}", "error")
    params: dict = {}
    if task_type in ("scan", "organize", "fetch_lyrics", "fetch_covers", "cleanup"):
        if not folder_id.strip().isdigit():
            return _toast_response("/schedule", "Pick a library folder for this task type.", "error")
        params["folder_id"] = int(folder_id)
    if task_type == "retag":
        if not source_path.strip():
            return _toast_response("/schedule", "A source path is required for re-tag.", "error")
        params["source_path"] = source_path.strip()
        params["dry_run"] = bool(dry_run)
    if task_type == "cleanup":
        params["apply"] = bool(apply)
    with session() as s:
        t = ScheduledTask(
            name=name.strip() or scheduler.TASK_TYPES[task_type],
            cron=cron,
            task_type=task_type,
            params_json=params,
            next_run_at=scheduler.next_run(cron),
        )
        s.add(t)
        s.commit()
    return _toast_response("/schedule", "Schedule created.")


@app.post("/schedule/{task_id}/delete")
def schedule_delete(task_id: int, request: Request, _: None = Depends(require_auth)):
    with session() as s:
        t = s.get(ScheduledTask, task_id)
        if t:
            s.delete(t)
            s.commit()
    return _toast_response("/schedule", "Schedule deleted.")


@app.post("/schedule/{task_id}/toggle")
def schedule_toggle(task_id: int, request: Request, _: None = Depends(require_auth)):
    with session() as s:
        t = s.get(ScheduledTask, task_id)
        if not t:
            raise HTTPException(404)
        t.enabled = not t.enabled
        t.next_run_at = scheduler.next_run(t.cron) if t.enabled else None
        s.add(t)
        s.commit()
        state = "enabled" if t.enabled else "disabled"
    return _toast_response("/schedule", f"Schedule {state}.")


@app.post("/schedule/{task_id}/run-now")
def schedule_run_now(task_id: int, request: Request, _: None = Depends(require_auth)):
    with session() as s:
        t = s.get(ScheduledTask, task_id)
        if not t:
            raise HTTPException(404)
        # Same guard the scheduler tick applies: two concurrent same-kind
        # file-moving batches racing over one folder is exactly what it exists
        # to prevent, and "Run now" must not be a bypass.
        already_running = s.exec(
            select(Job).where(
                Job.kind == t.task_type, Job.status == JobStatus.running
            )
        ).first()
        if already_running is not None:
            return _toast_response(
                "/schedule",
                f"A {t.task_type} task is still running — not starting another.",
                "error",
            )
    try:
        scheduler.run_task_by_type(t)
    except Exception as e:
        return _toast_response("/schedule", f"Run failed: {e}", "error")
    with session() as s:
        row = s.get(ScheduledTask, task_id)
        if row:
            row.last_run_at = now_utc()
            row.last_status = "ok (manual)"
            s.add(row)
            s.commit()
    return _toast_response("/schedule", "Task started — track it on the Jobs page.")


# ---------------------------------------------------------------------------
# Backup / restore
# ---------------------------------------------------------------------------


@app.get("/backup/download")
def backup_download(request: Request, _: None = Depends(require_auth)):
    from .backup import create_backup
    try:
        path = create_backup()
    except Exception as e:
        return _toast_response("/settings", f"Backup failed: {e}", "error")
    return FileResponse(path, media_type="application/gzip", filename=path.name)


@app.post("/backup/restore")
async def backup_restore(
    request: Request,
    _: None = Depends(require_auth),
    bundle: UploadFile = File(...),
):
    from .backup import operation_lock, restore_bundle

    # Refuse while jobs are in flight — the restore swaps the DB underneath them.
    with session() as s:
        active = s.exec(select(func.count(Job.id)).where(
            Job.status.in_(list(_ACTIVE_JOB_STATUSES))
        )).one() or 0
    if active:
        return _toast_response(
            "/settings", f"Refusing to restore while {active} job(s) are active.", "error"
        )

    import tempfile as _tmp
    # Stream to disk in chunks (never load the whole upload into memory) and
    # cap the total so a giant upload can't exhaust memory or disk.
    max_backup = 2 * 1024 * 1024 * 1024  # 2 GiB
    written = 0
    with _tmp.NamedTemporaryFile(suffix=".tar.gz", delete=False) as f:
        tmp_path = Path(f.name)
        while chunk := await bundle.read(1 << 20):
            written += len(chunk)
            if written > max_backup:
                f.close()
                tmp_path.unlink(missing_ok=True)
                return _toast_response(
                    "/settings", "Restore refused: backup exceeds 2 GiB.", "error"
                )
            f.write(chunk)
    try:
        await _restore_request_gate.enter_restore()
        try:
            # Recheck under both gates to close races with jobs and direct mutations.
            with operation_lock():
                with session() as s:
                    active = s.exec(select(func.count(Job.id)).where(
                        Job.status.in_(list(_ACTIVE_JOB_STATUSES))
                    )).one() or 0
                if active:
                    return _toast_response(
                        "/settings", f"Refusing to restore while {active} job(s) are active.", "error"
                    )
                message = restore_bundle(tmp_path)
        finally:
            await asyncio.shield(_restore_request_gate.exit_restore())
    except ValueError as e:
        return _toast_response("/settings", f"Restore refused: {e}", "error")
    finally:
        tmp_path.unlink(missing_ok=True)
    return _toast_response("/settings", message)
