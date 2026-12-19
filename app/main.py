import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api.account_routes import router as account_router
from app.api.admin_routes import router as admin_router
from app.api.auth_routes import router as auth_router
from app.api.chat_routes import router as chat_router
from app.api.employee_routes import router as employee_router
from app.api.media_routes import router as media_router
from app.api.notification_routes import router as notification_router
from app.api.hrm_routes import router as hrm_router
from app.api.team_routes import router as team_router
from app.api.time_routes import router as time_router
from app.api.attendance_routes import router as attendance_router
from app.api.oversight_routes import router as oversight_router
from app.api.project_routes import router as project_router
from app.api.evaluation_routes import router as evaluation_router
from app.api.presence_routes import router as presence_router
from app.api.push_routes import router as push_router
from app.api.weekly_routes import admin_router as weekly_admin_router
from app.api.weekly_routes import employee_router as weekly_employee_router
from app.api.weekly_routes import holiday_router
from app.api.weekly_routes import leave_router
from app.bootstrap import ensure_google_credentials
from app.config import settings
from app.database import SessionLocal, init_db
from app.services.scheduler import start_scheduler, stop_scheduler
from app.services.sync import seed_database

logging.basicConfig(level=logging.DEBUG if settings.debug else logging.INFO)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    import threading
    import time

    started = time.perf_counter()
    ensure_google_credentials()
    init_db()
    settings.upload_path.mkdir(parents=True, exist_ok=True)
    (settings.upload_path / "profile").mkdir(parents=True, exist_ok=True)
    (settings.upload_path / "tasks").mkdir(parents=True, exist_ok=True)

    if settings.should_seed:
        db = SessionLocal()
        try:
            seed_database(db)
            logger.info("Database seeded (development mode)")
        finally:
            db.close()
    else:
        logger.info("Database seed skipped (production mode)")

    def _after_listen():
        from app.services.activity_log import run_backfill
        from app.services.scheduler import catch_up_daily_jobs
        from app.services.task_files import purge_expired_task_documents

        db = SessionLocal()
        try:
            run_backfill(db)
            db.commit()
        except Exception:
            db.rollback()
            logger.exception("Activity backfill failed")
        finally:
            db.close()
        db = SessionLocal()
        try:
            removed = purge_expired_task_documents(db)
            db.commit()
            if removed:
                logger.info("Removed %s expired task documents", removed)
        except Exception:
            db.rollback()
            logger.exception("Expired document cleanup failed")
        finally:
            db.close()
        catch_up_daily_jobs()
        from app.services.scheduler import _run_engagement

        _run_engagement()
        from app.services.scheduler import run_project_reminders

        run_project_reminders()

    threading.Thread(target=_after_listen, name="startup-maintenance", daemon=True).start()
    start_scheduler()
    from app.services.keepalive import keepalive_loop

    ping_task = asyncio.create_task(keepalive_loop())
    logger.info("Startup ready in %.0f ms", (time.perf_counter() - started) * 1000)
    try:
        yield
    finally:
        ping_task.cancel()
        stop_scheduler()


app = FastAPI(
    title=settings.app_name,
    lifespan=lifespan,
    docs_url="/docs" if not settings.is_production else None,
    redoc_url="/redoc" if not settings.is_production else None,
)

from app.core.idempotency import IdempotencyMiddleware

app.add_middleware(IdempotencyMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_origin_regex=r"https://vecto-rise-portal-frontend[a-z0-9-]*\.vercel\.app",
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "If-Match", "If-None-Match"],
    expose_headers=["Content-Disposition", "X-Report-Failures", "ETag", "Server-Timing"],
)


@app.middleware("http")
async def security_headers(request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["X-Permitted-Cross-Domain-Policies"] = "none"
    if request.url.path.startswith("/api/media"):
        response.headers["Cache-Control"] = "private, no-store"
    elif request.url.path.startswith("/api/auth"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.middleware("http")
async def safe_get_etag(request, call_next):
    response = await call_next(request)
    if request.method != "GET" or not request.url.path.startswith("/api/") or response.status_code != 200:
        return response
    content_type = response.headers.get("content-type", "")
    if "application/json" not in content_type:
        return response
    import hashlib
    from starlette.responses import Response

    import time

    from app.core.request_timing import current_stats

    body = b""
    serialize_started = time.perf_counter()
    async for chunk in response.body_iterator:
        body += chunk
    stats = current_stats()
    if stats is not None:
        stats["serialize_ms"] = (time.perf_counter() - serialize_started) * 1000
    etag = '"' + hashlib.sha256(body).hexdigest()[:32] + '"'
    headers = {key: value for key, value in response.headers.items() if key.lower() not in {"content-length", "etag", "cache-control"}}
    headers["ETag"] = etag
    headers["Cache-Control"] = "private, max-age=0, must-revalidate"
    incoming = (request.headers.get("if-none-match") or "").strip()
    candidates = {part.strip() for part in incoming.split(",") if part.strip()}
    if etag in candidates or etag.strip('"') in {part.strip('"') for part in candidates}:
        return Response(status_code=304, headers=headers)
    return Response(content=body, status_code=200, headers=headers, media_type=response.media_type)


@app.middleware("http")
async def invalidate_read_caches(request, call_next):
    response = await call_next(request)
    if request.method in {"POST", "PUT", "PATCH", "DELETE"} and request.url.path.startswith("/api/"):
        from app.core.summary_cache import invalidate_summaries

        invalidate_summaries()
        if any(token in request.url.path for token in ("/employees", "/auth/", "/presence/acknowledge", "/notification-email")):
            from app.core.auth_cache import clear_auth_cache

            clear_auth_cache()
        if "/settings" in request.url.path:
            from app.services.settings_service import clear_settings_cache

            clear_settings_cache()
    return response


@app.middleware("http")
async def request_timing(request, call_next):
    import time

    from app.core.request_timing import begin_request, end_request, install_query_timing, log_if_slow, server_timing_header

    install_query_timing()
    stats = begin_request()
    started = time.perf_counter()
    try:
        response = await call_next(request)
        total_ms = (time.perf_counter() - started) * 1000
        response.headers["Server-Timing"] = server_timing_header(stats, total_ms)
        log_if_slow(request.method, request.url.path, response.status_code, stats, total_ms)
        return response
    finally:
        end_request()


app.include_router(account_router)
app.include_router(auth_router)
app.include_router(admin_router)
app.include_router(employee_router)
app.include_router(hrm_router)
app.include_router(chat_router)
app.include_router(notification_router)
app.include_router(media_router)
app.include_router(team_router)
app.include_router(time_router)
app.include_router(oversight_router)
app.include_router(attendance_router)
app.include_router(project_router)
app.include_router(evaluation_router)
app.include_router(presence_router)
app.include_router(push_router)
app.include_router(weekly_employee_router)
app.include_router(weekly_admin_router)
app.include_router(holiday_router)
app.include_router(leave_router)


def _record_error(request: Request, status_code: int, message: str) -> None:
    from app.models.error_report import ErrorReport

    text = " ".join(str(message or "Server error").split())[:500]
    db = SessionLocal()
    try:
        db.add(
            ErrorReport(
                method=request.method[:10],
                path=request.url.path[:300],
                status_code=status_code,
                message=text,
            )
        )
        db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()


def _cors_response(request: Request, status_code: int, detail) -> JSONResponse:
    response = JSONResponse(status_code=status_code, content={"detail": detail})
    origin = request.headers.get("origin")
    if origin and origin in settings.cors_origin_list:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Credentials"] = "true"
        response.headers["Vary"] = "Origin"
    return response


@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, exc: StarletteHTTPException):
    if exc.status_code >= 500:
        _record_error(request, exc.status_code, str(exc.detail))
    return _cors_response(request, exc.status_code, exc.detail)


@app.exception_handler(Exception)
async def unhandled_error(request: Request, exc: Exception):
    logger.exception("Unhandled error on %s %s", request.method, request.url.path)
    _record_error(request, 500, exc.__class__.__name__)
    return _cors_response(request, 500, "Something went wrong")


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/health/ready")
def health_ready():
    from sqlalchemy import text

    from app.core.ready_cache import get_ready, store_ready
    from app.database import engine

    cached = get_ready()
    if cached is True:
        return {"status": "ok"}
    if cached is False:
        return JSONResponse(status_code=503, content={"status": "unavailable"})
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except Exception:
        store_ready(False)
        return JSONResponse(status_code=503, content={"status": "unavailable"})
    store_ready(True)
    return {"status": "ok"}
