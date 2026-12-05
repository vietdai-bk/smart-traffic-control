from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.core.config import settings


class Base(DeclarativeBase):
    pass


def normalize_url(url: str) -> str:
    """Chuỗi Supabase/Postgres dạng postgres:// hoặc postgresql:// → dùng driver psycopg 3."""
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


database_url = normalize_url(settings.database_url)
_is_sqlite = database_url.startswith("sqlite")
if _is_sqlite:
    from pathlib import Path

    db_path = database_url.replace("sqlite:///", "")
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)

engine = create_engine(
    database_url,
    # Postgres: tắt prepared statement để chạy được qua pooler của Supabase (PgBouncer chế độ transaction).
    # Có timeout để CSDL treo không làm đứng vòng lặp 10 Hz điều khiển đèn (nó ghi CSDL trên event loop).
    connect_args={"check_same_thread": False, "timeout": 30} if _is_sqlite else {
        "prepare_threshold": None, "connect_timeout": 5},
    pool_pre_ping=True,
)

if _is_sqlite:

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_conn, _):  # pragma: no cover - driver hook
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()


SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def get_db() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def session_scope() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
