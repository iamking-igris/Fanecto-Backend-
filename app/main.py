import asyncio
from contextlib import asynccontextmanager, suppress
import logging

from fastapi import FastAPI, WebSocket
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app import __version__
from app.api.v1.endpoints.realtime import live_updates_socket
from app.api.v1.router import api_router
import app.services.realtime  # noqa: F401  registers notification live-event hooks
from app.core.config import get_settings
from app.core.exceptions import FanectoError, fanecto_error_handler
from app.core.logging import setup_logging
from app.database.base import Base
from app.database.session import get_engine
from app.services.rent_cleanup import cleanup_loop
from app.services.google_auth import cleanup_expired_flows
from app.services.email_delivery import email_loop
from app.services.push_delivery import push_loop
from app.services.roommate_service import availability_loop
from app.services.payment_reconciliation import reconciliation_loop
from app.services.security_monitor import monitor_loop, observe
from app.services.database_backup import backup_loop, finish_active
import app.models  # noqa: F401

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI):
    setup_logging()
    settings = get_settings()
    engine = get_engine()
    if settings.database_url.startswith("sqlite"):
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    cleanup = asyncio.create_task(cleanup_loop())
    oauth_cleanup = asyncio.create_task(cleanup_expired_flows())
    reconciliation = asyncio.create_task(reconciliation_loop())
    availability = asyncio.create_task(availability_loop())
    email = asyncio.create_task(email_loop())
    push = asyncio.create_task(push_loop())
    security = asyncio.create_task(monitor_loop())
    backups = asyncio.create_task(backup_loop())
    try:
        yield
    finally:
        for task in (cleanup, oauth_cleanup, reconciliation, availability, email, push, security, backups):
            task.cancel()
        for task in (cleanup, oauth_cleanup, reconciliation, availability, email, push, security, backups):
            with suppress(asyncio.CancelledError):
                await task
        await finish_active()
        await engine.dispose()


def create_app() -> FastAPI:
    settings = get_settings()
    application = FastAPI(
        title="Fanecto API",
        version=__version__,
        docs_url="/docs",
        redoc_url="/redoc",
        lifespan=lifespan,
    )
    application.add_middleware(
        CORSMiddleware,
        allow_origins=settings.effective_cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["Retry-After"],
    )
    application.add_exception_handler(FanectoError, fanecto_error_handler)

    @application.exception_handler(RequestValidationError)
    async def private_auth_validation(request, exc):
        # Pydantic's default error includes the invalid input, potentially a
        # password/token. Preserve field messages but never echo submitted auth data.
        if request.url.path.startswith(settings.api_prefix.rstrip("/") + "/auth/"):
            return JSONResponse(status_code=422, headers={"Cache-Control": "no-store"}, content={
                "detail": [{"loc": list(error["loc"]), "type": error["type"],
                            "msg": "Invalid value"} for error in exc.errors()]
            })
        return await request_validation_exception_handler(request, exc)


    @application.middleware("http")
    async def maintenance_guard(request, call_next):
        from app.core.security import decode_access_token
        from app.database.session import get_session_factory
        from app.services.platform_settings import ensure_loaded, maintenance_blocks

        factory = get_session_factory()
        async with factory() as session:
            try:
                await ensure_loaded(session)
                await session.commit()
            except Exception:
                await session.rollback()
        role = None
        authorization = request.headers.get("authorization") or ""
        if authorization.lower().startswith("bearer "):
            try:
                payload = decode_access_token(authorization.split(" ", 1)[1].strip())
                user_id = payload.get("sub")
                if user_id:
                    from sqlalchemy import select
                    from app.models.user import User

                    async with factory() as session:
                        role = await session.scalar(select(User.role).where(User.id == user_id))
            except Exception:
                role = None
        blocked = maintenance_blocks(request.method, request.url.path, role)
        if blocked:
            return JSONResponse(
                status_code=503,
                content={"error": {"code": "maintenance", "message": blocked, "details": {}}},
            )
        return await call_next(request)

    @application.middleware("http")
    async def security_observer(request, call_next):
        try:
            response = await call_next(request)
        except Exception:
            observe(request.url.path, 500)
            raise
        observe(request.url.path, response.status_code)
        return response

    application.include_router(api_router, prefix=settings.api_prefix)

    @application.websocket("/ws")
    async def websocket_root(websocket: WebSocket):
        await live_updates_socket(websocket, websocket.query_params.get("token"))

    @application.get("/health")
    async def health() -> dict:
        return {"status": "ok", "version": __version__}

    @application.get("/health/database")
    async def database_health() -> JSONResponse:
        try:
            engine = get_engine()
            dialect = engine.url.get_backend_name()
            async with engine.connect() as connection:
                result = await connection.execute(text("SELECT 1"))
                if result.scalar_one() != 1:
                    raise RuntimeError("Unexpected database health-query result")
        except Exception as exc:
            logger.warning(
                "Database health check failed: exception_type=%s",
                type(exc).__name__,
            )
            return JSONResponse(
                status_code=503,
                content={
                    "status": "unhealthy",
                    "database": "disconnected",
                    "provider": "Neon PostgreSQL",
                    "message": "Database connection failed",
                },
            )

        provider = "Neon PostgreSQL" if dialect == "postgresql" else "PostgreSQL"
        return JSONResponse(
            status_code=200,
            content={
                "status": "healthy",
                "database": "connected",
                "provider": provider,
                "message": "Database connection successful",
            },
        )

    @application.get("/ready")
    async def ready() -> dict:
        return {"status": "ready", "environment": settings.environment}

    return application


app = create_app()

