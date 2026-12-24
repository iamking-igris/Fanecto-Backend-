from collections.abc import AsyncGenerator
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings

_engine: AsyncEngine | None = None
_SessionLocal: async_sessionmaker[AsyncSession] | None = None


def normalize_async_database_url(database_url: str) -> str:
    if database_url.startswith("postgresql://"):
        database_url = "postgresql+asyncpg://" + database_url[len("postgresql://") :]

    if database_url.startswith("postgresql+asyncpg://"):
        parsed = urlsplit(database_url)
        query = [
            (key, value)
            for key, value in parse_qsl(parsed.query)
            if key not in {"sslmode", "channel_binding"}
        ]
        database_url = urlunsplit(parsed._replace(query=urlencode(query)))

    return database_url


def get_engine() -> AsyncEngine:
    global _engine, _SessionLocal
    if _engine is None:
        settings = get_settings()
        database_url = normalize_async_database_url(settings.database_url)
        connect_args = {}
        engine_options: dict[str, object] = {
            "echo": False,
            "pool_pre_ping": True,
        }
        if database_url.startswith("sqlite"):
            connect_args = {"check_same_thread": False}
        elif database_url.startswith("postgresql+asyncpg://"):
            connect_args = {"ssl": "require"}
            engine_options.update({"pool_recycle": 300})
        else:
            engine_options.update({"pool_recycle": 300})
        _engine = create_async_engine(
            database_url,
            connect_args=connect_args,
            **engine_options,
        )
        _SessionLocal = async_sessionmaker(_engine, class_=AsyncSession, expire_on_commit=False)
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    get_engine()
    assert _SessionLocal is not None
    return _SessionLocal


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    factory = get_session_factory()
    async with factory() as session:
        try:
            from app.services.platform_settings import ensure_loaded

            await ensure_loaded(session)
            yield session
            await session.commit()
            from app.services.realtime import flush_session_events

            await flush_session_events(session)
        except Exception:
            await session.rollback()
            from app.services.realtime import discard_session_events

            discard_session_events(session)
            raise
