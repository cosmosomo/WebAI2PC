"""Embedded SQLite WAL transaction primitive & named shared-memory fallback (`cosmos_mcp.core.sqlite_wal`).

Pure Python standard-library implementation providing:
1. Standardized WAL connection pragmas (`journal_mode=WAL`, `synchronous=NORMAL`,
   `busy_timeout=5000`, `mmap_size=0` to avoid Windows `.sqlite3-shm` handle leaks,
   and `journal_size_limit=67108864`).
2. `BEGIN IMMEDIATE` write transactions with bounded backoff retry on `SQLITE_BUSY` /
   `SQLITE_LOCKED` and safe `ROLLBACK` on exception or early abort.
3. Optional process-anchored named shared-memory SQLite URI fallback
   (`file:cosmos_mb_<hash>?mode=memory&cache=shared`) when `allow_shared_memory_fallback=True`
   and the target disk `db_path` cannot be created or opened for writing.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Callable, Dict, Iterator, Optional, Set, Type, Union

DEFAULT_WAL_BUSY_TIMEOUT_MS: int = 5000
DEFAULT_JOURNAL_SIZE_LIMIT: int = 67108864

_WAL_STATE_LOCK = threading.RLock()
_INITIALIZED_DISK_SIGNATURES: Set[str] = set()
_SHARED_MEM_ANCHORS: Dict[str, sqlite3.Connection] = {}
_SHARED_MEM_URIS: Dict[str, str] = {}


def is_sqlite_locked_or_busy(exc: BaseException) -> bool:
    """Return True if `exc` indicates a transient `SQLITE_BUSY` or `SQLITE_LOCKED` state."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if code in (getattr(sqlite3, "SQLITE_BUSY", 5), getattr(sqlite3, "SQLITE_LOCKED", 6)):
        return True
    low = str(exc).lower()
    return "locked" in low or "busy" in low


def safe_rollback(conn: Optional[sqlite3.Connection]) -> None:
    """Best-effort rollback of an active explicit SQLite transaction."""
    if conn is None:
        return
    try:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
    except sqlite3.Error:
        pass


def _norm_db_key(db_path: Union[Path, str]) -> str:
    try:
        resolved = Path(db_path).expanduser().resolve()
    except OSError:
        resolved = Path(os.path.abspath(os.path.expanduser(str(db_path))))
    return os.path.normcase(str(resolved))


def _shared_memory_uri_for_key(norm_key: str) -> str:
    path_hash = hashlib.sha256(norm_key.encode("utf-8", errors="replace")).hexdigest()[:16]
    return f"file:cosmos_mb_{path_hash}?mode=memory&cache=shared"


def is_shared_memory_fallback_active(db_path: Union[Path, str]) -> bool:
    """Return True if `db_path` has already degraded to a live shared-memory SQLite database."""
    norm_key = _norm_db_key(db_path)
    with _WAL_STATE_LOCK:
        return norm_key in _SHARED_MEM_ANCHORS


def _apply_disk_wal_pragmas(conn: sqlite3.Connection, busy_timeout_ms: int, *, include_wal_mode: bool = True) -> None:
    eff_ms = max(100, int(busy_timeout_ms))
    if include_wal_mode:
        conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute(f"PRAGMA busy_timeout = {eff_ms};")
    conn.execute("PRAGMA mmap_size = 0;")
    conn.execute(f"PRAGMA journal_size_limit = {DEFAULT_JOURNAL_SIZE_LIMIT};")


class ManagedWalDatabase:
    """Managed SQLite WAL database with bounded `BEGIN IMMEDIATE` retries and optional shared-memory fallback."""

    def __init__(
        self,
        db_path: Union[Path, str],
        *,
        schema_init: Optional[Callable[[sqlite3.Connection], None]] = None,
        busy_timeout_ms: int = DEFAULT_WAL_BUSY_TIMEOUT_MS,
        allow_shared_memory_fallback: bool = False,
        busy_error_cls: Type[sqlite3.OperationalError] = sqlite3.OperationalError,
        row_factory: Optional[Any] = None,
        backoff_base_sec: float = 0.05,
        exponential_backoff: bool = True,
    ) -> None:
        self.db_path: Path = Path(db_path)
        self.schema_init = schema_init
        self.busy_timeout_ms: int = max(100, int(busy_timeout_ms))
        self.allow_shared_memory_fallback: bool = bool(allow_shared_memory_fallback)
        self.busy_error_cls = busy_error_cls
        self.row_factory = row_factory
        self.backoff_base_sec: float = max(0.005, float(backoff_base_sec))
        self.exponential_backoff: bool = bool(exponential_backoff)
        self._norm_key: str = _norm_db_key(self.db_path)

    @property
    def degraded_in_memory(self) -> bool:
        with _WAL_STATE_LOCK:
            return self._norm_key in _SHARED_MEM_ANCHORS

    def _raise_busy_error(self, message: str, cause: sqlite3.OperationalError) -> None:
        if self.busy_error_cls is sqlite3.OperationalError:
            raise cause
        try:
            err = self.busy_error_cls(message, retry_after=1)  # type: ignore[call-arg]
        except TypeError:
            err = self.busy_error_cls(message)
        raise err from cause

    def _open_shared_memory_conn(self) -> sqlite3.Connection:
        timeout_sec = max(1.0, self.busy_timeout_ms / 1000.0)
        with _WAL_STATE_LOCK:
            uri = _SHARED_MEM_URIS.get(self._norm_key)
            if uri is None:
                uri = _shared_memory_uri_for_key(self._norm_key)
                _SHARED_MEM_URIS[self._norm_key] = uri
            if self._norm_key not in _SHARED_MEM_ANCHORS:
                anchor = sqlite3.connect(
                    uri,
                    uri=True,
                    timeout=timeout_sec,
                    isolation_level=None,
                    check_same_thread=False,
                )
                try:
                    anchor.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms};")
                    anchor.execute("PRAGMA synchronous = NORMAL;")
                    if self.schema_init is not None:
                        self.schema_init(anchor)
                except Exception:
                    anchor.close()
                    raise
                _SHARED_MEM_ANCHORS[self._norm_key] = anchor

        conn = sqlite3.connect(
            uri,
            uri=True,
            timeout=timeout_sec,
            isolation_level=None,
        )
        if self.row_factory is not None:
            conn.row_factory = self.row_factory
        conn.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms};")
        return conn

    def _ensure_disk_schema_initialized(self, resolved_db: Path) -> None:
        if self.schema_init is None:
            return
        stat_sig = ""
        if resolved_db.is_file():
            try:
                st = resolved_db.stat()
                stat_sig = f":{st.st_ctime_ns}:{1 if st.st_size > 0 else 0}"
            except OSError:
                stat_sig = ""
        init_key = f"{self._norm_key}{stat_sig}"
        if init_key in _INITIALIZED_DISK_SIGNATURES and resolved_db.is_file():
            return
        with _WAL_STATE_LOCK:
            if init_key in _INITIALIZED_DISK_SIGNATURES and resolved_db.is_file():
                return
            resolved_db.parent.mkdir(parents=True, exist_ok=True)
            timeout_sec = max(1.0, self.busy_timeout_ms / 1000.0)
            init_c = sqlite3.connect(str(resolved_db), timeout=timeout_sec, isolation_level=None)
            try:
                _apply_disk_wal_pragmas(init_c, self.busy_timeout_ms, include_wal_mode=True)
                self.schema_init(init_c)
                try:
                    st_after = resolved_db.stat()
                    post_key = f"{self._norm_key}:{st_after.st_ctime_ns}:{1 if st_after.st_size > 0 else 0}"
                except OSError:
                    post_key = init_key
                _INITIALIZED_DISK_SIGNATURES.add(post_key)
            finally:
                init_c.close()

    def connect(self, *, readonly: bool = False, ensure_schema: bool = True) -> sqlite3.Connection:
        """Open a configured SQLite connection (or shared-memory fallback when enabled)."""
        if self.allow_shared_memory_fallback and self.degraded_in_memory:
            return self._open_shared_memory_conn()

        if readonly and self.db_path.is_file():
            try:
                uri = self.db_path.resolve().as_uri() + "?mode=ro"
                conn_ro = sqlite3.connect(
                    uri,
                    uri=True,
                    timeout=max(1.0, self.busy_timeout_ms / 1000.0),
                    isolation_level=None,
                )
                if self.row_factory is not None:
                    conn_ro.row_factory = self.row_factory
                try:
                    conn_ro.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms};")
                    conn_ro.execute("PRAGMA mmap_size = 0;")
                except sqlite3.Error:
                    pass
                return conn_ro
            except (sqlite3.Error, OSError) as exc:
                if not self.allow_shared_memory_fallback or is_sqlite_locked_or_busy(exc):
                    raise
                return self._open_shared_memory_conn()

        try:
            resolved_db = self.db_path.expanduser().resolve()
            if ensure_schema and self.schema_init is not None:
                self._ensure_disk_schema_initialized(resolved_db)
                had_init = True
            else:
                resolved_db.parent.mkdir(parents=True, exist_ok=True)
                had_init = False

            conn = sqlite3.connect(
                str(resolved_db),
                timeout=max(5.0 if not self.allow_shared_memory_fallback else 1.0, self.busy_timeout_ms / 1000.0),
                isolation_level=None,
            )
            if self.row_factory is not None:
                conn.row_factory = self.row_factory
            try:
                _apply_disk_wal_pragmas(conn, self.busy_timeout_ms, include_wal_mode=(not had_init))
            except sqlite3.Error as pragma_exc:
                if self.allow_shared_memory_fallback and not is_sqlite_locked_or_busy(pragma_exc):
                    conn.close()
                    return self._open_shared_memory_conn()
                if not self.allow_shared_memory_fallback:
                    pass
                else:
                    conn.close()
                    raise
            return conn
        except (sqlite3.Error, OSError) as exc:
            if self.allow_shared_memory_fallback and not (
                is_sqlite_locked_or_busy(exc) and self.db_path.is_file()
            ):
                return self._open_shared_memory_conn()
            raise

    @contextmanager
    def read_conn(self, *, readonly: bool = False) -> Iterator[sqlite3.Connection]:
        """Context manager yielding a managed connection and closing it on exit."""
        try:
            conn = self.connect(readonly=readonly)
        except sqlite3.OperationalError as exc:
            if is_sqlite_locked_or_busy(exc):
                self._raise_busy_error(f"SQLite store busy on connect: {exc}", exc)
            raise
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def immediate_tx(
        self,
        *,
        max_attempts: int = 5,
        connect_fn: Optional[Callable[[], sqlite3.Connection]] = None,
    ) -> Iterator[sqlite3.Connection]:
        """Acquire a `BEGIN IMMEDIATE` transaction with bounded retry and automatic commit/rollback."""
        eff_attempts = max(1, int(max_attempts))
        try:
            conn = connect_fn() if connect_fn is not None else self.connect(readonly=False)
        except sqlite3.OperationalError as exc:
            if is_sqlite_locked_or_busy(exc):
                self._raise_busy_error(f"SQLite store busy on connect: {exc}", exc)
            raise

        try:
            for attempt in range(eff_attempts):
                try:
                    conn.execute("BEGIN IMMEDIATE;")
                    break
                except sqlite3.OperationalError as exc:
                    if is_sqlite_locked_or_busy(exc):
                        if attempt + 1 < eff_attempts:
                            delay = (
                                self.backoff_base_sec * (2 ** attempt)
                                if self.exponential_backoff
                                else self.backoff_base_sec * (attempt + 1)
                            )
                            time.sleep(delay)
                            continue
                        self._raise_busy_error(f"SQLite store busy in transaction: {exc}", exc)
                    raise
            yield conn
            if conn.in_transaction:
                conn.execute("COMMIT;")
        except BaseException:
            safe_rollback(conn)
            raise
        finally:
            conn.close()


__all__ = [
    "DEFAULT_JOURNAL_SIZE_LIMIT",
    "DEFAULT_WAL_BUSY_TIMEOUT_MS",
    "ManagedWalDatabase",
    "is_shared_memory_fallback_active",
    "is_sqlite_locked_or_busy",
    "safe_rollback",
]
