import asyncio
import logging
import time
from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import get_settings


class Base(DeclarativeBase):
    pass


_engine = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None


def get_engine():
    global _engine
    if _engine is None:
        cfg = get_settings()
        _engine = create_async_engine(
            cfg.database_url, pool_pre_ping=True, pool_size=cfg.db_pool_size, max_overflow=cfg.db_max_overflow, pool_recycle=1800,
            # A connection that is silently dropped must become an error after 20 s, not an endless wait (a deploy once sat 13 minutes at start-up).
            connect_args={"timeout": 20},
        )
    return _engine


CONNECT_ATTEMPTS = 4


async def wait_for_database() -> None:
    """Make sure the database answers before the API starts, trying a few times and saying why each try failed. After the last try the error is raised, so the host
    restarts the service and the log shows the reason (instead of a silent hang at 'Waiting for application startup')."""
    from sqlalchemy import text

    log = logging.getLogger("pramaan.startup")
    started = time.monotonic()
    for attempt in range(1, CONNECT_ATTEMPTS + 1):
        try:
            async with get_engine().connect() as conn:
                await conn.execute(text("SELECT 1"))
            log.warning("startup: database ready after %.1f s", time.monotonic() - started)
            return
        except Exception as exc:  # noqa: BLE001
            log.warning("startup: database connection attempt %d/%d failed after %.1f s (%s: %s)", attempt, CONNECT_ATTEMPTS,
                        time.monotonic() - started, type(exc).__name__, " ".join(str(exc).split())[:160])
            if attempt == CONNECT_ATTEMPTS:
                raise
            await asyncio.sleep(3 * attempt)


def get_sessionmaker() -> async_sessionmaker[AsyncSession]:
    global _sessionmaker
    if _sessionmaker is None:
        _sessionmaker = async_sessionmaker(get_engine(), expire_on_commit=False)
    return _sessionmaker


async def get_session() -> AsyncIterator[AsyncSession]:
    async with get_sessionmaker()() as session:
        yield session


async def migrate() -> None:
    """Apply Alembic migrations (additive and idempotent). Runs in a thread: alembic's env.py starts its own loop."""
    import asyncio

    from alembic import command
    from alembic.config import Config

    from app.config import BACKEND_DIR

    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "migrations"))
    await asyncio.to_thread(command.upgrade, cfg, "head")


# Dev-only conveniences. Production schemas are owned by Alembic (backend/migrations): run
# `alembic upgrade head` on deploy (the Dockerfile does) — never rely on create_all there.
async def init_db() -> None:
    """Local dev / tests: enable pgvector, create tables and the plugin views straight from the models.
    Outside local development the schema must already be migrated; we only check that it is."""
    from sqlalchemy import text

    from app import models  # noqa: F401  (register tables)
    from app.public_views import VIEW_SQL

    if not get_settings().is_local:
        logging.getLogger("pramaan.startup").warning("startup: connecting to the database")
        await wait_for_database()
        if get_settings().auto_migrate:
            await migrate()
        async with get_engine().connect() as conn:
            try:
                head = (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one_or_none()
            except Exception as exc:  # noqa: BLE001
                raise RuntimeError("Database is not migrated: run `alembic upgrade head` in backend/ (or set AUTO_MIGRATE=true) before starting the API") from exc
        if head is None:
            raise RuntimeError("Database is not migrated: run `alembic upgrade head` in backend/ (or set AUTO_MIGRATE=true) before starting the API")
        return

    async with get_engine().begin() as conn:
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        await conn.run_sync(Base.metadata.create_all)
        for stmt in LOCAL_PATCHES:
            await conn.execute(text(stmt))
        from app.services.audit import TRIGGER_SQL

        for stmt in TRIGGER_SQL:
            await conn.execute(text(stmt))
        for stmt in VIEW_SQL:
            await conn.execute(text(stmt))
    if get_settings().job_backend == "procrastinate":
        import asyncio

        from app import jobs

        await asyncio.to_thread(jobs.ensure_schema_sync)  # the queue's own tables


# Columns added after a developer's local database was first created (create_all never alters tables).
LOCAL_PATCHES = [
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS totp_secret_enc VARCHAR(300)",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS mfa_enrolled_at TIMESTAMPTZ",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS stepup_until TIMESTAMPTZ",
    "ALTER TABLE review_queue ADD COLUMN IF NOT EXISTS assigned_to UUID",
    "ALTER TABLE review_queue ADD COLUMN IF NOT EXISTS locked_until TIMESTAMPTZ",
    "ALTER TABLE review_queue ADD COLUMN IF NOT EXISTS sla_due_at TIMESTAMPTZ",
    "ALTER TABLE profiles ADD COLUMN IF NOT EXISTS decision_basis VARCHAR(12) NOT NULL DEFAULT ''",
    "ALTER TABLE profiles ADD COLUMN IF NOT EXISTS wikidata_qid VARCHAR(20) NOT NULL DEFAULT ''",
    "ALTER TABLE code_changes ADD COLUMN IF NOT EXISTS run_id UUID",
    "ALTER TABLE outbox ADD COLUMN IF NOT EXISTS kind VARCHAR(30) NOT NULL DEFAULT 'custom'",
    "ALTER TABLE outbox ADD COLUMN IF NOT EXISTS to_email VARCHAR(255) NOT NULL DEFAULT ''",
    "ALTER TABLE outbox ADD COLUMN IF NOT EXISTS error VARCHAR(300) NOT NULL DEFAULT ''",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS email_verified_at TIMESTAMPTZ",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS tokens_valid_after TIMESTAMPTZ",
    "ALTER TABLE certificates ADD COLUMN IF NOT EXISTS status_index INTEGER",
    "CREATE UNIQUE INDEX IF NOT EXISTS certificates_status_index_key ON certificates (status_index)",
]


async def dispose_engine() -> None:
    global _engine, _sessionmaker
    if _engine is not None:
        await _engine.dispose()
    _engine, _sessionmaker = None, None
