from collections.abc import Generator

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from cjob.config import get_settings

_engine = None
_SessionLocal = None


def _get_engine():
    global _engine
    if _engine is None:
        settings = get_settings()
        _engine = create_engine(
            settings.database_url,
            pool_size=5,
            max_overflow=10,
            pool_pre_ping=True,
        )
    return _engine


def _get_session_factory():
    global _SessionLocal
    if _SessionLocal is None:
        _SessionLocal = sessionmaker(bind=_get_engine())
    return _SessionLocal


def get_session() -> Generator[Session, None, None]:
    """FastAPI dependency: yields a session with auto-commit/rollback."""
    session = _get_session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def lock_namespace(session: Session, namespace: str) -> None:
    """Serialize submissions, resets and the cleanup after a reset in a namespace.

    The lock is held until the transaction ends. Take it before checking the
    jobs, so that the checks see what the previous holder committed. The upsert
    also locks a namespace that has no counter row yet
    (docs/architecture/database.md section 2).
    """
    session.execute(
        text(
            "INSERT INTO user_job_counters (namespace, next_id) "
            "VALUES (:namespace, 1) "
            "ON CONFLICT (namespace) DO UPDATE "
            "SET next_id = user_job_counters.next_id"
        ),
        {"namespace": namespace},
    )


def create_session() -> Session:
    """Create a standalone session for daemon loops (Dispatcher/Watcher).

    Caller is responsible for commit/rollback/close.
    """
    return _get_session_factory()()
