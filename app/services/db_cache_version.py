"""Lightweight write-aware database cache version tracking for short-TTL read caches."""
from __future__ import annotations

import re
import sqlite3
import threading
from pathlib import Path

from sqlalchemy import event
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session as SASession
from sqlalchemy.sql.elements import TextClause
from sqlmodel import Session

_lock = threading.Lock()
_business_commit_version = 0
_hooks_registered = False

_monitor_lock = threading.Lock()
_monitor_db_path: str | None = None
_monitor_conn: sqlite3.Connection | None = None
_monitor_last_data_version: int | None = None

_IGNORED_TABLES = frozenset({"runtime_state"})
_IGNORED_DIRTY_ONLY_TABLES = frozenset({"user_sessions"})
_RAW_WRITE_SQL_RE = re.compile(r"\b(?:INSERT|UPDATE|DELETE|REPLACE)\b", re.IGNORECASE)


def _mark_session_dirty(session: SASession) -> None:
    if session.info.get("_business_cache_dirty"):
        return
    session.info["_business_cache_dirty"] = True


def _row_touches_business_table(obj: object, *, is_dirty: bool = False) -> bool:
    table_name = getattr(obj, "__tablename__", None)
    if not isinstance(table_name, str):
        return True
    if table_name in _IGNORED_TABLES:
        return False
    return not (is_dirty and table_name in _IGNORED_DIRTY_ONLY_TABLES)


def _on_before_flush(session: SASession, _flush_context, _instances) -> None:
    if session.info.get("_business_cache_dirty"):
        return
    for is_dirty_collection, collection in (
        (False, session.new),
        (True, session.dirty),
        (False, session.deleted),
    ):
        for obj in collection:
            if is_dirty_collection and not session.is_modified(obj, include_collections=False):
                continue
            if _row_touches_business_table(obj, is_dirty=is_dirty_collection):
                _mark_session_dirty(session)
                return


def _on_after_bulk(execute_state) -> None:
    session = execute_state.session
    if session is None or session.info.get("_business_cache_dirty"):
        return
    statement = execute_state.statement
    if isinstance(statement, TextClause):
        if _RAW_WRITE_SQL_RE.search(statement.text or ""):
            _mark_session_dirty(session)
        return
    if execute_state.is_insert or execute_state.is_update or execute_state.is_delete:
        mapper = getattr(execute_state, "bind_mapper", None)
        table_name = getattr(getattr(mapper, "local_table", None), "name", None)
        if isinstance(table_name, str):
            if table_name in _IGNORED_TABLES:
                return
            if execute_state.is_update and table_name in _IGNORED_DIRTY_ONLY_TABLES:
                return
        _mark_session_dirty(session)


def _on_after_commit(session: SASession) -> None:
    global _business_commit_version
    if session.info.pop("_business_cache_dirty", False):
        with _lock:
            _business_commit_version += 1


def _on_after_rollback(session: SASession) -> None:
    session.info.pop("_business_cache_dirty", None)


def register_db_cache_version_hooks() -> None:
    """Register SQLAlchemy session hooks once to bump version on business commits."""
    global _hooks_registered
    with _lock:
        if _hooks_registered:
            return
        event.listen(SASession, "before_flush", _on_before_flush)
        event.listen(SASession, "do_orm_execute", _on_after_bulk)
        event.listen(SASession, "after_commit", _on_after_commit)
        event.listen(SASession, "after_rollback", _on_after_rollback)
        _hooks_registered = True


def bump_db_cache_version() -> None:
    """Explicitly invalidate all db-versioned in-memory caches."""
    global _business_commit_version
    with _lock:
        _business_commit_version += 1


def can_use_db_cache(db: Session) -> bool:
    """Return False when the session holds uncommitted writes to avoid stale/poisoned caches."""
    return not (
        db.info.get("_business_cache_dirty")
        or db.new
        or db.dirty
        or db.deleted
    )


def _sync_external_sqlite_data_version(db: Session) -> None:
    """Check one dedicated read-only monitor connection for cross-process SQLite writes."""
    global _monitor_conn, _monitor_db_path, _monitor_last_data_version
    try:
        bind = db.get_bind()
        url = getattr(bind, "url", None)
        database = getattr(url, "database", None) if url is not None else None
        if not database or database == ":memory:":
            return
        db_path = str(Path(database).resolve())
    except (OSError, ValueError, RuntimeError, SQLAlchemyError):
        return

    with _monitor_lock:
        try:
            if _monitor_conn is None or _monitor_db_path != db_path:
                if _monitor_conn is not None:
                    try:
                        _monitor_conn.close()
                    except sqlite3.Error:
                        pass
                _monitor_conn = sqlite3.connect(
                    f"{Path(db_path).as_uri()}?mode=ro",
                    uri=True,
                    timeout=0.05,
                    check_same_thread=False,
                )
                _monitor_conn.execute("PRAGMA query_only=ON")
                _monitor_db_path = db_path
                _monitor_last_data_version = int(
                    _monitor_conn.execute("PRAGMA data_version").fetchone()[0]
                )
                return
            current_dv = int(_monitor_conn.execute("PRAGMA data_version").fetchone()[0])
            if _monitor_last_data_version is not None and current_dv != _monitor_last_data_version:
                _monitor_last_data_version = current_dv
                bump_db_cache_version()
            elif _monitor_last_data_version is None:
                _monitor_last_data_version = current_dv
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            if _monitor_conn is not None:
                try:
                    _monitor_conn.close()
                except sqlite3.Error:
                    pass
                _monitor_conn = None
                _monitor_db_path = None
                _monitor_last_data_version = None


def get_db_cache_version(db: Session) -> int:
    """Return a monotonic process-global version bumped on in-process and external writes."""
    if not _hooks_registered:
        register_db_cache_version_hooks()
    _sync_external_sqlite_data_version(db)
    with _lock:
        return _business_commit_version


register_db_cache_version_hooks()
