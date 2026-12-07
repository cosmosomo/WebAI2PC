from __future__ import annotations

"""
Session card, verified reasoning pads (`推理本`, `think`), and orthogonal cross-session
coordination blackboard (`blackboard`) backed by stdlib SQLite WAL (`mindboard.py`).

Design invariants:
1. Pure Python >=3.9 standard library + `cosmos_mcp.core` ONLY (zero 3rd-party imports,
   zero private host literals, 100% compatible across standalone and multi-session surfaces).
2. Explicit `isolation_level=None` + `BEGIN IMMEDIATE` on all read-modify-write and cursor
   advancement transactions via `ManagedWalDatabase` (with seamless shared-memory fallback).
3. Local files are the sole carrier for document and code bodies — `think` reasoning pads (`推理本`)
   store only source-verified deductions, invariants, and contracts, with per-pad `shared|private`
   visibility, independent `pad_rev`, 10-version ring history (`diff_from_rev`), and 90s `activity`.
4. Dual-cursor isolation (`last_sideband_seq` vs `last_board_seq`): `think` never steals peer inbox
   messages; `blackboard` supports orthogonal `public`/`direct` streams, gap-free `channel_seq`/`pub_seq`,
   `since_seq`/`before_seq` pagination, `concurrent_messages`, caller ACL, `wait_seconds`, and
   `(session_id, pad, rev)` atomic CAS `signoff` with unresolved `challenge` gating.
5. Best-effort, slug-sanitized Markdown mirror generation (`views/<safe_id>.md` & `views/_overview.md`).
"""

import asyncio
import contextlib
from contextlib import contextmanager
from datetime import datetime, timezone
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import tempfile
import threading
import time
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
)

from . import memory as _legacy_wm
from .guard import (
    WorkspaceGuard,
    canonical_realpath,
    default_user_state_dir,
    expand_env_and_tilde,
    redact_sensitive_output,
)
from .sqlite_wal import (
    ManagedWalDatabase,
    is_shared_memory_fallback_active,
    safe_rollback as _safe_rollback,
)

MINDBOARD_SCHEMA_VERSION = 2
DEFAULT_BUSY_TIMEOUT_MS = 5000
MAX_SLOT_CHARS = 16000
MAX_THOUGHT_CHARS = 16000
MAX_POST_CHARS = 12000
MAX_TITLE_CHARS = 200
MAX_SCOPE_CHARS = 1200
MAX_OPEN_QUESTIONS = 50
MAX_REFS = 60
MAX_SLOTS_KEYS = 32
MAX_RECENT_TOOLS = 10
PAD_HISTORY_RING_CAP = 10
ACTIVITY_TTL_SEC = 90.0
MAX_BLACKBOARD_WAIT_SEC = 25.0
BLACKBOARD_POLL_INTERVAL_SEC = 0.25
DEFAULT_PIGGYBACK_MAX_CHARS = 4000
BELL_ACTIVE_WINDOW_SEC = 7200.0
PEER_SNAPSHOT_ACTIVE_WINDOW_SEC = 86400.0
OVERVIEW_DEBOUNCE_SEC = 0.25
PROC_BOOT_EPOCH = time.time()
INFLIGHT_ZOMBIE_TTL_SEC = 900.0
RESUME_IDLE_GAP_SEC = 1200.0
RESUME_COOLDOWN_SEC = 180.0

THINK_ACTIONS: Tuple[str, ...] = ("write", "append", "read", "list", "delete")
PAD_VISIBILITY_MODES: Tuple[str, ...] = ("shared", "private")
BOARD_VISIBILITY_MODES: Tuple[str, ...] = ("public", "direct")
CARD_REFS_SLOT_KEY = "__card_refs"
RESERVED_SLOT_KEYS: FrozenSet[str] = frozenset({"human_decisions", "_pads_meta", "__card_refs"})
PADS_META_KEY = "_pads_meta"
_ABSENT_CONN_KEYS: FrozenSet[str] = frozenset({"", "http", "stdio", "none", "null", "unknown", "default"})
FILE_DIFF_BASE_TOOLS: FrozenSet[str] = frozenset(
    {
        "write_file",
        "edit_file",
        "patch_file",
        "multi_patch",
        "replace_lines",
        "replace_symbol_body",
        "insert_after_symbol",
        "rename_symbol",
        "undo_edit",
        "undo_or_trash",
        "manage_files",
    }
)
_KNOWN_BASE_TOOL_SUFFIXES: FrozenSet[str] = frozenset(
    {
        "get_status",
        "find_files",
        "list_dir",
        "search_code",
        "code_intel",
        "code_outline",
        "get_symbols_overview",
        "find_symbol",
        "find_referencing_symbols",
        "repo_map",
        "read_file",
        "edit_file",
        "patch_file",
        "multi_patch",
        "write_file",
        "replace_lines",
        "replace_symbol_body",
        "insert_after_symbol",
        "rename_symbol",
        "manage_files",
        "trash_file",
        "restore_trash",
        "undo_edit",
        "undo_or_trash",
        "run_command",
        "run_python",
        "bg_command",
        "batch_probe",
        "web_research",
        "workspace_memory",
        "skill_hub",
        "skill_manage",
        "skill_search",
        "skill_load",
        "skill_register",
        "think",
        "blackboard",
    }
)


def parse_bool_arg(val: Any, *, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    if isinstance(val, (int, float)):
        return bool(val)
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off", ""):
        return False
    return default


def _strip_tool_device_prefix(tool_name: str) -> str:
    clean = str(tool_name or "").strip()
    if not clean:
        return ""
    if clean in _KNOWN_BASE_TOOL_SUFFIXES:
        return clean
    if "_" in clean:
        _, rest = clean.split("_", 1)
        if rest in _KNOWN_BASE_TOOL_SUFFIXES:
            return rest
    return clean

MINDBOARD_MODES: Tuple[str, ...] = ("off", "solo", "collab")
MINDBOARD_ISOLATION_MODES: Tuple[str, ...] = ("per_workspace", "global")
SESSION_ID_POLICIES: Tuple[str, ...] = ("auto", "nudge", "required_fast", "strict")
MINDBOARD_SESSION_ID_POLICIES: Tuple[str, ...] = SESSION_ID_POLICIES
MINDBOARD_NEW_SESSION_PERMISSIONS: Tuple[str, ...] = ("inherit", "readonly", "deny")
SESSION_LOCK_MODES: Tuple[str, ...] = ("unlocked", "write_fence", "full_jail")
SESSION_MAX_TIERS: Tuple[str, ...] = ("inherit", "readonly")
SESSION_ISSUED_BY_MODES: Tuple[str, ...] = ("server_minted", "human_preset", "auto")
INSTRUCTIONS_MODES: Tuple[str, ...] = ("off", "on_demand", "proactive")
MINDBOARD_INSTRUCTIONS_MODES: Tuple[str, ...] = INSTRUCTIONS_MODES
PIGGYBACK_MODES: Tuple[str, ...] = ("all_tools", "mindboard_only", "off")
MINDBOARD_PIGGYBACK_MODES: Tuple[str, ...] = PIGGYBACK_MODES
SCOPE_GUARD_MODES: Tuple[str, ...] = ("record_only", "lock_initial")
MINDBOARD_SCOPE_GUARDS: Tuple[str, ...] = SCOPE_GUARD_MODES


class SessionPolicyError(PermissionError, ValueError):
    """Raised when session lock/policy parameters violate enum or global workspace intersection rules."""


class _DefaultInheritTier(str):
    """Sentinel `'inherit'` string distinguishing omitted `max_tier` from explicit `max_tier='inherit'`."""


_DEFAULT_MAX_TIER: str = _DefaultInheritTier("inherit")

_SESSION_EXTRA_COLUMN_DEFS: Tuple[Tuple[str, str], ...] = (
    ("slots_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("issued_by", "TEXT NOT NULL DEFAULT 'auto'"),
    ("custom_label", "TEXT NOT NULL DEFAULT ''"),
    ("display_alias", "TEXT NOT NULL DEFAULT ''"),
    ("role_tag", "TEXT NOT NULL DEFAULT ''"),
    ("default_cwd", "TEXT NOT NULL DEFAULT ''"),
    ("locked_roots_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("lock_mode", "TEXT NOT NULL DEFAULT 'unlocked'"),
    ("max_tier", "TEXT NOT NULL DEFAULT 'inherit'"),
    ("allow_native_shell", "INTEGER NOT NULL DEFAULT 1"),
    ("last_tool", "TEXT NOT NULL DEFAULT ''"),
    ("last_target_path", "TEXT NOT NULL DEFAULT ''"),
)

_BOARD_MESSAGES_EXTRA_COLUMN_DEFS: Tuple[Tuple[str, str], ...] = (
    ("delivered_map_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("acked_map_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("directive_meta_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("priority", "INTEGER NOT NULL DEFAULT 0"),
    ("visibility", "TEXT NOT NULL DEFAULT 'public'"),
    ("channel_seq", "INTEGER NOT NULL DEFAULT 0"),
    ("mentions_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("signoff_json", "TEXT NOT NULL DEFAULT '{}'"),
)

_DELIVERY_CURSORS_EXTRA_COLUMN_DEFS: Tuple[Tuple[str, str], ...] = (
    ("last_board_seq", "INTEGER NOT NULL DEFAULT 0"),
    ("last_sideband_seq", "INTEGER NOT NULL DEFAULT 0"),
    ("activity_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("last_resume_at", "REAL NOT NULL DEFAULT 0"),
    ("last_resume_conn_fp", "TEXT NOT NULL DEFAULT ''"),
)

_VALID_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{2,80}$")
_MENTION_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_.:-])@([A-Za-z0-9_.:-]{2,80})")
_SAFE_SLUG_RE = re.compile(r"^[A-Za-z0-9_-]{2,64}$")
_WIN_RESERVED_NAMES: Set[str] = {
    "con", "prn", "aux", "nul",
    "com1", "com2", "com3", "com4", "com5", "com6", "com7", "com8", "com9",
    "lpt1", "lpt2", "lpt3", "lpt4", "lpt5", "lpt6", "lpt7", "lpt8", "lpt9",
}

_PLACEHOLDER_IDS: Set[str] = {
    "", "default", "session", "session_id", "none", "null", "unknown",
    "n/a", "na", "undefined", "your_id", "your_session_id", "placeholder",
    "anonymous", "anon", "empty", "nil", "nan", "true", "false", "id",
    "cid", "conversation_id", "workspace_id", "current_session", "auto",
    "http", "mcp", "string", "xxx", "?",
}

_BELL_SEEN_LOCK = threading.RLock()
_BELL_SEEN_SEQ_BY_CONN: Dict[Any, int] = {}
_NUDGE_SEEN_CONNS: Set[str] = set()
_SUGGESTED_SID_BY_CONN: Dict[str, str] = {}
_LAST_OVERVIEW_WRITE_MONO: Dict[str, float] = {}
_BOARD_WAITERS_LOCK = threading.Lock()
_BOARD_WAITERS: Dict[str, List[Tuple[asyncio.AbstractEventLoop, asyncio.Event]]] = {}


def _utc_iso(ts: Optional[float] = None) -> str:
    eff = time.time() if ts is None else float(ts)
    return datetime.fromtimestamp(eff, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _redact(text: str, guard: Optional[WorkspaceGuard] = None) -> str:
    if guard is not None:
        return guard.redact_sensitive_output(text)
    return redact_sensitive_output(text)


def mint_session_id(prefix: str = "s") -> str:
    clean_p = re.sub(r"[^A-Za-z0-9_]", "", str(prefix or "s").strip())[:16] or "s"
    return f"{clean_p}-{secrets.token_hex(3)}"


def normalize_session_id(raw: Any, *, allow_new: bool = False) -> Tuple[str, bool, Optional[str]]:
    """
    Validate or mint a `session_id`.
    Returns `(clean_session_id, minted_new, error_message)`.
    """
    if raw is None or isinstance(raw, bool):
        return "", False, "session_id must be a non-empty string (pass 'new' to mint one)."
    s = str(raw).strip()
    if not s:
        return "", False, "session_id cannot be empty (pass 'new' to mint one)."
    low = s.lower()
    if low == "new":
        if allow_new:
            return mint_session_id(), True, None
        return "", False, "session_id='new' is only valid when creating/updating via `think`."
    if low in _PLACEHOLDER_IDS:
        return "", False, f"Invalid placeholder session_id `{s}`; pass your real session ID or 'new'."
    if ".." in s or "/" in s or "\\" in s or not _VALID_SESSION_ID_RE.match(s):
        return (
            "",
            False,
            f"Invalid session_id `{s}`; allowed characters: letters, digits, `_`, `-`, `.`, `:` (2..80 chars, no `..` or slashes).",
        )
    return s, False, None


def extract_usable_caller_id(
    explicit_session_id: Any = "",
    caller: Any = "",
    mcp_session_header: Any = "",
    *,
    allow_transport_fallback: bool = False,
) -> str:
    """Resolve explicit `session_id` > `caller` > optional `Mcp-Session-Id` transport fallback."""
    for cand in (explicit_session_id, caller):
        if cand is None or isinstance(cand, bool):
            continue
        s = str(cand).strip()
        if not s or s.lower() in _PLACEHOLDER_IDS or s.lower() == "new":
            continue
        if ".." not in s and "/" not in s and "\\" not in s and _VALID_SESSION_ID_RE.match(s):
            return s
    if allow_transport_fallback and mcp_session_header and not isinstance(mcp_session_header, bool):
        hdr = str(mcp_session_header).strip()[:48]
        if hdr and hdr.lower() not in _PLACEHOLDER_IDS and _VALID_SESSION_ID_RE.match(hdr):
            return f"mcp-{hdr}" if not hdr.startswith("mcp-") else hdr
    return ""


def safe_view_filename(session_id: str) -> str:
    """Convert a validated `session_id` into a traversal-free, Windows-safe `.md` stem."""
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", session_id.strip())[:52].strip("._") or "session"
    needs_hash = (not _SAFE_SLUG_RE.match(session_id)) or (cleaned.lower() in _WIN_RESERVED_NAMES) or (cleaned != session_id)
    if needs_hash:
        digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:8]
        if cleaned.lower() in _WIN_RESERVED_NAMES:
            cleaned = f"sid_{cleaned}"
        return f"{cleaned}_{digest}.md"
    return f"{cleaned}.md"


def resolve_mindboard_dir(
    *,
    state_root: Optional[Union[Path, str]] = None,
    workspace_root: Optional[Union[Path, str]] = None,
    guard: Optional[WorkspaceGuard] = None,
    isolation: str = "per_workspace",
    explicit_dir: Optional[Union[Path, str]] = None,
) -> Path:
    """Resolve `<state_root>/mindboard` (global), `<state_root>/mindboard/workspaces/<slug>` (per_workspace), or `COSMOS_MINDBOARD_DIR`."""
    if explicit_dir is not None and str(explicit_dir).strip():
        return Path(expand_env_and_tilde(str(explicit_dir).strip())).expanduser().resolve()

    env_dir = (os.environ.get("COSMOS_MINDBOARD_DIR") or "").strip()
    if env_dir:
        return Path(expand_env_and_tilde(env_dir)).expanduser().resolve()

    if state_root is not None and str(state_root).strip():
        base_state = Path(expand_env_and_tilde(str(state_root).strip())).expanduser().resolve()
    elif guard is not None:
        base_state = guard.effective_state_root()
    else:
        base_state = default_user_state_dir().resolve()

    mb_root = base_state / "mindboard"
    eff_iso = str(isolation or "per_workspace").strip().lower()
    if eff_iso == "per_workspace":
        ws_cand: Optional[Path] = None
        if workspace_root is not None and str(workspace_root).strip():
            ws_cand = Path(expand_env_and_tilde(str(workspace_root).strip())).expanduser().resolve()
        elif guard is not None and guard.workspace_roots:
            ws_cand = guard.workspace_roots[0].resolve()
        if ws_cand is not None:
            norm_ws = os.path.normcase(str(ws_cand))
            ws_hash = hashlib.sha256(norm_ws.encode("utf-8")).hexdigest()[:10]
            ws_slug = re.sub(r"[^A-Za-z0-9_-]", "_", ws_cand.name or "root")[:32] or "ws"
            return mb_root / "workspaces" / f"{ws_slug}_{ws_hash}"
    return mb_root


def resolve_mindboard_db_path(
    *,
    state_root: Optional[Union[Path, str]] = None,
    workspace_root: Optional[Union[Path, str]] = None,
    guard: Optional[WorkspaceGuard] = None,
    isolation: str = "per_workspace",
    db_path: Optional[Union[Path, str]] = None,
) -> Path:
    if db_path is not None and str(db_path).strip():
        return Path(expand_env_and_tilde(str(db_path).strip())).expanduser().resolve()
    mb_dir = resolve_mindboard_dir(
        state_root=state_root,
        workspace_root=workspace_root,
        guard=guard,
        isolation=isolation,
    )
    return mb_dir / "mindboard.sqlite3"


def _norm_db_wait_key(db_path: Path) -> str:
    try:
        return os.path.normcase(str(Path(db_path).expanduser().resolve()))
    except OSError:
        return os.path.normcase(os.path.abspath(os.path.expanduser(str(db_path))))


def _notify_board_waiters(db_path: Path) -> None:
    norm_k = _norm_db_wait_key(db_path)
    with _BOARD_WAITERS_LOCK:
        waiters = list(_BOARD_WAITERS.get(norm_k) or ())
    for loop, wake_ev in waiters:
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(wake_ev.set)


def _loads_list(raw: Any) -> List[Any]:
    if not raw:
        return []
    try:
        val = json.loads(str(raw))
        return val if isinstance(val, list) else []
    except Exception:
        return []


def _loads_dict(raw: Any) -> Dict[str, Any]:
    if not raw:
        return {}
    try:
        val = json.loads(str(raw))
        return val if isinstance(val, dict) else {}
    except Exception:
        return {}


def _clean_str_list(
    items: Any,
    *,
    max_items: int,
    max_item_chars: int = 500,
    guard: Optional[WorkspaceGuard] = None,
) -> List[str]:
    if items is None:
        return []
    if isinstance(items, str):
        cand_seq: Sequence[Any] = (
            [x.strip() for x in items.split(",") if x.strip()]
            if "," in items
            else ([items.strip()] if items.strip() else [])
        )
    elif isinstance(items, (list, tuple, set)):
        cand_seq = list(items)
    else:
        cand_seq = [str(items)]
    out: List[str] = []
    seen: Set[str] = set()
    for raw in cand_seq:
        if raw is None or isinstance(raw, bool):
            continue
        s = _redact(str(raw).strip(), guard)[:max_item_chars]
        if s and s not in seen:
            seen.add(s)
            out.append(s)
            if len(out) >= max_items:
                break
    return out


def _row_val(row: Union[sqlite3.Row, Mapping[str, Any]], key: str, default: Any = None) -> Any:
    try:
        val = row[key]
        return default if val is None else val
    except (KeyError, IndexError, TypeError):
        return default


def _dm_pair_key(from_id: str, to_ids: Sequence[str]) -> str:
    parts = sorted({str(from_id or "").strip(), *(str(t or "").strip() for t in to_ids if str(t or "").strip())})
    return "|".join(p for p in parts if p)


def _extract_body_mentions(text: str, *, exclude_sender: str = "") -> List[str]:
    if not text:
        return []
    out: List[str] = []
    seen: Set[str] = set()
    for m in _MENTION_TOKEN_RE.finditer(str(text)):
        cand = m.group(1).rstrip(".:")
        if not cand or cand == exclude_sender:
            continue
        clean_id, _, err = normalize_session_id(cand, allow_new=False)
        if err or not clean_id or clean_id == exclude_sender:
            continue
        if clean_id not in seen:
            seen.add(clean_id)
            out.append(clean_id)
    return out


def _next_channel_seq_in_tx(
    conn: sqlite3.Connection,
    visibility: str,
    sender: str,
    targets: Sequence[str],
) -> int:
    if visibility == "public":
        row = conn.execute("SELECT COALESCE(MAX(channel_seq), 0) FROM board_messages WHERE visibility = 'public';").fetchone()
        return int((row[0] if row is not None else 0) or 0) + 1
    dm_k = _dm_pair_key(sender, targets)
    cand_rows = conn.execute(
        "SELECT from_id, to_ids_json, channel_seq FROM board_messages WHERE visibility = 'direct' AND (from_id = ? OR to_ids_json LIKE ?);",
        (sender, f'%"{sender}"%'),
    ).fetchall()
    max_c = 0
    for r in cand_rows:
        r_from = str(r[0] or "")
        r_to = [str(x) for x in _loads_list(r[1]) if str(x)]
        if _dm_pair_key(r_from, r_to) == dm_k:
            c_val = int(r[2] or 0)
            if c_val > max_c:
                max_c = c_val
    return max_c + 1


def _backfill_legacy_board_messages(conn: sqlite3.Connection) -> None:
    need_row = conn.execute("SELECT 1 FROM board_messages WHERE channel_seq = 0 LIMIT 1;").fetchone()
    if need_row is None:
        return
    rows = conn.execute(
        "SELECT seq, from_id, to_ids_json, visibility, channel_seq, content, reply_to_seq, mentions_json FROM board_messages ORDER BY seq ASC;"
    ).fetchall()
    if not rows:
        return
    author_by_seq: Dict[int, str] = {}
    pub_counter = 0
    dm_counters: Dict[str, int] = {}
    updates: List[Tuple[str, int, str, int]] = []
    for r in rows:
        seq_i = int(r[0] or 0)
        from_s = str(r[1] or "")
        to_list = [str(x) for x in _loads_list(r[2]) if str(x)]
        vis_raw = str(r[3] or "").strip().lower()
        c_seq = int(r[4] or 0)
        body_s = str(r[5] or "")
        rep_seq = r[6]
        ment_list = [str(x) for x in _loads_list(r[7]) if str(x)]
        author_by_seq[seq_i] = from_s

        if c_seq > 0 and vis_raw in ("public", "direct"):
            if vis_raw == "public":
                pub_counter = max(pub_counter, c_seq)
            else:
                dk = _dm_pair_key(from_s, to_list)
                dm_counters[dk] = max(dm_counters.get(dk, 0), c_seq)
            continue

        eff_vis = "direct" if to_list else (vis_raw if vis_raw in ("public", "direct") else "public")
        if eff_vis == "public":
            pub_counter += 1
            new_cseq = pub_counter
        else:
            dk = _dm_pair_key(from_s, to_list)
            dm_counters[dk] = dm_counters.get(dk, 0) + 1
            new_cseq = dm_counters[dk]

        merged_m: List[str] = []
        for mid in [*ment_list, *_extract_body_mentions(body_s, exclude_sender=from_s)]:
            if mid and mid != from_s and mid not in merged_m:
                if eff_vis == "public" or mid in to_list:
                    merged_m.append(mid)
        if rep_seq is not None:
            p_auth = author_by_seq.get(int(rep_seq), "")
            if p_auth and p_auth != from_s and p_auth not in merged_m:
                if eff_vis == "public" or p_auth in to_list:
                    merged_m.append(p_auth)
        updates.append((eff_vis, new_cseq, json.dumps(merged_m, ensure_ascii=False), seq_i))

    if updates:
        conn.executemany(
            "UPDATE board_messages SET visibility = ?, channel_seq = ?, mentions_json = ? WHERE seq = ?;",
            updates,
        )


def _ensure_table_columns(
    conn: sqlite3.Connection,
    table_name: str,
    col_defs: Sequence[Tuple[str, str]],
) -> Set[str]:
    existing_cols = {
        str(col_row[1]).strip().lower()
        for col_row in conn.execute(f"PRAGMA table_info({table_name});").fetchall()
        if len(col_row) > 1
    }
    if not existing_cols:
        return existing_cols
    for col_name, col_ddl in col_defs:
        if col_name.lower() not in existing_cols:
            try:
                conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_ddl};")
                existing_cols.add(col_name.lower())
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc).lower():
                    raise
    return existing_cols


def _ensure_sessions_columns(conn: sqlite3.Connection) -> None:
    """Idempotently migrate legacy `sessions` tables to include all session security/lock columns."""
    _ensure_table_columns(conn, "sessions", _SESSION_EXTRA_COLUMN_DEFS)


def _init_mindboard_schema(init_c: sqlite3.Connection) -> None:
    init_c.execute(
        """
        CREATE TABLE IF NOT EXISTS sessions (
            session_id TEXT PRIMARY KEY,
            title TEXT NOT NULL DEFAULT '',
            initial_scope TEXT NOT NULL DEFAULT '',
            current_scope TEXT NOT NULL DEFAULT '',
            scope_history_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'exploring',
            retention TEXT NOT NULL DEFAULT 'working',
            thought TEXT NOT NULL DEFAULT '',
            associations TEXT NOT NULL DEFAULT '',
            assumptions TEXT NOT NULL DEFAULT '',
            open_questions_json TEXT NOT NULL DEFAULT '[]',
            reader_prediction TEXT NOT NULL DEFAULT '',
            skeleton TEXT NOT NULL DEFAULT '',
            slots_json TEXT NOT NULL DEFAULT '{}',
            refs_json TEXT NOT NULL DEFAULT '[]',
            scope_locked INTEGER NOT NULL DEFAULT 0,
            rev INTEGER NOT NULL DEFAULT 1,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            issued_by TEXT NOT NULL DEFAULT 'auto',
            custom_label TEXT NOT NULL DEFAULT '',
            display_alias TEXT NOT NULL DEFAULT '',
            role_tag TEXT NOT NULL DEFAULT '',
            default_cwd TEXT NOT NULL DEFAULT '',
            locked_roots_json TEXT NOT NULL DEFAULT '[]',
            lock_mode TEXT NOT NULL DEFAULT 'unlocked',
            max_tier TEXT NOT NULL DEFAULT 'inherit',
            allow_native_shell INTEGER NOT NULL DEFAULT 1,
            last_tool TEXT NOT NULL DEFAULT '',
            last_target_path TEXT NOT NULL DEFAULT ''
        );
        """
    )
    _ensure_sessions_columns(init_c)
    init_c.execute(
        """
        CREATE TABLE IF NOT EXISTS board_messages (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            from_id TEXT NOT NULL,
            to_ids_json TEXT NOT NULL DEFAULT '[]',
            kind TEXT NOT NULL DEFAULT 'note',
            content TEXT NOT NULL DEFAULT '',
            refs_json TEXT NOT NULL DEFAULT '[]',
            reader_prediction TEXT NOT NULL DEFAULT '',
            reply_to_seq INTEGER,
            source_trust TEXT NOT NULL DEFAULT 'trusted',
            created_at REAL NOT NULL,
            delivered_map_json TEXT NOT NULL DEFAULT '{}',
            acked_map_json TEXT NOT NULL DEFAULT '{}',
            directive_meta_json TEXT NOT NULL DEFAULT '{}',
            priority INTEGER NOT NULL DEFAULT 0,
            visibility TEXT NOT NULL DEFAULT 'public',
            channel_seq INTEGER NOT NULL DEFAULT 0,
            mentions_json TEXT NOT NULL DEFAULT '[]',
            signoff_json TEXT NOT NULL DEFAULT '{}'
        );
        """
    )
    msg_cols = _ensure_table_columns(init_c, "board_messages", _BOARD_MESSAGES_EXTRA_COLUMN_DEFS)
    init_c.execute(
        """
        CREATE TABLE IF NOT EXISTS delivery_cursors (
            session_id TEXT PRIMARY KEY,
            last_dm_seq INTEGER NOT NULL DEFAULT 0,
            last_public_seq INTEGER NOT NULL DEFAULT 0,
            last_board_seq INTEGER NOT NULL DEFAULT 0,
            last_sideband_seq INTEGER NOT NULL DEFAULT 0,
            recent_tools_json TEXT NOT NULL DEFAULT '[]',
            peer_snapshot_sent INTEGER NOT NULL DEFAULT 0,
            activity_json TEXT NOT NULL DEFAULT '{}',
            last_seen_at REAL NOT NULL,
            last_resume_at REAL NOT NULL DEFAULT 0,
            last_resume_conn_fp TEXT NOT NULL DEFAULT ''
        );
        """
    )
    _ensure_table_columns(init_c, "delivery_cursors", _DELIVERY_CURSORS_EXTRA_COLUMN_DEFS)
    init_c.execute(
        """
        CREATE TABLE IF NOT EXISTS inflight_calls (
            call_id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL DEFAULT '',
            conn_key TEXT NOT NULL DEFAULT '',
            tool_name TEXT NOT NULL DEFAULT '',
            target_path TEXT NOT NULL DEFAULT '',
            args_summary TEXT NOT NULL DEFAULT '',
            started_at REAL NOT NULL,
            heartbeat_at REAL NOT NULL
        );
        """
    )
    init_c.execute(
        """
        CREATE TABLE IF NOT EXISTS call_diff_refs (
            call_id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL DEFAULT '',
            ts REAL NOT NULL,
            target_path TEXT NOT NULL DEFAULT '',
            detail_json TEXT NOT NULL DEFAULT '{}'
        );
        """
    )
    if msg_cols:
        _backfill_legacy_board_messages(init_c)
    init_c.execute("CREATE INDEX IF NOT EXISTS idx_sessions_updated ON sessions(updated_at DESC);")
    init_c.execute("CREATE INDEX IF NOT EXISTS idx_bmsg_created ON board_messages(created_at DESC, seq DESC);")
    init_c.execute("CREATE INDEX IF NOT EXISTS idx_bmsg_vis_seq ON board_messages(visibility, seq ASC);")
    init_c.execute("CREATE INDEX IF NOT EXISTS idx_inflight_started ON inflight_calls(started_at DESC);")
    init_c.execute("CREATE INDEX IF NOT EXISTS idx_call_diff_ts ON call_diff_refs(ts DESC);")
    init_c.execute(f"PRAGMA user_version = {MINDBOARD_SCHEMA_VERSION};")


def _managed_mindboard_db(db_path: Path, *, busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS) -> ManagedWalDatabase:
    return ManagedWalDatabase(
        db_path,
        schema_init=_init_mindboard_schema,
        busy_timeout_ms=busy_timeout_ms,
        allow_shared_memory_fallback=True,
        row_factory=sqlite3.Row,
        backoff_base_sec=0.015,
        exponential_backoff=True,
    )


def _db_exists_or_degraded(db_path: Path) -> bool:
    return db_path.is_file() or is_shared_memory_fallback_active(db_path)


def _open_mindboard_conn(db_path: Path, *, busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS) -> sqlite3.Connection:
    return _managed_mindboard_db(db_path, busy_timeout_ms=busy_timeout_ms).connect()


@contextmanager
def _mindboard_tx(db_path: Path, *, max_attempts: int = 6) -> Iterator[sqlite3.Connection]:
    with _managed_mindboard_db(db_path).immediate_tx(max_attempts=max_attempts) as conn:
        yield conn


def _is_reserved_slot_key(key: Any) -> bool:
    ks = str(key or "").strip()
    return not ks or ks in RESERVED_SLOT_KEYS or ks.startswith("__")


def _extract_pads_meta(slots_map: Any) -> Dict[str, Dict[str, Any]]:
    if not isinstance(slots_map, Mapping):
        return {}
    raw_m = slots_map.get(PADS_META_KEY)
    if not isinstance(raw_m, Mapping):
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for k, v in raw_m.items():
        ks = str(k or "").strip()
        if ks and isinstance(v, Mapping):
            out[ks] = dict(v)
    return out


def _get_pad_visibility(pads_meta: Mapping[str, Any], pad_name: str) -> str:
    entry = pads_meta.get(pad_name)
    if isinstance(entry, Mapping):
        vis = str(entry.get("visibility") or "shared").strip().lower()
        if vis in PAD_VISIBILITY_MODES:
            return vis
    return "shared"


def _get_pad_rev(pads_meta: Mapping[str, Any], pad_name: str, *, exists: bool = True) -> int:
    entry = pads_meta.get(pad_name)
    if isinstance(entry, Mapping):
        try:
            rv = int(entry.get("pad_rev") or 0)
            if rv > 0:
                return rv
        except (TypeError, ValueError):
            pass
    return 1 if exists else 0


def _record_pad_mutation_meta(
    slots_dict: Dict[str, Any],
    pad_name: str,
    new_text: str,
    now_ts: float,
    *,
    prev_text: Optional[str] = None,
    prev_ts: float = 0.0,
    visibility: Optional[str] = None,
    bump_rev: bool = True,
    pad_refs: Optional[List[str]] = None,
) -> Dict[str, Any]:
    pads_meta = _extract_pads_meta(slots_dict)
    cur_entry = dict(pads_meta.get(pad_name) or {})
    hist_raw = cur_entry.get("history")
    hist: List[Dict[str, Any]] = [dict(h) for h in hist_raw if isinstance(h, Mapping)] if isinstance(hist_raw, list) else []

    if prev_text is not None and not cur_entry:
        base_ts = round(prev_ts if prev_ts > 0 else now_ts, 3)
        hist = [{"rev": 1, "content": prev_text, "ts": base_ts}]
        cur_entry["pad_rev"] = 1
        cur_entry["visibility"] = "shared"
        cur_entry["updated_at"] = base_ts

    eff_vis = (
        str(visibility).strip().lower()
        if (visibility is not None and str(visibility).strip().lower() in PAD_VISIBILITY_MODES)
        else str(cur_entry.get("visibility") or "shared")
    )
    if eff_vis not in PAD_VISIBILITY_MODES:
        eff_vis = "shared"

    prev_rev = int(cur_entry.get("pad_rev") or 0)
    if bump_rev:
        next_rev = prev_rev + 1
        hist.append({"rev": next_rev, "content": new_text, "ts": round(now_ts, 3)})
        hist = hist[-PAD_HISTORY_RING_CAP:]
    else:
        next_rev = max(1, prev_rev)
        if not hist:
            hist = [{"rev": next_rev, "content": new_text, "ts": round(now_ts, 3)}]

    if pad_refs is None:
        eff_pad_refs = (
            _clean_str_list(cur_entry.get("refs"), max_items=MAX_REFS, max_item_chars=260)
            if isinstance(cur_entry.get("refs"), list)
            else []
        )
    else:
        eff_pad_refs = _clean_str_list(pad_refs, max_items=MAX_REFS, max_item_chars=260)

    updated_entry: Dict[str, Any] = {
        "visibility": eff_vis,
        "pad_rev": next_rev,
        "updated_at": round(now_ts, 3),
        "history": hist,
    }
    if eff_pad_refs:
        updated_entry["refs"] = eff_pad_refs
    pads_meta[pad_name] = updated_entry
    slots_dict[PADS_META_KEY] = pads_meta
    return updated_entry


def _remove_pad_meta(slots_dict: Dict[str, Any], pad_name: str) -> None:
    pads_meta = _extract_pads_meta(slots_dict)
    if pad_name in pads_meta:
        pads_meta.pop(pad_name, None)
        if pads_meta:
            slots_dict[PADS_META_KEY] = pads_meta
        else:
            slots_dict.pop(PADS_META_KEY, None)


def _compute_pad_unified_diff(
    slots_map: Mapping[str, Any],
    pad_name: str,
    from_rev: int,
) -> Tuple[Optional[str], int, List[int]]:
    user_pads = _extract_user_pads(slots_map, include_private=True)
    cur_txt = user_pads.get(pad_name, "")
    pads_meta = _extract_pads_meta(slots_map)
    cur_rev = _get_pad_rev(pads_meta, pad_name, exists=(pad_name in user_pads))
    entry = pads_meta.get(pad_name) or {}
    hist_raw = entry.get("history") if isinstance(entry, Mapping) else None
    hist_map: Dict[int, str] = {}
    if isinstance(hist_raw, list):
        for h in hist_raw:
            if isinstance(h, Mapping) and h.get("rev") is not None:
                with contextlib.suppress(TypeError, ValueError):
                    hist_map[int(h["rev"])] = str(h.get("content") or "")
    if cur_rev > 0 and cur_rev not in hist_map and pad_name in user_pads:
        hist_map[cur_rev] = cur_txt

    avail = sorted(hist_map.keys())
    if from_rev == cur_rev:
        return "", cur_rev, avail
    if from_rev == 0:
        base_txt = ""
    elif from_rev in hist_map:
        base_txt = hist_map[from_rev]
    else:
        return None, cur_rev, avail

    from cosmos_mcp.core.patch import format_long_line_inline_spans

    base_ls = base_txt.splitlines()
    cur_ls = cur_txt.splitlines()
    diff_lines = list(
        difflib.unified_diff(
            base_ls,
            cur_ls,
            fromfile=f"{pad_name}@rev{from_rev}",
            tofile=f"{pad_name}@rev{cur_rev}",
            lineterm="",
        )
    )
    inline_spans = format_long_line_inline_spans(base_ls, cur_ls)
    if inline_spans:
        diff_lines.extend(inline_spans)
    return "\n".join(diff_lines), cur_rev, avail


def _query_session_pad_signoffs(
    conn: sqlite3.Connection,
    target_sid: str,
    visible_pads: Mapping[str, str],
) -> Dict[str, List[Dict[str, Any]]]:
    if not visible_pads:
        return {}
    rows = conn.execute(
        "SELECT seq, from_id, signoff_json, created_at FROM board_messages WHERE kind = 'signoff' AND signoff_json LIKE ? ORDER BY seq ASC;",
        (f'%"{target_sid}"%',),
    ).fetchall()
    out: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        so = _loads_dict(_row_val(r, "signoff_json", "{}"))
        if str(so.get("session_id") or "") != target_sid:
            continue
        p_nm = str(so.get("pad") or "")
        if p_nm not in visible_pads:
            continue
        out.setdefault(p_nm, []).append(
            {
                "seq": int(r["seq"]),
                "from_id": str(_row_val(r, "from_id", "") or ""),
                "rev": int(so.get("rev") or 0),
                "ack_challenges": list(so.get("ack_challenges") or []),
            }
        )
    return out


def _extract_user_pads(
    slots_map: Any,
    *,
    include_private: bool = True,
) -> Dict[str, str]:
    if not isinstance(slots_map, Mapping):
        return {}
    pads_meta = _extract_pads_meta(slots_map) if not include_private else {}
    out: Dict[str, str] = {}
    for k, v in slots_map.items():
        ks = str(k or "").strip()
        if _is_reserved_slot_key(ks) or not isinstance(v, str):
            continue
        if not include_private and _get_pad_visibility(pads_meta, ks) == "private":
            continue
        out[ks] = v
    return out


def _extract_pads_index(slots_map: Any, *, include_private: bool = True) -> Dict[str, int]:
    return {k: len(v) for k, v in _extract_user_pads(slots_map, include_private=include_private).items()}


def _extract_pad_revs(slots_map: Any, *, include_private: bool = True) -> Dict[str, int]:
    pads = _extract_user_pads(slots_map, include_private=include_private)
    pads_meta = _extract_pads_meta(slots_map)
    return {k: _get_pad_rev(pads_meta, k, exists=True) for k in pads}


def _extract_pad_refs(slots_map: Any, *, include_private: bool = True) -> Dict[str, List[str]]:
    pads = _extract_user_pads(slots_map, include_private=include_private)
    pads_meta = _extract_pads_meta(slots_map)
    out: Dict[str, List[str]] = {}
    for k in pads:
        entry = pads_meta.get(k)
        if isinstance(entry, Mapping) and isinstance(entry.get("refs"), list):
            cleaned = _clean_str_list(entry.get("refs"), max_items=MAX_REFS, max_item_chars=260)
            if cleaned:
                out[k] = cleaned
    return out


def _compute_session_refs_union(
    slots_map: Any,
    fallback_refs: Optional[Sequence[Any]] = None,
    *,
    include_private: bool = True,
) -> List[str]:
    card_refs: List[str] = []
    if isinstance(slots_map, Mapping) and CARD_REFS_SLOT_KEY in slots_map:
        card_refs = _clean_str_list(slots_map.get(CARD_REFS_SLOT_KEY), max_items=MAX_REFS, max_item_chars=260)
    elif fallback_refs is not None:
        card_refs = _clean_str_list(fallback_refs, max_items=MAX_REFS, max_item_chars=260)
    pad_refs_map = _extract_pad_refs(slots_map, include_private=include_private)
    merged: List[str] = []
    seen: Set[str] = set()
    for item in card_refs:
        if item not in seen:
            seen.add(item)
            merged.append(item)
            if len(merged) >= MAX_REFS:
                return merged
    for pr_list in pad_refs_map.values():
        for item in pr_list:
            if item not in seen:
                seen.add(item)
                merged.append(item)
                if len(merged) >= MAX_REFS:
                    return merged
    return merged


def _resolve_visible_session_refs(
    row: Union[sqlite3.Row, Mapping[str, Any]],
    *,
    viewer_sid: str = "",
    allow_private: Optional[bool] = None,
) -> List[str]:
    """Compute session `refs` visible to `viewer_sid` (`private` pad refs strictly isolated to owner & `human`)."""
    sid = str(_row_val(row, "session_id", "") or "")
    eff_allow_priv = (
        bool(viewer_sid and (viewer_sid == sid or viewer_sid == "human"))
        if allow_private is None
        else bool(allow_private)
    )
    slots = _loads_dict(_row_val(row, "slots_json", "{}"))
    raw_refs = [str(x) for x in _loads_list(_row_val(row, "refs_json", "[]")) if str(x).strip()]
    pads_meta = _extract_pads_meta(slots)
    has_scoped_refs = (CARD_REFS_SLOT_KEY in slots) or any(
        isinstance(v, Mapping) and ("refs" in v or str(v.get("visibility") or "").lower() == "private")
        for v in pads_meta.values()
    )
    if eff_allow_priv:
        merged = _compute_session_refs_union(slots, fallback_refs=raw_refs, include_private=True)
        seen_m = set(merged)
        for rr in raw_refs:
            if rr not in seen_m and len(merged) < MAX_REFS:
                seen_m.add(rr)
                merged.append(rr)
        return merged
    if has_scoped_refs:
        if CARD_REFS_SLOT_KEY in slots or any(
            isinstance(v, Mapping) and "refs" in v and str(v.get("visibility") or "shared").lower() != "private"
            for v in pads_meta.values()
        ):
            return _compute_session_refs_union(slots, include_private=False)
        priv_refs: Set[str] = set()
        for pk, pv in pads_meta.items():
            if _get_pad_visibility(pads_meta, pk) == "private" and isinstance(pv, Mapping) and isinstance(pv.get("refs"), list):
                priv_refs.update(str(x).strip() for x in pv["refs"] if str(x).strip())
        return [r for r in raw_refs if r not in priv_refs][:MAX_REFS]
    return raw_refs[:MAX_REFS]


def _resolve_active_activity_text(
    activity_raw: Any,
    now_ts: Optional[float] = None,
) -> str:
    eff_now = time.time() if now_ts is None else float(now_ts)
    act_d = _loads_dict(activity_raw)
    txt = str(act_d.get("text") or "").strip()
    ts_f = float(act_d.get("ts") or 0.0)
    if txt and ts_f > 0.0 and (eff_now - ts_f) <= float(ACTIVITY_TTL_SEC):
        return txt
    return ""


def _update_session_activity_in_tx(
    conn: sqlite3.Connection,
    session_id: str,
    activity: Optional[str],
    now_ts: float,
    *,
    guard: Optional[WorkspaceGuard] = None,
) -> None:
    if activity is None or not session_id or session_id == "human":
        return
    clean_act = _redact(str(activity).strip(), guard)[:160]
    act_json = json.dumps({"text": clean_act, "ts": round(now_ts, 3)}, ensure_ascii=False) if clean_act else "{}"
    cur_r = conn.execute("SELECT session_id FROM delivery_cursors WHERE session_id = ?;", (session_id,)).fetchone()
    if cur_r is None:
        conn.execute(
            """
            INSERT INTO delivery_cursors (
                session_id, last_dm_seq, last_public_seq, last_board_seq, last_sideband_seq,
                recent_tools_json, peer_snapshot_sent, activity_json, last_seen_at
            ) VALUES (?, 0, 0, 0, 0, '[]', 0, ?, ?);
            """,
            (session_id, act_json, now_ts),
        )
    else:
        conn.execute(
            "UPDATE delivery_cursors SET activity_json = ?, last_seen_at = ? WHERE session_id = ?;",
            (act_json, now_ts, session_id),
        )


def _extract_card_title_summary(card_text: str) -> str:
    for raw_ln in str(card_text or "").splitlines():
        ln = re.sub(r"^\s*(?:[#>*•\-]+|\d+[.)、])\s*", "", raw_ln).strip()
        if ln:
            return ln[:MAX_TITLE_CHARS]
    return ""


def _parse_pad_names_arg(raw_pad: Any, *, split_commas: bool = False) -> List[str]:
    if raw_pad is None:
        return []
    items: List[str] = []
    if isinstance(raw_pad, (list, tuple, set)):
        for it in raw_pad:
            s = str(it or "").strip()
            if split_commas and "," in s:
                for sub in s.split(","):
                    sc = sub.strip()[:64]
                    if sc and sc not in items:
                        items.append(sc)
            elif s:
                sc = s[:64]
                if sc not in items:
                    items.append(sc)
        return items
    s_raw = str(raw_pad).strip()
    if not s_raw:
        return []
    if split_commas and "," in s_raw:
        for sub in s_raw.split(","):
            sc = sub.strip()[:64]
            if sc and sc not in items:
                items.append(sc)
        return items
    return [s_raw[:64]]


def _extract_session_security_fields(row: Union[sqlite3.Row, Mapping[str, Any]]) -> Dict[str, Any]:
    raw_roots = _row_val(row, "locked_roots", None)
    if isinstance(raw_roots, list):
        locked_roots = [str(x) for x in raw_roots if str(x).strip()]
    else:
        locked_roots = [str(x) for x in _loads_list(_row_val(row, "locked_roots_json", "[]")) if str(x).strip()]
    raw_shell = _row_val(row, "allow_native_shell", 1)
    allow_shell = bool(int(raw_shell)) if isinstance(raw_shell, (int, float, bool)) else (str(raw_shell).strip().lower() not in ("0", "false", "no", "off"))
    return {
        "issued_by": str(_row_val(row, "issued_by", "auto") or "auto"),
        "custom_label": str(_row_val(row, "custom_label", "") or ""),
        "default_cwd": str(_row_val(row, "default_cwd", "") or ""),
        "locked_roots": locked_roots,
        "lock_mode": str(_row_val(row, "lock_mode", "unlocked") or "unlocked"),
        "max_tier": str(_row_val(row, "max_tier", "inherit") or "inherit"),
        "allow_native_shell": allow_shell,
        "last_tool": str(_row_val(row, "last_tool", "") or ""),
        "last_target_path": str(_row_val(row, "last_target_path", "") or ""),
    }


def _session_row_to_full_dict(
    row: Union[sqlite3.Row, Mapping[str, Any]],
    *,
    include_scope_history: bool = True,
    include_private: bool = True,
) -> Dict[str, Any]:
    oq = _loads_list(_row_val(row, "open_questions_json", "[]"))
    raw_slots = _loads_dict(_row_val(row, "slots_json", "{}"))
    user_pads = _extract_user_pads(raw_slots, include_private=include_private)
    pads_meta = _extract_pads_meta(raw_slots)
    pads_idx = {k: len(v) for k, v in user_pads.items()}
    pad_revs = _extract_pad_revs(raw_slots, include_private=include_private)
    pad_refs = _extract_pad_refs(raw_slots, include_private=include_private)
    pads_vis = {k: _get_pad_visibility(pads_meta, k) for k in user_pads}
    refs = _resolve_visible_session_refs(row, allow_private=include_private)
    init_sc = str(_row_val(row, "initial_scope", "") or "")
    cur_sc = str(_row_val(row, "current_scope", "") or "")
    st = str(_row_val(row, "status", "exploring") or "exploring")
    upd_ts = float(_row_val(row, "updated_at", 0.0) or 0.0)
    crt_ts = float(_row_val(row, "created_at", upd_ts) or upd_ts)
    out: Dict[str, Any] = {
        "session_id": str(_row_val(row, "session_id", "")),
        "title": str(_row_val(row, "title", "") or ""),
        "card": cur_sc or init_sc,
        "initial_scope": init_sc,
        "current_scope": cur_sc,
        "status": st,
        "session_status": st,
        "retention": str(_row_val(row, "retention", "working") or "working"),
        "thought": str(_row_val(row, "thought", "") or ""),
        "associations": str(_row_val(row, "associations", "") or ""),
        "assumptions": str(_row_val(row, "assumptions", "") or ""),
        "open_questions": oq,
        "open_questions_count": len(oq),
        "reader_prediction": str(_row_val(row, "reader_prediction", "") or ""),
        "skeleton": str(_row_val(row, "skeleton", "") or ""),
        "pads": user_pads,
        "pads_index": pads_idx,
        "pad_revs": pad_revs,
        "pad_refs": pad_refs,
        "pads_visibility": pads_vis,
        "slots": dict(user_pads),
        "extra_slots": dict(user_pads),
        "refs": refs,
        "scope_locked": int(_row_val(row, "scope_locked", 0) or 0) > 0,
        "rev": int(_row_val(row, "rev", 1)),
        "created_at": crt_ts,
        "updated_at": upd_ts,
        "updated_iso": _utc_iso(upd_ts),
        **_extract_session_security_fields(row),
    }
    if include_scope_history:
        out["scope_history"] = _loads_list(_row_val(row, "scope_history_json", "[]"))
    return out


def _session_row_to_agent_card_dict(
    row: Union[sqlite3.Row, Mapping[str, Any]],
    *,
    viewer_sid: str = "",
    activity_raw: Any = None,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """Compact agent-facing session card (`session_id, card, pads_index, pad_revs, status, activity, updated_iso`)."""
    sid = str(_row_val(row, "session_id", ""))
    allow_priv = bool(viewer_sid and (viewer_sid == sid or viewer_sid == "human"))
    raw_slots = _loads_dict(_row_val(row, "slots_json", "{}"))
    pads_idx = _extract_pads_index(raw_slots, include_private=allow_priv)
    pad_revs = _extract_pad_revs(raw_slots, include_private=allow_priv)
    init_sc = str(_row_val(row, "initial_scope", "") or "")
    cur_sc = str(_row_val(row, "current_scope", "") or "")
    title_s = str(_row_val(row, "title", "") or "")
    st = str(_row_val(row, "status", "exploring") or "exploring")
    updated_f = float(_row_val(row, "updated_at", 0.0) or 0.0)
    act_str = _resolve_active_activity_text(activity_raw, now_ts)
    vis_refs = _resolve_visible_session_refs(row, allow_private=allow_priv)
    oq_list = [str(x) for x in _loads_list(_row_val(row, "open_questions_json", "[]")) if str(x).strip()]
    card_out: Dict[str, Any] = {
        "session_id": sid,
        "card": cur_sc or init_sc or title_s,
        "pads_index": pads_idx,
        "pad_revs": pad_revs,
        "status": st,
        "activity": act_str,
        "updated_iso": _utc_iso(updated_f),
    }
    if vis_refs:
        card_out["refs"] = vis_refs[:12]
    if oq_list:
        card_out["open_questions"] = oq_list[:10]
    return card_out


def _session_row_to_summary_dict(
    row: Union[sqlite3.Row, Mapping[str, Any]],
    *,
    include_private_pads: bool = True,
) -> Dict[str, Any]:
    oq = _loads_list(_row_val(row, "open_questions_json", "[]"))
    raw_slots = _loads_dict(_row_val(row, "slots_json", "{}"))
    pads_idx = _extract_pads_index(raw_slots, include_private=include_private_pads)
    pad_revs = _extract_pad_revs(raw_slots, include_private=include_private_pads)
    init_sc = str(_row_val(row, "initial_scope", "") or "")
    cur_sc = str(_row_val(row, "current_scope", "") or "")
    st = str(_row_val(row, "status", "exploring") or "exploring")
    upd_ts = float(_row_val(row, "updated_at", 0.0) or 0.0)
    crt_ts = float(_row_val(row, "created_at", upd_ts) or upd_ts)
    return {
        "session_id": str(_row_val(row, "session_id", "")),
        "title": str(_row_val(row, "title", "") or ""),
        "card": cur_sc or init_sc,
        "initial_scope": init_sc,
        "current_scope": cur_sc,
        "pads_index": pads_idx,
        "pad_revs": pad_revs,
        "status": st,
        "session_status": st,
        "retention": str(_row_val(row, "retention", "working") or "working"),
        "scope_locked": int(_row_val(row, "scope_locked", 0) or 0) > 0,
        "open_questions_count": len(oq),
        "open_questions": oq[:5],
        "refs": _resolve_visible_session_refs(row, allow_private=include_private_pads),
        "rev": int(_row_val(row, "rev", 1)),
        "created_at": crt_ts,
        "updated_at": upd_ts,
        "updated_iso": _utc_iso(upd_ts),
        **_extract_session_security_fields(row),
    }


def _session_row_to_radar_dict(
    row: Union[sqlite3.Row, Mapping[str, Any]],
    *,
    include_private_pads: bool = True,
) -> Dict[str, Any]:
    return _session_row_to_summary_dict(row, include_private_pads=include_private_pads)


def _is_human_message_row(row: Union[sqlite3.Row, Mapping[str, Any]]) -> bool:
    from_id = str(_row_val(row, "from_id", "") or "").strip().lower()
    trust = str(_row_val(row, "source_trust", "") or "").strip().lower()
    kind = str(_row_val(row, "kind", "") or "").strip().lower()
    return from_id == "human" or trust == "human" or kind in ("human_note", "human_directive")


def _effective_msg_visibility(row: Union[sqlite3.Row, Mapping[str, Any]]) -> str:
    raw_v = str(_row_val(row, "visibility", "") or "").strip().lower()
    to_ids = _loads_list(_row_val(row, "to_ids_json", "[]"))
    c_seq = int(_row_val(row, "channel_seq", 0) or 0)
    if raw_v in BOARD_VISIBILITY_MODES:
        if c_seq == 0 and raw_v == "public" and to_ids:
            return "direct"
        return raw_v
    return "direct" if to_ids else "public"


def _can_caller_view_msg(row: Union[sqlite3.Row, Mapping[str, Any]], eff_sid: str) -> bool:
    vis = _effective_msg_visibility(row)
    if vis == "public":
        return True
    if eff_sid == "human":
        return True
    if not eff_sid:
        return False
    from_s = str(_row_val(row, "from_id", "") or "")
    if eff_sid == from_s:
        return True
    to_ids = [str(x) for x in _loads_list(_row_val(row, "to_ids_json", "[]")) if str(x)]
    return eff_sid in to_ids


def _msg_row_to_dict(row: Union[sqlite3.Row, Mapping[str, Any]], *, wrap_untrusted: bool = False) -> Dict[str, Any]:
    to_ids = [str(x) for x in _loads_list(_row_val(row, "to_ids_json", "[]")) if str(x)]
    mentions = [str(x) for x in _loads_list(_row_val(row, "mentions_json", "[]")) if str(x)]
    signoff = _loads_dict(_row_val(row, "signoff_json", "{}"))
    vis = _effective_msg_visibility(row)
    seq_i = int(_row_val(row, "seq", 0) or 0)
    c_seq = int(_row_val(row, "channel_seq", 0) or 0) or seq_i
    trust = str(_row_val(row, "source_trust", "trusted") or "trusted")
    from_id_str = str(_row_val(row, "from_id", "") or "")
    body = str(_row_val(row, "content", "") or "")
    if wrap_untrusted and trust not in ("trusted", "human"):
        safe_inner = re.sub(
            r"</\s*untrusted_peer_message\s*>",
            "&lt;/untrusted_peer_message&gt;",
            body,
            flags=re.IGNORECASE,
        )
        body = f'[只读受限来源] <untrusted_peer_message source="{trust}">{safe_inner}</untrusted_peer_message>'
    created_f = float(_row_val(row, "created_at", 0.0) or 0.0)
    out: Dict[str, Any] = {
        "seq": seq_i,
        "channel_seq": c_seq,
        "visibility": vis,
        "from_id": from_id_str,
        "to_ids": to_ids,
        "mentions": mentions,
        "kind": str(_row_val(row, "kind", "note") or "note"),
        "content": body,
        "refs": _loads_list(_row_val(row, "refs_json", "[]")),
        "source_trust": trust,
        "created_at": created_f,
        "created_iso": _utc_iso(created_f),
    }
    if vis == "public":
        out["pub_seq"] = c_seq
    if signoff:
        out["signoff"] = signoff
    rp = str(_row_val(row, "reader_prediction", "") or "")
    if rp:
        out["reader_prediction"] = rp
    rep_seq = _row_val(row, "reply_to_seq", None)
    if rep_seq is not None:
        out["reply_to_seq"] = int(rep_seq)
    return out


def _enrich_reply_context_in_tx(
    conn: sqlite3.Connection,
    msgs: List[Dict[str, Any]],
    eff_sid: str,
) -> List[Dict[str, Any]]:
    """Attach `reply_to_brief: {seq, channel_seq, from_id, kind, snippet}` and `direct_replies: [seq, ...]`."""
    if not msgs:
        return msgs
    target_seqs = sorted({int(m["seq"]) for m in msgs if m.get("seq")})
    parent_seqs = sorted({int(m["reply_to_seq"]) for m in msgs if m.get("reply_to_seq") is not None})

    parent_map: Dict[int, sqlite3.Row] = {}
    if parent_seqs:
        ph_p = ",".join("?" for _ in parent_seqs)
        for pr in conn.execute(f"SELECT * FROM board_messages WHERE seq IN ({ph_p});", tuple(parent_seqs)).fetchall():
            if _can_caller_view_msg(pr, eff_sid):
                parent_map[int(pr["seq"])] = pr

    replies_map: Dict[int, List[int]] = {sq: [] for sq in target_seqs}
    if target_seqs:
        ph_t = ",".join("?" for _ in target_seqs)
        for rr in conn.execute(
            f"SELECT * FROM board_messages WHERE reply_to_seq IN ({ph_t}) ORDER BY seq ASC;",
            tuple(target_seqs),
        ).fetchall():
            if not _can_caller_view_msg(rr, eff_sid):
                continue
            p_sq = int(rr["reply_to_seq"])
            if p_sq in replies_map:
                replies_map[p_sq].append(int(rr["seq"]))

    for m in msgs:
        sq = int(m.get("seq") or 0)
        m["direct_replies"] = replies_map.get(sq, [])
        rep_sq = m.get("reply_to_seq")
        if rep_sq is not None:
            pr_hit = parent_map.get(int(rep_sq))
            if pr_hit is not None:
                p_cseq = int(_row_val(pr_hit, "channel_seq", 0) or 0) or int(pr_hit["seq"])
                snip = str(_row_val(pr_hit, "content", "") or "").replace("\n", " ").strip()[:140]
                m["reply_to_brief"] = {
                    "seq": int(pr_hit["seq"]),
                    "channel_seq": p_cseq,
                    "from_id": str(_row_val(pr_hit, "from_id", "") or ""),
                    "kind": str(_row_val(pr_hit, "kind", "note") or "note"),
                    "snippet": snip,
                }
    return msgs


def _atomic_write_view_best_effort(target_path: Path, text: str) -> bool:
    """Write Markdown view file best-effort without raising if locked by editor/antivirus."""
    try:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".mb_view_", suffix=".tmp", dir=str(target_path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
            os.replace(tmp_name, str(target_path))
            return True
        except OSError:
            try:
                if os.path.exists(tmp_name):
                    os.replace(tmp_name, str(target_path))
                    return True
            except OSError:
                pass
            return False
    except OSError:
        return False


def render_session_markdown(session_doc: Dict[str, Any], recent_tools: Optional[List[Dict[str, Any]]] = None) -> str:
    sid = session_doc.get("session_id", "")
    title = session_doc.get("title") or sid
    lines: List[str] = [
        f"# Session `{sid}` — {title}",
        "",
        f"- **Status**: `{session_doc.get('status', 'exploring')}` | **Retention**: `{session_doc.get('retention', 'working')}` | **Rev**: `{session_doc.get('rev', 1)}` | **Updated**: `{session_doc.get('updated_iso', '')}`",
        f"- **Initial Scope**: {session_doc.get('initial_scope') or '(unset)'}",
        f"- **Current Scope / Card**: {session_doc.get('current_scope') or '(unset)'}",
    ]
    refs = session_doc.get("refs") or []
    if refs:
        lines.append("- **Refs**: " + ", ".join(f"`{r}`" for r in refs))
    hist = session_doc.get("scope_history") or []
    if hist:
        lines.extend(["", "## Scope Evolution"])
        for item in hist[-10:]:
            if isinstance(item, dict):
                lines.append(
                    f"- `{item.get('iso', '')}`: `{item.get('prev_scope', '')}` -> `{item.get('new_scope', '')}` (reason: {item.get('reason') or 'n/a'})"
                )
    for heading, key in (
        ("Core Skeleton (`skeleton`)", "skeleton"),
        ("Thought (`thought`)", "thought"),
        ("Associations & Causal Dependencies (`associations`)", "associations"),
        ("Assumptions & Vocabulary Audit (`assumptions`)", "assumptions"),
        ("Reader Context Prediction (`reader_prediction`)", "reader_prediction"),
    ):
        val = str(session_doc.get(key) or "").strip()
        if val:
            lines.extend(["", f"## {heading}", "", val])

    oq = session_doc.get("open_questions") or []
    if oq:
        lines.extend(["", "## Open Questions (Neutral / Unresolved)"])
        for q in oq:
            lines.append(f"- [ ] {q}")

    user_pads = _extract_user_pads(session_doc.get("pads") or session_doc.get("slots") or {})
    if user_pads:
        lines.extend(["", "## Reasoning Pads (`推理本` `pads`)"])
        for k in sorted(user_pads.keys()):
            lines.extend(["", f"### `{k}`", "", str(user_pads[k])])

    if recent_tools:
        lines.extend(["", "## Recent MCP Tool Footprint"])
        for entry in recent_tools[-10:]:
            if isinstance(entry, dict):
                lines.append(f"- `{entry.get('iso', '')}` `{entry.get('tool', '')}` {entry.get('target', '')}".rstrip())

    lines.append("")
    return "\n".join(lines)


def _escape_md_cell(raw: str, max_len: int) -> str:
    return raw.replace("|", "\\|").replace("\n", " ")[:max_len]


def refresh_mindboard_views(
    db_path: Path,
    *,
    session_id: Optional[str] = None,
    force_overview: bool = False,
    views_dir_override: Optional[Union[Path, str]] = None,
) -> None:
    """Best-effort refresh `views/<safe_sid>.md` and debounced `views/_overview.md`."""
    try:
        eff_db = Path(db_path).expanduser().resolve()
        if is_shared_memory_fallback_active(eff_db) and views_dir_override is None:
            return
        views_dir = (
            Path(expand_env_and_tilde(str(views_dir_override).strip())).expanduser().resolve()
            if (views_dir_override is not None and str(views_dir_override).strip())
            else (eff_db.parent / "views")
        )
        with _managed_mindboard_db(eff_db).read_conn() as conn:
            if session_id:
                row = conn.execute("SELECT * FROM sessions WHERE session_id = ?;", (session_id,)).fetchone()
                if row is not None:
                    cur_row = conn.execute(
                        "SELECT recent_tools_json FROM delivery_cursors WHERE session_id = ?;",
                        (session_id,),
                    ).fetchone()
                    r_tools = _loads_list(cur_row["recent_tools_json"]) if cur_row is not None else []
                    s_doc = _session_row_to_full_dict(row, include_scope_history=True)
                    _atomic_write_view_best_effort(
                        views_dir / safe_view_filename(session_id),
                        render_session_markdown(s_doc, r_tools),
                    )

            norm_k = os.path.normcase(str(eff_db))
            now_mono = time.monotonic()
            last_mono = _LAST_OVERVIEW_WRITE_MONO.get(norm_k, 0.0)
            if not force_overview and (now_mono - last_mono) < OVERVIEW_DEBOUNCE_SEC:
                return
            _LAST_OVERVIEW_WRITE_MONO[norm_k] = now_mono

            s_rows = conn.execute("SELECT * FROM sessions ORDER BY updated_at DESC LIMIT 40;").fetchall()
            m_rows = conn.execute("SELECT * FROM board_messages ORDER BY seq DESC LIMIT 30;").fetchall()

        ov_lines: List[str] = [
            "# Mindboard Overview (`think + blackboard`)",
            "",
            f"_Generated at `{_utc_iso()}`_",
            "",
            "## Active & Recent Sessions",
            "",
            "| Session ID | Title | Status | Initial -> Current Scope | Open Qs | Rev | Updated |",
            "| :--- | :--- | :--- | :--- | :---: | :---: | :--- |",
        ]
        for sr in s_rows:
            rd = _session_row_to_radar_dict(sr)
            isc = _escape_md_cell(rd["initial_scope"], 80)
            csc = _escape_md_cell(rd["current_scope"], 80)
            sc_disp = f"{isc} -> {csc}" if (isc and isc != csc) else (csc or isc or "-")
            ttl = _escape_md_cell(rd["title"] or "-", 50)
            ov_lines.append(
                f"| `{rd['session_id']}` | {ttl} | `{rd['status']}` | {sc_disp} | {rd['open_questions_count']} | {rd['rev']} | `{rd['updated_iso']}` |"
            )

        ov_lines.extend(["", "## Recent Blackboard Stream (Public & Direct)", ""])
        for mr in m_rows:
            md = _msg_row_to_dict(mr, wrap_untrusted=False)
            target_str = (", ".join(f"`{t}`" for t in md["to_ids"])) if md["to_ids"] else "**PUBLIC**"
            trust_badge = f" `[{md['source_trust']}]`" if md["source_trust"] != "trusted" else ""
            snippet = md["content"].replace("\n", " ")[:240]
            ov_lines.append(
                f"- **#{md['seq']}** `{md['created_iso']}` `{md['from_id']}` -> {target_str} (`{md['kind']}`){trust_badge}: {snippet}"
            )
        ov_lines.append("")
        _atomic_write_view_best_effort(views_dir / "_overview.md", "\n".join(ov_lines))
    except Exception:
        pass


def _mark_human_msg_delivered_in_tx(
    conn: sqlite3.Connection,
    row: Union[sqlite3.Row, Mapping[str, Any]],
    recipient_id: str,
    now_ts: float,
) -> Dict[str, float]:
    seq_i = int(_row_val(row, "seq", 0) or 0)
    raw_d = _loads_dict(_row_val(row, "delivered_map_json", "{}"))
    out_d: Dict[str, float] = {}
    for k, v in raw_d.items():
        if isinstance(v, Mapping):
            with contextlib.suppress(TypeError, ValueError):
                out_d[str(k)] = float(v.get("at") or 0.0)
        else:
            with contextlib.suppress(TypeError, ValueError):
                out_d[str(k)] = float(v)
    if recipient_id and recipient_id != "human" and recipient_id not in out_d:
        out_d[recipient_id] = round(now_ts, 3)
        raw_d[recipient_id] = round(now_ts, 3)
        conn.execute(
            "UPDATE board_messages SET delivered_map_json = ? WHERE seq = ?;",
            (json.dumps(raw_d, ensure_ascii=False), seq_i),
        )
    return out_d


def _consume_unread_in_tx(
    conn: sqlite3.Connection,
    recipient_id: str,
    *,
    max_chars: int = DEFAULT_PIGGYBACK_MAX_CHARS,
    wrap_untrusted: bool = True,
    human_only: bool = False,
) -> List[Dict[str, Any]]:
    """
    Sideband single-delivery consumer (`last_sideband_seq` / `last_dm_seq`).
    Must be called inside an active `BEGIN IMMEDIATE` transaction; NEVER advances `last_board_seq`.
    """
    if not recipient_id or recipient_id == "human":
        return []
    now = time.time()
    cur_row = conn.execute(
        "SELECT last_dm_seq, last_sideband_seq FROM delivery_cursors WHERE session_id = ?;",
        (recipient_id,),
    ).fetchone()
    last_sb = (
        max(
            int(_row_val(cur_row, "last_dm_seq", 0) or 0),
            int(_row_val(cur_row, "last_sideband_seq", 0) or 0),
        )
        if cur_row is not None
        else 0
    )

    cand_rows = conn.execute(
        "SELECT * FROM board_messages WHERE seq > ? AND (to_ids_json != '[]' OR mentions_json != '[]') ORDER BY seq ASC LIMIT 100;",
        (last_sb,),
    ).fetchall()

    pinned_rows: List[sqlite3.Row] = []
    regular_rows: List[sqlite3.Row] = []
    non_matching_seqs: Set[int] = set()
    already_delivered_seqs: Set[int] = set()

    for r in cand_rows:
        seq = int(r["seq"])
        from_s = str(_row_val(r, "from_id", "") or "")
        targets = [str(x) for x in _loads_list(r["to_ids_json"]) if str(x)]
        mentions = [str(x) for x in _loads_list(_row_val(r, "mentions_json", "[]")) if str(x)]
        vis = _effective_msg_visibility(r)
        is_targeted = (recipient_id != from_s) and (
            (recipient_id in targets) or (vis == "public" and recipient_id in mentions)
        )
        if not is_targeted:
            non_matching_seqs.add(seq)
            continue
        is_hum = _is_human_message_row(r)
        if is_hum:
            d_map = _loads_dict(_row_val(r, "delivered_map_json", "{}"))
            if recipient_id in d_map:
                already_delivered_seqs.add(seq)
                continue
        elif human_only:
            continue
        prio = int(_row_val(r, "priority", 0) or 0)
        if prio > 0 or is_hum:
            pinned_rows.append(r)
        else:
            regular_rows.append(r)

    pinned_rows.sort(key=lambda r: (-int(_row_val(r, "priority", 0) or 0), int(r["seq"])))
    ordered_for_delivery = [*pinned_rows, *regular_rows]

    matched: List[Dict[str, Any]] = []
    delivered_seqs_now: Set[int] = set()
    used_chars = 0
    single_msg_cap = max(280, int(max_chars))
    budget = max(512, single_msg_cap)

    for r in ordered_for_delivery:
        seq = int(r["seq"])
        is_hum = _is_human_message_row(r)
        msg_d = _msg_row_to_dict(r, wrap_untrusted=wrap_untrusted)
        raw_orig = str(_row_val(r, "content", "") or "")
        wrapped_body = str(msg_d.get("content") or "")
        est_len = len(wrapped_body) + 80
        if not is_hum and (len(raw_orig) > single_msg_cap or est_len > budget):
            pull_hint = f"inspect_board(since_seq={max(0, seq - 1)})"
            clean_snip = raw_orig.replace("\r", " ").replace("\n", " ").strip()[:36]
            base_ptr = f"[seq={seq}, {len(raw_orig)} chars; {pull_hint}]"
            ptr_content = f"{base_ptr} {clean_snip}".strip() if clean_snip else base_ptr
            msg_d = {
                "seq": seq,
                "from_id": str(msg_d.get("from_id") or "")[:40],
                "kind": str(msg_d.get("kind") or "note")[:20],
                "visibility": str(msg_d.get("visibility") or "public")[:16],
                "truncated": True,
                "total_chars": len(raw_orig),
                "pull_hint": pull_hint,
                "content": ptr_content[:140],
            }
            while len(json.dumps(msg_d, ensure_ascii=False)) > 280 and len(msg_d["content"]) > len(base_ptr):
                msg_d["content"] = msg_d["content"][:-8].rstrip()
            if len(json.dumps(msg_d, ensure_ascii=False)) > 280:
                msg_d["content"] = base_ptr[:96]
            est_len = min(280, len(json.dumps(msg_d, ensure_ascii=False)))
        if matched and (used_chars + est_len) > budget and not is_hum:
            continue
        if is_hum:
            _mark_human_msg_delivered_in_tx(conn, r, recipient_id, now)
        matched.append(msg_d)
        used_chars += est_len
        delivered_seqs_now.add(seq)

    highest_contiguous_seq = last_sb
    for r in cand_rows:
        seq = int(r["seq"])
        if seq in non_matching_seqs or seq in already_delivered_seqs or seq in delivered_seqs_now:
            highest_contiguous_seq = seq
        else:
            break

    if highest_contiguous_seq > last_sb:
        if cur_row is None:
            conn.execute(
                """
                INSERT INTO delivery_cursors (
                    session_id, last_dm_seq, last_public_seq, last_board_seq, last_sideband_seq,
                    recent_tools_json, peer_snapshot_sent, activity_json, last_seen_at
                ) VALUES (?, ?, 0, 0, ?, '[]', 0, '{}', ?);
                """,
                (recipient_id, highest_contiguous_seq, highest_contiguous_seq, now),
            )
        else:
            conn.execute(
                "UPDATE delivery_cursors SET last_dm_seq = ?, last_sideband_seq = ?, last_seen_at = ? WHERE session_id = ?;",
                (highest_contiguous_seq, highest_contiguous_seq, now, recipient_id),
            )
    return matched


def _unlock_session_in_tx(
    conn: sqlite3.Connection,
    session_id: str,
    now: float,
    *,
    reason: str = "human_unlock",
) -> Optional[sqlite3.Row]:
    """Unlock `scope_locked` and grant one-time scope re-anchoring inside an active `BEGIN IMMEDIATE` tx."""
    row = conn.execute("SELECT * FROM sessions WHERE session_id = ?;", (session_id,)).fetchone()
    if row is None:
        return None
    cur_sc = str(row["current_scope"] or "")
    sc_hist = _loads_list(row["scope_history_json"])
    already_unlocked = (
        bool(sc_hist)
        and isinstance(sc_hist[-1], dict)
        and bool(sc_hist[-1].get("allow_next_scope_change"))
    )
    if not already_unlocked:
        sc_hist.append(
            {
                "event": "human_scope_unlock",
                "prev_scope": cur_sc,
                "new_scope": cur_sc,
                "reason": _redact(str(reason or "human_unlock").strip())[:400],
                "allow_next_scope_change": True,
                "ts": round(now, 3),
                "iso": _utc_iso(now),
            }
        )
    conn.execute(
        """
        UPDATE sessions
        SET scope_locked = 0, scope_history_json = ?, updated_at = ?
        WHERE session_id = ?;
        """,
        (json.dumps(sc_hist, ensure_ascii=False), now, session_id),
    )
    return conn.execute("SELECT * FROM sessions WHERE session_id = ?;", (session_id,)).fetchone()


def unlock_session_scope(db_path: Path, session_id: str) -> Dict[str, Any]:
    """Unlock `scope_locked` on `session_id` and permit the next `initial_scope`/`current_scope` update."""
    sid, _, sid_err = normalize_session_id(session_id, allow_new=False)
    if sid_err:
        return {"ok": False, "error_code": "ERR_INVALID_SESSION_ID", "error": sid_err}

    eff_db = Path(db_path).expanduser().resolve()
    now = time.time()
    with _mindboard_tx(eff_db) as conn:
        updated_row = _unlock_session_in_tx(conn, sid, now, reason="human_unlock")
        if updated_row is None:
            _safe_rollback(conn)
            return {
                "ok": False,
                "error_code": "ERR_SESSION_NOT_FOUND",
                "session_id": sid,
                "error": f"Session `{sid}` not found.",
            }

    _notify_board_waiters(eff_db)
    refresh_mindboard_views(eff_db, session_id=sid, force_overview=True)
    return {
        "ok": True,
        "session_id": sid,
        "scope_locked": False,
        "unlocked": True,
        "initial_scope": str(updated_row["initial_scope"] or ""),
        "current_scope": str(updated_row["current_scope"] or ""),
        "rev": int(updated_row["rev"]),
    }


def post_human_annotation(
    db_path: Path,
    *,
    target_id: str,
    content: str,
    unlock_scope: bool = False,
) -> Dict[str, Any]:
    """Post a directed `from_id='human'` message to `target_id`, optionally unlocking its scope, and refresh views."""
    tid_clean, _, tid_err = normalize_session_id(target_id, allow_new=False)
    if tid_err:
        return {"ok": False, "error_code": "ERR_INVALID_TARGET_ID", "error": tid_err}

    clean_body = _redact(str(content or "").strip())[:MAX_POST_CHARS]
    if not clean_body:
        return {
            "ok": False,
            "error_code": "ERR_EMPTY_CONTENT",
            "error": "`content` cannot be empty for `post_human_annotation`.",
        }

    eff_db = Path(db_path).expanduser().resolve()
    now = time.time()
    scope_unlocked = False
    with _mindboard_tx(eff_db) as conn:
        cseq = _next_channel_seq_in_tx(conn, "direct", "human", [tid_clean])
        cur = conn.execute(
            """
            INSERT INTO board_messages (
                from_id, to_ids_json, kind, content, refs_json, reader_prediction,
                reply_to_seq, source_trust, created_at, priority, visibility, channel_seq
            ) VALUES ('human', ?, 'human_note', ?, '[]', '', NULL, 'human', ?, 10, 'direct', ?);
            """,
            (json.dumps([tid_clean], ensure_ascii=False), clean_body, now, cseq),
        )
        new_seq = int(cur.lastrowid or 0)
        if unlock_scope:
            unlocked_row = _unlock_session_in_tx(conn, tid_clean, now, reason="human_annotation_unlock")
            scope_unlocked = unlocked_row is not None

    _notify_board_waiters(eff_db)
    refresh_mindboard_views(eff_db, session_id=tid_clean if scope_unlocked else None, force_overview=True)
    return {
        "ok": True,
        "action": "post_human_annotation",
        "seq": new_seq,
        "channel_seq": cseq,
        "visibility": "direct",
        "from_id": "human",
        "target_id": tid_clean,
        "to_ids": [tid_clean],
        "delivery_scope": "direct",
        "kind": "human_note",
        "source_trust": "human",
        "scope_unlocked": scope_unlocked,
    }


def run_think(
    session_id: str = "new",
    title: Optional[str] = None,
    scope: Optional[str] = None,
    scope_reason: str = "",
    status: Optional[str] = None,
    session_status: Optional[str] = None,
    retention: Optional[str] = None,
    thought: Optional[str] = None,
    associations: Optional[str] = None,
    assumptions: Optional[str] = None,
    open_questions: Optional[List[str]] = None,
    reader_prediction: Optional[str] = None,
    skeleton: Optional[str] = None,
    slots: Optional[Dict[str, Any]] = None,
    extra_slots: Optional[Dict[str, Any]] = None,
    refs: Optional[List[str]] = None,
    expected_rev: Any = None,
    expected_pad_rev: Any = None,
    return_full_state: bool = False,
    *,
    action: str = "write",
    pad: Optional[Union[str, Sequence[str]]] = None,
    content: Optional[str] = None,
    target_id: Optional[str] = None,
    card: Optional[str] = None,
    visibility: Optional[str] = None,
    caller_id: Optional[str] = None,
    diff_from_rev: Optional[int] = None,
    include_content: bool = True,
    activity: Optional[str] = None,
    state_root: Optional[Union[Path, str]] = None,
    workspace_root: Optional[Union[Path, str]] = None,
    guard: Optional[WorkspaceGuard] = None,
    db_path: Optional[Union[Path, str]] = None,
    db_path_override: Optional[Union[Path, str]] = None,
    views_dir_override: Optional[Union[Path, str]] = None,
    isolation: str = "per_workspace",
    scope_guard: str = "record_only",
    by_human: bool = False,
    max_piggyback_chars: int = DEFAULT_PIGGYBACK_MAX_CHARS,
    flush_views: bool = False,
) -> Dict[str, Any]:
    """
    Manage session collaboration `card`, per-pad `shared|private` reasoning pads (`推理本`,
    `write | append | read | list | delete`), independent `pad_rev` ring history (`diff_from_rev`),
    and 90s live `activity` status without consuming peer board inbox cursors.
    Local files are the sole carrier for document/code bodies; store only source-verified reasoning & contracts in `pad`.
    """
    eff_action = str(action or "write").strip().lower() or "write"
    if eff_action not in THINK_ACTIONS:
        return {
            "ok": False,
            "error_code": "INVALID_PARAMETER",
            "action": action,
            "allowed_actions": list(THINK_ACTIONS),
            "error": f"Unknown think action `{action}`; expected one of {list(THINK_ACTIONS)}.",
        }

    eff_pad_vis: Optional[str] = None
    if visibility is not None and str(visibility).strip() != "":
        eff_pad_vis = str(visibility).strip().lower()
        if eff_pad_vis not in PAD_VISIBILITY_MODES:
            return {
                "ok": False,
                "error_code": "INVALID_PARAMETER",
                "visibility": visibility,
                "allowed_visibility": list(PAD_VISIBILITY_MODES),
                "error": f"Invalid pad `visibility` `{visibility}`; expected 'shared' or 'private'.",
            }

    eff_diff_rev: Optional[int] = None
    if diff_from_rev is not None:
        if isinstance(diff_from_rev, bool):
            return {
                "ok": False,
                "error_code": "INVALID_PARAMETER",
                "error": "`diff_from_rev` must be a non-negative integer.",
            }
        try:
            eff_diff_rev = int(diff_from_rev)
        except (TypeError, ValueError):
            return {
                "ok": False,
                "error_code": "INVALID_PARAMETER",
                "error": f"`diff_from_rev` must be a non-negative integer, got {diff_from_rev!r}.",
            }
        if eff_diff_rev < 0:
            return {
                "ok": False,
                "error_code": "INVALID_PARAMETER",
                "error": f"`diff_from_rev` must be >= 0, got {eff_diff_rev}.",
            }

    if expected_rev is not None:
        if isinstance(expected_rev, bool) or not isinstance(expected_rev, int) or expected_rev < 0:
            return {
                "ok": False,
                "error_code": "ERR_INVALID_EXPECTED_REV",
                "error": f"expected_rev must be a non-negative integer, got {type(expected_rev).__name__} ({expected_rev!r}).",
            }

    if expected_pad_rev is not None:
        if isinstance(expected_pad_rev, bool) or not isinstance(expected_pad_rev, int) or expected_pad_rev < 0:
            return {
                "ok": False,
                "error_code": "INVALID_PARAMETER",
                "error": f"`expected_pad_rev` must be a non-negative integer, got {type(expected_pad_rev).__name__} ({expected_pad_rev!r}).",
            }
        if eff_action not in ("write", "append", "delete"):
            return {
                "ok": False,
                "error_code": "INVALID_PARAMETER",
                "action": eff_action,
                "error": "`expected_pad_rev` is only supported on mutating pad actions ('write', 'append', 'delete').",
            }

    eff_db = resolve_mindboard_db_path(
        state_root=state_root,
        workspace_root=workspace_root,
        guard=guard,
        isolation=isolation,
        db_path=db_path_override if db_path_override is not None else db_path,
    )

    raw_tid = str(target_id or "").strip()
    tid_clean = ""
    if raw_tid:
        tid_clean, _, tid_err = normalize_session_id(raw_tid, allow_new=False)
        if tid_err:
            return {"ok": False, "error_code": "ERR_INVALID_TARGET_ID", "error": tid_err}

    explicit_caller_clean = (
        "human"
        if (by_human or str(caller_id or "").strip().lower() == "human")
        else extract_usable_caller_id(caller_id)
    )
    sid_usable_pre = "human" if by_human else extract_usable_caller_id(session_id)
    eff_caller_sid = explicit_caller_clean or sid_usable_pre
    if (
        not tid_clean
        and explicit_caller_clean
        and sid_usable_pre
        and explicit_caller_clean != sid_usable_pre
        and explicit_caller_clean != "human"
    ):
        tid_clean = sid_usable_pre

    # Cross-session `target_id` read/list path
    if tid_clean and eff_caller_sid != tid_clean and eff_caller_sid != "human":
        if eff_action not in ("read", "list"):
            return {
                "ok": False,
                "error_code": "ERR_CROSS_SESSION_WRITE_FORBIDDEN",
                "action": eff_action,
                "target_id": tid_clean,
                "error": "Cross-session `target_id` only supports read-only `action='read'` or `action='list'`.",
            }
        now_ro = time.time()
        if activity is not None and eff_caller_sid:
            with _mindboard_tx(eff_db) as conn_ro:
                _update_session_activity_in_tx(conn_ro, eff_caller_sid, activity, now_ro, guard=guard)
                peer_row = conn_ro.execute("SELECT * FROM sessions WHERE session_id = ?;", (tid_clean,)).fetchone()
            _notify_board_waiters(eff_db)
        else:
            with _managed_mindboard_db(eff_db).read_conn() as conn_ro:
                peer_row = conn_ro.execute("SELECT * FROM sessions WHERE session_id = ?;", (tid_clean,)).fetchone()

        if peer_row is None:
            return {
                "ok": False,
                "error_code": "ERR_SESSION_NOT_FOUND",
                "target_id": tid_clean,
                "error": f"Peer session `{tid_clean}` not found.",
            }

        peer_slots = _loads_dict(_row_val(peer_row, "slots_json", "{}"))
        peer_pads_meta = _extract_pads_meta(peer_slots)
        all_peer_pads = _extract_user_pads(peer_slots, include_private=True)
        visible_peer_pads = _extract_user_pads(peer_slots, include_private=False)
        peer_pads_idx = {k: len(v) for k, v in visible_peer_pads.items()}
        peer_pad_revs = _extract_pad_revs(peer_slots, include_private=False)
        peer_card = str(_row_val(peer_row, "current_scope", "") or _row_val(peer_row, "initial_scope", "") or "")
        peer_resp: Dict[str, Any] = {
            "ok": True,
            "action": eff_action,
            "session_id": eff_caller_sid or tid_clean,
            "target_id": tid_clean,
            "rev": int(_row_val(peer_row, "rev", 0) or 0),
            "card": peer_card,
            "status": str(_row_val(peer_row, "status", "active") or "active"),
            "pads_index": peer_pads_idx,
            "pad_revs": peer_pad_revs,
        }
        peer_pad_refs = _extract_pad_refs(peer_slots, include_private=False)
        peer_oq = [str(x) for x in _loads_list(_row_val(peer_row, "open_questions_json", "[]")) if str(x).strip()]
        if peer_pad_refs:
            peer_resp["pad_refs"] = peer_pad_refs
        if peer_oq:
            peer_resp["open_questions"] = peer_oq
        if eff_action == "list":
            peer_resp["pad_visibilities"] = {k: "shared" for k in peer_pads_idx}
            with _managed_mindboard_db(eff_db).read_conn() as conn_ps:
                peer_resp["pad_signoffs"] = _query_session_pad_signoffs(conn_ps, tid_clean, visible_peer_pads)
        if eff_action == "read":
            req_pads_peer = _parse_pad_names_arg(pad, split_commas=True)
            for rp in req_pads_peer:
                if _is_reserved_slot_key(rp):
                    return {
                        "ok": False,
                        "error_code": "ERR_RESERVED_PAD_NAME",
                        "pad": rp,
                        "error": f"Pad name `{rp}` is reserved for internal system metadata.",
                    }
                if rp in all_peer_pads and _get_pad_visibility(peer_pads_meta, rp) == "private":
                    return {
                        "ok": False,
                        "error_code": "ERR_PAD_PRIVATE",
                        "fault_kind": "permission_denied",
                        "retryable": False,
                        "target_id": tid_clean,
                        "pad": rp,
                        "caller_id": eff_caller_sid,
                        "error": f"Pad `{rp}` on `{tid_clean}` has visibility='private' and cannot be read by peer `{eff_caller_sid or 'anonymous'}` (permanent isolation — do not retry).",
                    }
            matched_peer_pads = {p: visible_peer_pads[p] for p in req_pads_peer if p in visible_peer_pads}
            if include_content or eff_diff_rev is None:
                peer_resp["pads"] = matched_peer_pads
            if len(req_pads_peer) == 1 and req_pads_peer[0] in peer_pad_revs:
                peer_resp["pad_rev"] = peer_pad_revs[req_pads_peer[0]]
            missing_peer = [p for p in req_pads_peer if p not in visible_peer_pads]
            if missing_peer:
                peer_resp["missing_pads"] = missing_peer
            if eff_diff_rev is not None and matched_peer_pads:
                diffs_peer: Dict[str, str] = {}
                for p_nm in matched_peer_pads:
                    d_str, cur_pr, avail_pr = _compute_pad_unified_diff(peer_slots, p_nm, eff_diff_rev)
                    if d_str is None:
                        return {
                            "ok": False,
                            "error_code": "ERR_DIFF_REV_NOT_FOUND",
                            "target_id": tid_clean,
                            "pad": p_nm,
                            "diff_from_rev": eff_diff_rev,
                            "pad_rev": cur_pr,
                            "available_revs": avail_pr,
                            "error": f"Requested `diff_from_rev={eff_diff_rev}` is unavailable for pad `{p_nm}` (current pad_rev={cur_pr}).",
                        }
                    diffs_peer[p_nm] = d_str
                    peer_resp["pad_rev"] = cur_pr
                peer_resp["diff_from_rev"] = eff_diff_rev
                if len(matched_peer_pads) > 1:
                    peer_resp["diffs"] = diffs_peer
                peer_resp["unified_diff"] = "\n".join(v for v in diffs_peer.values() if v)
        return peer_resp

    sid, minted, sid_err = normalize_session_id(session_id or tid_clean, allow_new=True)
    if sid_err:
        return {"ok": False, "error_code": "ERR_INVALID_SESSION_ID", "error": sid_err}

    eff_status_in = status if status is not None else session_status
    has_mutating_meta = any(
        x is not None
        for x in (
            card,
            scope,
            title,
            eff_status_in,
            retention,
            thought,
            associations,
            assumptions,
            open_questions,
            reader_prediction,
            skeleton,
            slots,
            extra_slots,
            refs,
        )
    )

    if eff_action in ("read", "list") and not has_mutating_meta:
        req_pads_self = _parse_pad_names_arg(pad, split_commas=True) if eff_action == "read" else []
        for rp in req_pads_self:
            if _is_reserved_slot_key(rp):
                return {
                    "ok": False,
                    "error_code": "ERR_RESERVED_PAD_NAME",
                    "pad": rp,
                    "error": f"Pad name `{rp}` is reserved for internal system metadata.",
                }
        now_sr = time.time()
        if activity is not None and not minted and not by_human:
            with _mindboard_tx(eff_db) as conn_sr:
                _update_session_activity_in_tx(conn_sr, sid, activity, now_sr, guard=guard)
                self_row = conn_sr.execute("SELECT * FROM sessions WHERE session_id = ?;", (sid,)).fetchone()
            _notify_board_waiters(eff_db)
        else:
            with _managed_mindboard_db(eff_db).read_conn() as conn_sr:
                self_row = conn_sr.execute("SELECT * FROM sessions WHERE session_id = ?;", (sid,)).fetchone()

        self_slots = _loads_dict(_row_val(self_row, "slots_json", "{}")) if self_row is not None else {}
        self_pads_meta = _extract_pads_meta(self_slots)
        self_pads = _extract_user_pads(self_slots, include_private=True)
        self_pads_idx = {k: len(v) for k, v in self_pads.items()}
        self_pad_revs = _extract_pad_revs(self_slots, include_private=True)
        self_card = (
            str(_row_val(self_row, "current_scope", "") or _row_val(self_row, "initial_scope", "") or "")
            if self_row is not None
            else ""
        )
        self_resp: Dict[str, Any] = {
            "ok": True,
            "action": eff_action,
            "session_id": sid,
            "rev": int(_row_val(self_row, "rev", 0) or 0) if self_row is not None else 0,
            "card": self_card,
            "status": str(_row_val(self_row, "status", "active") or "active") if self_row is not None else "active",
            "pads_index": self_pads_idx,
            "pad_revs": self_pad_revs,
        }
        self_pad_refs = _extract_pad_refs(self_slots, include_private=True)
        self_vis_refs = _resolve_visible_session_refs(self_row, allow_private=True) if self_row is not None else []
        self_oq = (
            [str(x) for x in _loads_list(_row_val(self_row, "open_questions_json", "[]")) if str(x).strip()]
            if self_row is not None
            else []
        )
        if self_pad_refs:
            self_resp["pad_refs"] = self_pad_refs
        if self_vis_refs:
            self_resp["refs"] = self_vis_refs
        if self_oq:
            self_resp["open_questions"] = self_oq
        if minted:
            self_resp["minted_new_id"] = True
        if eff_action == "list":
            self_resp["pad_visibilities"] = {k: _get_pad_visibility(self_pads_meta, k) for k in self_pads_idx}
            with _managed_mindboard_db(eff_db).read_conn() as conn_ss:
                self_resp["pad_signoffs"] = _query_session_pad_signoffs(conn_ss, sid, self_pads)
        if eff_action == "read":
            matched_self_pads = {p: self_pads[p] for p in req_pads_self if p in self_pads}
            if include_content or eff_diff_rev is None:
                self_resp["pads"] = matched_self_pads
            if len(req_pads_self) == 1 and req_pads_self[0] in self_pad_revs:
                self_resp["pad_rev"] = self_pad_revs[req_pads_self[0]]
            missing_self = [p for p in req_pads_self if p not in self_pads]
            if missing_self:
                self_resp["missing_pads"] = missing_self
            if eff_diff_rev is not None and matched_self_pads:
                diffs_self: Dict[str, str] = {}
                for p_nm in matched_self_pads:
                    d_str, cur_pr, avail_pr = _compute_pad_unified_diff(self_slots, p_nm, eff_diff_rev)
                    if d_str is None:
                        return {
                            "ok": False,
                            "error_code": "ERR_DIFF_REV_NOT_FOUND",
                            "pad": p_nm,
                            "diff_from_rev": eff_diff_rev,
                            "pad_rev": cur_pr,
                            "available_revs": avail_pr,
                            "error": f"Requested `diff_from_rev={eff_diff_rev}` is unavailable for pad `{p_nm}` (current pad_rev={cur_pr}).",
                        }
                    diffs_self[p_nm] = d_str
                    self_resp["pad_rev"] = cur_pr
                self_resp["diff_from_rev"] = eff_diff_rev
                if len(matched_self_pads) > 1:
                    self_resp["diffs"] = diffs_self
                self_resp["unified_diff"] = "\n".join(v for v in diffs_self.values() if v)
        return self_resp

    pad_names_mut: List[str] = []
    if eff_action == "delete":
        pad_names_mut = _parse_pad_names_arg(pad, split_commas=True)
        if not pad_names_mut:
            return {
                "ok": False,
                "error_code": "ERR_PAD_REQUIRED",
                "action": "delete",
                "error": "`action='delete'` requires a non-empty `pad` name.",
            }
    elif eff_action == "append":
        pad_names_mut = _parse_pad_names_arg(pad, split_commas=False)
        if not pad_names_mut:
            return {
                "ok": False,
                "error_code": "ERR_PAD_REQUIRED",
                "action": "append",
                "error": "`action='append'` requires a non-empty `pad` name.",
            }
    elif eff_action == "write" and pad is not None and str(pad).strip() != "":
        pad_names_mut = _parse_pad_names_arg(pad, split_commas=False)

    for pn in pad_names_mut:
        if _is_reserved_slot_key(pn):
            return {
                "ok": False,
                "error_code": "ERR_RESERVED_PAD_NAME",
                "pad": pn,
                "error": f"Pad name `{pn}` is reserved for internal system metadata.",
            }

    if expected_pad_rev is not None and not pad_names_mut:
        return {
            "ok": False,
            "error_code": "ERR_PAD_REQUIRED",
            "error": "`expected_pad_rev` requires a non-empty target `pad` name.",
        }

    clean_in_refs: Optional[List[str]] = (
        _clean_str_list(refs, max_items=MAX_REFS, max_item_chars=260, guard=guard) if refs is not None else None
    )

    pad_text_in: Optional[str] = None
    if eff_action in ("write", "append") and pad_names_mut:
        if content is not None or eff_action == "append" or (eff_pad_vis is None and clean_in_refs is None):
            pad_text_in = _redact(str(content if content is not None else ""), guard)
            if eff_action == "write" and len(pad_text_in) > MAX_SLOT_CHARS:
                return {
                    "ok": False,
                    "error_code": "ERR_PAD_TOO_LARGE",
                    "pad": pad_names_mut[0],
                    "max_chars": MAX_SLOT_CHARS,
                    "actual_chars": len(pad_text_in),
                    "error": (
                        f"Reasoning pad (`推理本`) `{pad_names_mut[0]}` exceeds maximum length ({len(pad_text_in)} > {MAX_SLOT_CHARS} chars). "
                        "Keep only verified reasoning steps & contracts in `pad` (write document/code bodies directly to local files), or split into focused reasoning pads."
                    ),
                }

    merged_slot_updates: Optional[Dict[str, Any]] = None
    if slots is not None or extra_slots is not None:
        if (slots is not None and not isinstance(slots, dict)) or (extra_slots is not None and not isinstance(extra_slots, dict)):
            return {
                "ok": False,
                "error_code": "ERR_INVALID_SLOTS",
                "error": "`slots` / `extra_slots` must be a JSON object mapping slot names to text.",
            }
        merged_slot_updates = {}
        if extra_slots:
            merged_slot_updates.update(extra_slots)
        if slots:
            merged_slot_updates.update(slots)

    sg_lock_initial = str(scope_guard).strip().lower() == "lock_initial"
    now = time.time()
    mutated_pad_meta: Optional[Dict[str, Any]] = None
    human_unread: List[Dict[str, Any]] = []

    with _mindboard_tx(eff_db) as conn:
        existing = conn.execute("SELECT * FROM sessions WHERE session_id = ?;", (sid,)).fetchone()
        if existing is None:
            if expected_pad_rev is not None and expected_pad_rev != 0:
                _safe_rollback(conn)
                return {
                    "ok": False,
                    "optimistic_lock_conflict": True,
                    "error_code": "ERR_PAD_REV_CONFLICT",
                    "session_id": sid,
                    "pad": pad_names_mut[0],
                    "expected_pad_rev": expected_pad_rev,
                    "current_pad_rev": 0,
                    "pad_rev": 0,
                    "error": (
                        f"Pad CAS conflict on `{sid}` pad `{pad_names_mut[0]}`: "
                        f"current_pad_rev=0 != expected_pad_rev={expected_pad_rev}."
                    ),
                }
            if expected_rev is not None and expected_rev != 0:
                _safe_rollback(conn)
                return {
                    "ok": False,
                    "error_code": "ERR_REV_CONFLICT",
                    "session_id": sid,
                    "expected_rev": expected_rev,
                    "current_rev": 0,
                    "current_state": None,
                    "error": f"CAS conflict on `{sid}`: session does not exist yet (current_rev=0, expected_rev={expected_rev}).",
                }
            raw_card_or_scope = card if card is not None else scope
            clean_sc = _redact(str(raw_card_or_scope or "").strip(), guard)[:MAX_SCOPE_CHARS]
            init_sc = clean_sc
            cur_sc = clean_sc
            sc_hist: List[Dict[str, Any]] = []
            if clean_sc:
                sc_hist.append(
                    {
                        "prev_scope": "",
                        "new_scope": clean_sc,
                        "reason": _redact(str(scope_reason or ("card_init" if card is not None else "initial")).strip(), guard)[:400],
                        "ts": round(now, 3),
                        "iso": _utc_iso(now),
                    }
                )

            cur_slots: Dict[str, Any] = {
                CARD_REFS_SLOT_KEY: list(clean_in_refs) if (not pad_names_mut and clean_in_refs is not None) else [],
            }
            if merged_slot_updates:
                for k, v in merged_slot_updates.items():
                    ks = str(k).strip()[:64]
                    if _is_reserved_slot_key(ks):
                        continue
                    if v is not None and v != "":
                        clean_sv = _redact(str(v), guard)[:MAX_SLOT_CHARS]
                        cur_slots[ks] = clean_sv
                        _record_pad_mutation_meta(cur_slots, ks, clean_sv, now, visibility="shared", bump_rev=True)
                        if len(_extract_user_pads(cur_slots)) >= MAX_SLOTS_KEYS:
                            break

            if eff_action in ("write", "append") and pad_names_mut:
                tgt_pad = pad_names_mut[0]
                eff_body_new = pad_text_in if pad_text_in is not None else ""
                prev_p = cur_slots.get(tgt_pad, "") if isinstance(cur_slots.get(tgt_pad), str) else ""
                if eff_action == "append" and prev_p:
                    sep = "" if (prev_p.endswith("\n") or eff_body_new.startswith("\n") or not eff_body_new) else "\n"
                    next_p = prev_p + sep + eff_body_new
                else:
                    next_p = eff_body_new
                if len(next_p) > MAX_SLOT_CHARS:
                    _safe_rollback(conn)
                    return {
                        "ok": False,
                        "error_code": "ERR_PAD_TOO_LARGE",
                        "pad": tgt_pad,
                        "max_chars": MAX_SLOT_CHARS,
                        "actual_chars": len(next_p),
                        "error": (
                            f"Reasoning pad (`推理本`) `{tgt_pad}` exceeds maximum length ({len(next_p)} > {MAX_SLOT_CHARS} chars). "
                            "Keep only verified reasoning steps & contracts in `pad` (write document/code bodies directly to local files), or split into focused reasoning pads."
                        ),
                    }
                if tgt_pad not in cur_slots and len(_extract_user_pads(cur_slots)) >= MAX_SLOTS_KEYS:
                    _safe_rollback(conn)
                    return {
                        "ok": False,
                        "error_code": "ERR_TOO_MANY_PADS",
                        "max_pads": MAX_SLOTS_KEYS,
                        "error": f"Maximum number of reasoning pads ({MAX_SLOTS_KEYS}) reached; delete or merge existing pads.",
                    }
                cur_slots[tgt_pad] = next_p
                mutated_pad_meta = _record_pad_mutation_meta(
                    cur_slots,
                    tgt_pad,
                    next_p,
                    now,
                    visibility=eff_pad_vis,
                    bump_rev=True,
                    pad_refs=clean_in_refs,
                )
            elif eff_action == "delete" and pad_names_mut:
                for dp in pad_names_mut:
                    cur_slots.pop(dp, None)
                    _remove_pad_meta(cur_slots, dp)

            eff_assoc = _redact(
                str(associations if associations is not None else (cur_slots.get("associations", "") if merged_slot_updates and "associations" in merged_slot_updates else "")),
                guard,
            )[:MAX_SLOT_CHARS]
            eff_assump = _redact(
                str(assumptions if assumptions is not None else (cur_slots.get("assumptions", "") if merged_slot_updates and "assumptions" in merged_slot_updates else "")),
                guard,
            )[:MAX_SLOT_CHARS]
            eff_rpred = _redact(
                str(reader_prediction if reader_prediction is not None else (cur_slots.get("reader_prediction", "") if merged_slot_updates and "reader_prediction" in merged_slot_updates else "")),
                guard,
            )[:MAX_SLOT_CHARS]
            eff_skel = _redact(
                str(skeleton if skeleton is not None else (cur_slots.get("skeleton", "") if merged_slot_updates and "skeleton" in merged_slot_updates else "")),
                guard,
            )[:MAX_SLOT_CHARS]
            eff_thought = _redact(str(thought or ""), guard)[:MAX_THOUGHT_CHARS]
            eff_title = _redact(str(title or "").strip(), guard)[:MAX_TITLE_CHARS]
            if not eff_title and card is not None and clean_sc:
                eff_title = _extract_card_title_summary(clean_sc)
            default_st = "active" if (card is not None or pad is not None or activity is not None) else "exploring"
            eff_st = str(eff_status_in or default_st).strip()[:40] or default_st
            eff_ret = str(retention or "working").strip()[:40] or "working"
            eff_oq = _clean_str_list(open_questions, max_items=MAX_OPEN_QUESTIONS, max_item_chars=600, guard=guard)
            eff_refs = _compute_session_refs_union(cur_slots, include_private=False)
            new_rev = 1
            eff_scope_locked_init = 1 if (card is None and sg_lock_initial and bool(init_sc)) else 0

            conn.execute(
                """
                INSERT INTO sessions (
                    session_id, title, initial_scope, current_scope, scope_history_json,
                    status, retention, thought, associations, assumptions,
                    open_questions_json, reader_prediction, skeleton, slots_json, refs_json,
                    scope_locked, rev, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    sid,
                    eff_title,
                    init_sc,
                    cur_sc,
                    json.dumps(sc_hist, ensure_ascii=False),
                    eff_st,
                    eff_ret,
                    eff_thought,
                    eff_assoc,
                    eff_assump,
                    json.dumps(eff_oq, ensure_ascii=False),
                    eff_rpred,
                    eff_skel,
                    json.dumps(cur_slots, ensure_ascii=False),
                    json.dumps(eff_refs, ensure_ascii=False),
                    eff_scope_locked_init,
                    new_rev,
                    now,
                    now,
                ),
            )
        else:
            cur_rev = int(existing["rev"])
            prev_updated_at = float(_row_val(existing, "updated_at", now) or now)
            if expected_pad_rev is not None:
                slots_cas = _loads_dict(existing["slots_json"])
                up_cas = _extract_user_pads(slots_cas, include_private=True)
                pm_cas = _extract_pads_meta(slots_cas)
                tgt_cas = pad_names_mut[0]
                cur_pad_rev_cas = _get_pad_rev(pm_cas, tgt_cas, exists=(tgt_cas in up_cas))
                if cur_pad_rev_cas != expected_pad_rev:
                    _safe_rollback(conn)
                    return {
                        "ok": False,
                        "optimistic_lock_conflict": True,
                        "error_code": "ERR_PAD_REV_CONFLICT",
                        "session_id": sid,
                        "pad": tgt_cas,
                        "expected_pad_rev": expected_pad_rev,
                        "current_pad_rev": cur_pad_rev_cas,
                        "pad_rev": cur_pad_rev_cas,
                        "error": (
                            f"Pad CAS conflict on `{sid}` pad `{tgt_cas}`: "
                            f"current_pad_rev={cur_pad_rev_cas} != expected_pad_rev={expected_pad_rev}."
                        ),
                    }
            if expected_rev is not None and cur_rev != expected_rev:
                cur_state = _session_row_to_full_dict(existing, include_scope_history=True)
                _safe_rollback(conn)
                return {
                    "ok": False,
                    "error_code": "ERR_REV_CONFLICT",
                    "session_id": sid,
                    "expected_rev": expected_rev,
                    "current_rev": cur_rev,
                    "current_state": cur_state,
                    "error": f"CAS conflict on `{sid}`: current_rev={cur_rev} != expected_rev={expected_rev}. Inspect `current_state` before retrying.",
                }

            init_sc = str(existing["initial_scope"] or "")
            cur_sc = str(existing["current_scope"] or "")
            sc_hist = _loads_list(existing["scope_history_json"])
            human_unlock_pending = (
                bool(sc_hist)
                and isinstance(sc_hist[-1], dict)
                and bool(sc_hist[-1].get("allow_next_scope_change"))
            )
            eff_scope_locked_int = int(existing["scope_locked"])
            is_locked = (bool(eff_scope_locked_int) or sg_lock_initial) and not human_unlock_pending

            if card is not None:
                cand_card = _redact(str(card).strip(), guard)[:MAX_SCOPE_CHARS]
                if cand_card != cur_sc:
                    if cand_card and not init_sc:
                        init_sc = cand_card
                    sc_hist.append(
                        {
                            "prev_scope": cur_sc,
                            "new_scope": cand_card,
                            "reason": _redact(str(scope_reason or "card_update").strip(), guard)[:400],
                            "ts": round(now, 3),
                            "iso": _utc_iso(now),
                        }
                    )
                    cur_sc = cand_card
            elif scope is not None:
                cand_sc = _redact(str(scope).strip(), guard)[:MAX_SCOPE_CHARS]
                if cand_sc and cand_sc != cur_sc:
                    if init_sc and is_locked and not by_human:
                        _safe_rollback(conn)
                        return {
                            "ok": False,
                            "error_code": "ERR_SCOPE_LOCKED",
                            "session_id": sid,
                            "initial_scope": init_sc,
                            "current_scope": cur_sc,
                            "attempted_scope": cand_sc,
                            "error": (
                                f"Scope guard (`lock_initial`) blocked changing scope on `{sid}` from `{cur_sc}` to `{cand_sc}`. "
                                "Post to `blackboard` to coordinate across boundaries or request human approval."
                            ),
                        }
                    if not init_sc:
                        init_sc = cand_sc
                    sc_hist.append(
                        {
                            "prev_scope": cur_sc,
                            "new_scope": cand_sc,
                            "reason": _redact(str(scope_reason or "updated").strip(), guard)[:400],
                            "ts": round(now, 3),
                            "iso": _utc_iso(now),
                        }
                    )
                    cur_sc = cand_sc
                    eff_scope_locked_int = 1 if sg_lock_initial else 0

            cur_slots = _loads_dict(existing["slots_json"])
            if CARD_REFS_SLOT_KEY not in cur_slots:
                existing_pr_set = {
                    r
                    for rl in _extract_pad_refs(cur_slots, include_private=True).values()
                    for r in rl
                }
                cur_slots[CARD_REFS_SLOT_KEY] = [
                    x
                    for x in _clean_str_list(_loads_list(existing["refs_json"]), max_items=MAX_REFS, max_item_chars=260, guard=guard)
                    if x not in existing_pr_set
                ]
            if merged_slot_updates is not None:
                for k, v in merged_slot_updates.items():
                    ks = str(k).strip()[:64]
                    if _is_reserved_slot_key(ks):
                        continue
                    if v is None or v == "":
                        cur_slots.pop(ks, None)
                        _remove_pad_meta(cur_slots, ks)
                    else:
                        if ks in cur_slots or len(_extract_user_pads(cur_slots)) < MAX_SLOTS_KEYS:
                            had_k = isinstance(cur_slots.get(ks), str)
                            prev_kv = cur_slots.get(ks) if had_k else None
                            clean_sv = _redact(str(v), guard)[:MAX_SLOT_CHARS]
                            cur_slots[ks] = clean_sv
                            _record_pad_mutation_meta(
                                cur_slots,
                                ks,
                                clean_sv,
                                now,
                                prev_text=prev_kv,
                                prev_ts=prev_updated_at,
                                bump_rev=True,
                            )

            if eff_action in ("write", "append") and pad_names_mut:
                tgt_pad = pad_names_mut[0]
                had_prev = isinstance(cur_slots.get(tgt_pad), str)
                prev_p = cur_slots.get(tgt_pad, "") if had_prev else ""
                old_pad_refs_list = _extract_pad_refs(cur_slots, include_private=True).get(tgt_pad, [])
                next_pad_refs_mut: Optional[List[str]] = None
                if clean_in_refs is not None:
                    if eff_action == "append" and old_pad_refs_list:
                        merged_pr: List[str] = list(old_pad_refs_list)
                        for cr_item in clean_in_refs:
                            if cr_item not in merged_pr and len(merged_pr) < MAX_REFS:
                                merged_pr.append(cr_item)
                        next_pad_refs_mut = merged_pr
                    else:
                        next_pad_refs_mut = list(clean_in_refs)
                elif had_prev:
                    next_pad_refs_mut = list(old_pad_refs_list)

                if eff_action == "write" and content is None and (eff_pad_vis is not None or clean_in_refs is not None) and had_prev:
                    mutated_pad_meta = _record_pad_mutation_meta(
                        cur_slots,
                        tgt_pad,
                        prev_p,
                        now,
                        prev_text=prev_p,
                        prev_ts=prev_updated_at,
                        visibility=eff_pad_vis,
                        bump_rev=False,
                        pad_refs=next_pad_refs_mut,
                    )
                else:
                    eff_body_mut = pad_text_in if pad_text_in is not None else ""
                    if eff_action == "append" and prev_p:
                        sep = "" if (prev_p.endswith("\n") or eff_body_mut.startswith("\n") or not eff_body_mut) else "\n"
                        next_p = prev_p + sep + eff_body_mut
                    else:
                        next_p = eff_body_mut
                    if len(next_p) > MAX_SLOT_CHARS:
                        _safe_rollback(conn)
                        return {
                            "ok": False,
                            "error_code": "ERR_PAD_TOO_LARGE",
                            "pad": tgt_pad,
                            "max_chars": MAX_SLOT_CHARS,
                            "actual_chars": len(next_p),
                            "error": (
                                f"Reasoning pad (`推理本`) `{tgt_pad}` exceeds maximum length ({len(next_p)} > {MAX_SLOT_CHARS} chars). "
                                "Keep only verified reasoning steps & contracts in `pad` (write document/code bodies directly to local files), or split into focused reasoning pads."
                            ),
                        }
                    if tgt_pad not in cur_slots and len(_extract_user_pads(cur_slots)) >= MAX_SLOTS_KEYS:
                        _safe_rollback(conn)
                        return {
                            "ok": False,
                            "error_code": "ERR_TOO_MANY_PADS",
                            "max_pads": MAX_SLOTS_KEYS,
                            "error": f"Maximum number of reasoning pads ({MAX_SLOTS_KEYS}) reached; delete or merge existing pads.",
                        }
                    cur_slots[tgt_pad] = next_p
                    mutated_pad_meta = _record_pad_mutation_meta(
                        cur_slots,
                        tgt_pad,
                        next_p,
                        now,
                        prev_text=(prev_p if had_prev else None),
                        prev_ts=prev_updated_at,
                        visibility=eff_pad_vis,
                        bump_rev=True,
                        pad_refs=next_pad_refs_mut,
                    )
            elif eff_action == "delete" and pad_names_mut:
                for dp in pad_names_mut:
                    cur_slots.pop(dp, None)
                    _remove_pad_meta(cur_slots, dp)
            elif not pad_names_mut and clean_in_refs is not None:
                cur_slots[CARD_REFS_SLOT_KEY] = list(clean_in_refs)

            eff_title = _redact(str(title).strip(), guard)[:MAX_TITLE_CHARS] if title is not None else str(existing["title"] or "")
            if not eff_title and card is not None and cur_sc:
                eff_title = _extract_card_title_summary(cur_sc)
            eff_st = (str(eff_status_in).strip()[:40] or "exploring") if eff_status_in is not None else str(existing["status"] or "exploring")
            eff_ret = (str(retention).strip()[:40] or "working") if retention is not None else str(existing["retention"] or "working")
            eff_thought = _redact(str(thought), guard)[:MAX_THOUGHT_CHARS] if thought is not None else str(existing["thought"] or "")
            eff_assoc = (
                _redact(str(associations), guard)[:MAX_SLOT_CHARS]
                if associations is not None
                else (
                    _redact(str(merged_slot_updates["associations"]), guard)[:MAX_SLOT_CHARS]
                    if (merged_slot_updates and "associations" in merged_slot_updates and merged_slot_updates["associations"] is not None)
                    else str(existing["associations"] or "")
                )
            )
            eff_assump = (
                _redact(str(assumptions), guard)[:MAX_SLOT_CHARS]
                if assumptions is not None
                else (
                    _redact(str(merged_slot_updates["assumptions"]), guard)[:MAX_SLOT_CHARS]
                    if (merged_slot_updates and "assumptions" in merged_slot_updates and merged_slot_updates["assumptions"] is not None)
                    else str(existing["assumptions"] or "")
                )
            )
            eff_rpred = (
                _redact(str(reader_prediction), guard)[:MAX_SLOT_CHARS]
                if reader_prediction is not None
                else (
                    _redact(str(merged_slot_updates["reader_prediction"]), guard)[:MAX_SLOT_CHARS]
                    if (merged_slot_updates and "reader_prediction" in merged_slot_updates and merged_slot_updates["reader_prediction"] is not None)
                    else str(existing["reader_prediction"] or "")
                )
            )
            eff_skel = (
                _redact(str(skeleton), guard)[:MAX_SLOT_CHARS]
                if skeleton is not None
                else (
                    _redact(str(merged_slot_updates["skeleton"]), guard)[:MAX_SLOT_CHARS]
                    if (merged_slot_updates and "skeleton" in merged_slot_updates and merged_slot_updates["skeleton"] is not None)
                    else str(existing["skeleton"] or "")
                )
            )
            eff_oq = (
                _clean_str_list(open_questions, max_items=MAX_OPEN_QUESTIONS, max_item_chars=600, guard=guard)
                if open_questions is not None
                else _loads_list(existing["open_questions_json"])
            )
            eff_refs = _compute_session_refs_union(cur_slots, include_private=False)
            new_rev = cur_rev + 1

            conn.execute(
                """
                UPDATE sessions SET
                    title = ?, initial_scope = ?, current_scope = ?, scope_history_json = ?,
                    status = ?, retention = ?, thought = ?, associations = ?, assumptions = ?,
                    open_questions_json = ?, reader_prediction = ?, skeleton = ?,
                    slots_json = ?, refs_json = ?, scope_locked = ?, rev = ?, updated_at = ?
                WHERE session_id = ?;
                """,
                (
                    eff_title,
                    init_sc,
                    cur_sc,
                    json.dumps(sc_hist, ensure_ascii=False),
                    eff_st,
                    eff_ret,
                    eff_thought,
                    eff_assoc,
                    eff_assump,
                    json.dumps(eff_oq, ensure_ascii=False),
                    eff_rpred,
                    eff_skel,
                    json.dumps(cur_slots, ensure_ascii=False),
                    json.dumps(eff_refs, ensure_ascii=False),
                    eff_scope_locked_int,
                    new_rev,
                    now,
                    sid,
                ),
            )

        if not by_human:
            if activity is not None:
                _update_session_activity_in_tx(conn, sid, activity, now, guard=guard)
            human_unread = _consume_unread_in_tx(
                conn,
                sid,
                max_chars=max_piggyback_chars,
                wrap_untrusted=True,
                human_only=True,
            )

        saved_row = conn.execute("SELECT * FROM sessions WHERE session_id = ?;", (sid,)).fetchone()

    _notify_board_waiters(eff_db)
    refresh_mindboard_views(
        eff_db,
        session_id=sid,
        force_overview=flush_views,
        views_dir_override=views_dir_override,
    )

    assert saved_row is not None
    full_doc = _session_row_to_full_dict(saved_row, include_scope_history=True)
    init_s = full_doc["initial_scope"]
    cur_s = full_doc["current_scope"]
    anchor = f"{init_s} -> {cur_s}" if (init_s and init_s != cur_s) else (cur_s or init_s)
    slot_chars = {
        k: len(str(full_doc.get(k) or ""))
        for k in ("thought", "skeleton", "associations", "assumptions", "reader_prediction")
        if full_doc.get(k)
    }
    for sk, sv in (full_doc.get("slots") or {}).items():
        slot_chars[f"slots.{sk}"] = len(str(sv or ""))

    resp: Dict[str, Any] = {
        "ok": True,
        "session_id": sid,
        "action": eff_action,
        "rev": int(full_doc["rev"]),
        "card": full_doc["card"],
        "status": full_doc["status"],
        "pads_index": full_doc["pads_index"],
        "pad_revs": full_doc["pad_revs"],
        "scope_anchor": anchor,
        "open_questions_count": full_doc["open_questions_count"],
        "slot_chars": slot_chars,
    }
    if mutated_pad_meta is not None:
        resp["pad_rev"] = int(mutated_pad_meta["pad_rev"])
        resp["pad_visibility"] = str(mutated_pad_meta["visibility"])
    out_pad_refs = full_doc.get("pad_refs") or {}
    if out_pad_refs:
        resp["pad_refs"] = out_pad_refs
    if not pad_names_mut and full_doc.get("refs"):
        resp["refs"] = full_doc["refs"]
    if full_doc.get("open_questions"):
        resp["open_questions"] = full_doc["open_questions"]
    if minted:
        resp["minted_new_id"] = True
    if return_full_state:
        resp["state"] = full_doc
    if human_unread:
        resp["_incoming_messages"] = human_unread
    return resp


def ingest_human_outbox(db_path: Path) -> int:
    """Ingest optional `<mindboard_dir>/human_notes.jsonl` lines into `board_messages` atomically."""
    eff_db = Path(db_path).expanduser().resolve()
    outbox_fp = eff_db.parent / "human_notes.jsonl"
    if not outbox_fp.is_file():
        return 0
    processing_fp = eff_db.parent / f".human_notes_{int(time.time() * 1000)}_{secrets.token_hex(2)}.processing"
    try:
        os.replace(str(outbox_fp), str(processing_fp))
    except OSError:
        return 0
    count = 0
    try:
        raw_lines = processing_fp.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return 0
    finally:
        with contextlib.suppress(OSError):
            processing_fp.unlink()
    if not raw_lines:
        return 0
    with _mindboard_tx(eff_db) as conn:
        for ln in raw_lines:
            s = ln.strip()
            if not s:
                continue
            try:
                item = json.loads(s)
            except Exception:
                continue
            if not isinstance(item, dict):
                continue
            body = _redact(str(item.get("content") or item.get("message") or "").strip())[:MAX_POST_CHARS]
            if not body:
                continue
            targets = _clean_str_list(item.get("to_ids") or item.get("session_id"), max_items=16, max_item_chars=80)
            eff_vis = "direct" if targets else "public"
            from_s = str(item.get("from_id") or "human")[:64]
            cseq = _next_channel_seq_in_tx(conn, eff_vis, from_s, targets)
            conn.execute(
                """
                INSERT INTO board_messages (
                    from_id, to_ids_json, kind, content, refs_json, reader_prediction,
                    reply_to_seq, source_trust, created_at, priority, visibility, channel_seq
                ) VALUES (?, ?, ?, ?, ?, '', NULL, 'human', ?, 10, ?, ?);
                """,
                (
                    from_s,
                    json.dumps(targets, ensure_ascii=False),
                    str(item.get("kind") or "human_note")[:40],
                    body,
                    json.dumps(_clean_str_list(item.get("refs"), max_items=16), ensure_ascii=False),
                    time.time(),
                    eff_vis,
                    cseq,
                ),
            )
            count += 1
    if count > 0:
        _notify_board_waiters(eff_db)
    return count


def run_blackboard(
    action: str = "inspect_board",
    session_id: str = "",
    target_id: str = "",
    content: str = "",
    to_ids: Optional[Union[List[str], str]] = None,
    kind: str = "note",
    refs: Optional[List[str]] = None,
    reader_prediction: str = "",
    reply_to_seq: Optional[int] = None,
    filter: str = "",
    status_filter: str = "",
    ref_filter: str = "",
    only_open_questions: bool = False,
    include_scope_history: bool = True,
    include_posts: bool = True,
    include_slots: bool = False,
    turn_range: Any = None,
    limit: int = 20,
    topic: str = "",
    author: str = "",
    query: str = "",
    caller: str = "",
    *,
    visibility: Optional[str] = None,
    mentions: Optional[Union[List[str], str]] = None,
    since_seq: Optional[int] = None,
    before_seq: Optional[int] = None,
    wait_seconds: float = 0.0,
    activity: Optional[str] = None,
    signoff_target: Optional[Mapping[str, Any]] = None,
    ack_challenges: Optional[Sequence[Any]] = None,
    state_root: Optional[Union[Path, str]] = None,
    workspace_root: Optional[Union[Path, str]] = None,
    guard: Optional[WorkspaceGuard] = None,
    db_path: Optional[Union[Path, str]] = None,
    db_path_override: Optional[Union[Path, str]] = None,
    views_dir_override: Optional[Union[Path, str]] = None,
    isolation: str = "per_workspace",
    readonly_only: bool = False,
    readonly_allow_post: bool = True,
    tier: str = "L3",
    allow_write: Optional[bool] = None,
    turn_reader: Optional[Callable[..., Any]] = None,
    max_piggyback_chars: int = DEFAULT_PIGGYBACK_MAX_CHARS,
    flush_views: bool = False,
) -> Dict[str, Any]:
    """
    Execute orthogonal multi-agent `blackboard` (`inspect_board | inspect_session | post_board`)
    with `seq ASC` causal ordering, `since_seq`/`before_seq` pagination, bidirectional `direct_messages`,
    `concurrent_messages` write-delta, strict caller ACL, and `(session_id, pad, rev)` CAS `signoff`,
    plus seamless legacy `workspace_memory` (`read | post | search`) compatibility.
    """
    _ = (wait_seconds, max_piggyback_chars)
    act = (action or "inspect_board").strip().lower()
    if act in ("read", "post", "write", "search"):
        eff_leg_db = db_path_override if db_path_override is not None else db_path
        leg_db = (
            eff_leg_db
            if (eff_leg_db is not None and str(eff_leg_db).strip())
            else (
                _legacy_wm.resolve_memory_db_path(workspace_root, guard=guard, state_root=state_root)
                if (state_root is not None and str(state_root).strip())
                else None
            )
        )
        return _legacy_wm.run_workspace_memory(
            action=act,
            topic=topic,
            content=content,
            author=author or session_id or caller,
            limit=limit,
            query=query,
            workspace_root=workspace_root,
            allow_write=allow_write,
            tier=tier,
            kind=kind if kind != "note" else "",
            guard=guard,
            db_path=leg_db,
        )

    if act not in ("inspect_board", "inspect_session", "post_board"):
        return {
            "ok": False,
            "error_code": "INVALID_PARAMETER",
            "action": action,
            "allowed_actions": ["inspect_board", "inspect_session", "post_board"],
            "error": f"Unknown blackboard action `{action}`; expected 'inspect_board', 'inspect_session', or 'post_board'.",
        }

    eff_since_seq: Optional[int] = None
    if since_seq is not None:
        if isinstance(since_seq, bool):
            return {"ok": False, "error_code": "INVALID_PARAMETER", "error": "`since_seq` must be an integer."}
        try:
            eff_since_seq = max(0, int(since_seq))
        except (TypeError, ValueError):
            return {"ok": False, "error_code": "INVALID_PARAMETER", "error": f"Invalid `since_seq`: {since_seq!r}."}

    eff_before_seq: Optional[int] = None
    if before_seq is not None:
        if isinstance(before_seq, bool):
            return {"ok": False, "error_code": "INVALID_PARAMETER", "error": "`before_seq` must be an integer."}
        try:
            eff_before_seq = max(0, int(before_seq))
        except (TypeError, ValueError):
            return {"ok": False, "error_code": "INVALID_PARAMETER", "error": f"Invalid `before_seq`: {before_seq!r}."}

    eff_db = resolve_mindboard_db_path(
        state_root=state_root,
        workspace_root=workspace_root,
        guard=guard,
        isolation=isolation,
        db_path=db_path_override if db_path_override is not None else db_path,
    )
    ingest_human_outbox(eff_db)
    raw_sid_str = str(session_id or "").strip()
    eff_sid = "human" if raw_sid_str.lower() == "human" else extract_usable_caller_id(session_id, caller or author)
    eff_limit = max(1, min(100, int(limit or 20)))

    if act == "inspect_board":
        now = time.time()
        flt_raw = str(filter or "").strip()
        flt_low = flt_raw.lower()
        eff_only_oq = bool(only_open_questions) or (flt_low in ("open_questions", "open_question"))
        substr_flt = "" if flt_low in ("", "open_questions", "open_question") else flt_low
        woke_activity = False

        with _mindboard_tx(eff_db) as conn:
            if activity is not None and eff_sid and eff_sid != "human":
                _update_session_activity_in_tx(conn, eff_sid, activity, now, guard=guard)
                woke_activity = True

            st_f = str(status_filter or "").strip().lower()
            rf_f = str(ref_filter or "").strip().lower()

            s_rows = conn.execute("SELECT * FROM sessions ORDER BY updated_at DESC LIMIT 200;").fetchall()
            dc_rows = conn.execute("SELECT session_id, last_board_seq, activity_json FROM delivery_cursors;").fetchall()

            act_raw_by_sid = {str(r["session_id"]): _row_val(r, "activity_json", "{}") for r in dc_rows}
            board_cur_by_sid = {str(r["session_id"]): int(_row_val(r, "last_board_seq", 0) or 0) for r in dc_rows}

            done_or_archived_sids = {
                str(sr["session_id"])
                for sr in s_rows
                if str(_row_val(sr, "status", "") or "").strip().lower() in ("done", "archived")
            }

            unresolved_oq_posts: List[Dict[str, Any]] = []
            unresolved_authors: Set[str] = set()
            if eff_only_oq:
                replied_seqs = {
                    int(rr[0])
                    for rr in conn.execute("SELECT DISTINCT reply_to_seq FROM board_messages WHERE reply_to_seq IS NOT NULL;").fetchall()
                    if rr[0] is not None
                }
                cand_q_rows = conn.execute(
                    "SELECT * FROM board_messages WHERE LOWER(kind) IN ('question', 'challenge') ORDER BY seq ASC;"
                ).fetchall()
                for qr in cand_q_rows:
                    if not _can_caller_view_msg(qr, eff_sid):
                        continue
                    q_seq = int(qr["seq"])
                    q_author = str(_row_val(qr, "from_id", "") or "")
                    if q_seq in replied_seqs or q_author in done_or_archived_sids:
                        continue
                    qd = _msg_row_to_dict(qr, wrap_untrusted=True)
                    unresolved_oq_posts.append(qd)
                    if q_author:
                        unresolved_authors.add(q_author)
                if unresolved_oq_posts:
                    _enrich_reply_context_in_tx(conn, unresolved_oq_posts, eff_sid)

            sessions_matched: List[Dict[str, Any]] = []
            oq_by_sid: Dict[str, List[str]] = {}
            title_by_sid: Dict[str, str] = {}
            for r in s_rows:
                sid_r = str(_row_val(r, "session_id", "") or "")
                rev_r = int(_row_val(r, "rev", 0) or 0)
                init_sc_r = str(_row_val(r, "initial_scope", "") or "")
                cur_sc_r = str(_row_val(r, "current_scope", "") or "")
                title_r = str(_row_val(r, "title", "") or "")
                role_r = str(_row_val(r, "role_tag", "") or "")
                alias_r = str(_row_val(r, "display_alias", "") or "")
                st_r = str(_row_val(r, "status", "exploring") or "exploring")
                refs_r = _resolve_visible_session_refs(r, viewer_sid=eff_sid)
                oq_r = [str(x) for x in _loads_list(_row_val(r, "open_questions_json", "[]")) if str(x).strip()]
                oq_by_sid[sid_r] = oq_r
                title_by_sid[sid_r] = title_r

                card_d = _session_row_to_agent_card_dict(
                    r,
                    viewer_sid=eff_sid,
                    activity_raw=act_raw_by_sid.get(sid_r),
                    now_ts=now,
                )
                if (
                    rev_r == 0
                    and not card_d["card"].strip()
                    and not role_r.strip()
                    and not alias_r.strip()
                    and not card_d["pads_index"]
                    and not oq_r
                ):
                    continue
                if st_f and st_r.lower() != st_f:
                    continue
                if eff_only_oq:
                    if st_r.lower() in ("done", "archived"):
                        continue
                    if not (oq_r or sid_r in unresolved_authors):
                        continue
                if rf_f and not any(rf_f in str(x).lower() for x in refs_r):
                    continue
                if substr_flt:
                    hay_parts = [
                        sid_r,
                        title_r,
                        cur_sc_r or init_sc_r,
                        role_r,
                        alias_r,
                        st_r,
                        *(str(x) for x in refs_r),
                        *card_d["pads_index"].keys(),
                    ]
                    if not any(substr_flt in str(hp).lower() for hp in hay_parts if hp):
                        continue
                sessions_matched.append(card_d)
                if len(sessions_matched) >= eff_limit:
                    break

            if eff_only_oq and unresolved_oq_posts and st_f not in ("done", "archived"):
                seen_matched_sids = {s["session_id"] for s in sessions_matched}
                for up in unresolved_oq_posts:
                    u_auth = str(up.get("from_id") or "").strip()
                    if (
                        u_auth
                        and u_auth != "human"
                        and u_auth not in seen_matched_sids
                        and u_auth not in done_or_archived_sids
                        and len(sessions_matched) < eff_limit
                    ):
                        seen_matched_sids.add(u_auth)
                        sessions_matched.append(
                            {
                                "session_id": u_auth,
                                "card": "",
                                "pads_index": {},
                                "pad_revs": {},
                                "status": "active",
                                "activity": _resolve_active_activity_text(act_raw_by_sid.get(u_auth), now),
                                "updated_iso": str(up.get("created_iso") or _utc_iso(now)),
                            }
                        )

            active_sessions = [s for s in sessions_matched if str(s.get("status") or "").lower() not in ("done", "archived")]
            sessions_out = sessions_matched if st_f in ("done", "archived") else list(active_sessions)

            valid_pub_rows = conn.execute(
                "SELECT * FROM board_messages WHERE visibility = 'public' ORDER BY seq ASC;"
            ).fetchall()
            total_public_count = len(valid_pub_rows)

            filtered_pub_rows: List[sqlite3.Row] = []
            for pr in valid_pub_rows:
                sq = int(pr["seq"])
                if eff_since_seq is not None and sq <= eff_since_seq:
                    continue
                if eff_before_seq is not None and sq >= eff_before_seq:
                    continue
                if rf_f:
                    c_low = str(_row_val(pr, "content", "") or "").lower()
                    r_list = _loads_list(_row_val(pr, "refs_json", "[]"))
                    if rf_f not in c_low and not any(rf_f in str(x).lower() for x in r_list):
                        continue
                if substr_flt:
                    c_low = str(_row_val(pr, "content", "") or "").lower()
                    f_low = str(_row_val(pr, "from_id", "") or "").lower()
                    k_low = str(_row_val(pr, "kind", "") or "").lower()
                    r_list = _loads_list(_row_val(pr, "refs_json", "[]"))
                    if not (
                        substr_flt in c_low
                        or substr_flt in f_low
                        or substr_flt in k_low
                        or any(substr_flt in str(x).lower() for x in r_list)
                    ):
                        continue
                if eff_only_oq and flt_low in ("open_questions", "open_question") and not only_open_questions:
                    unresolved_seq_set = {int(up["seq"]) for up in unresolved_oq_posts}
                    if sq not in unresolved_seq_set:
                        continue
                filtered_pub_rows.append(pr)

            win_pub_rows = filtered_pub_rows[:eff_limit] if eff_since_seq is not None else filtered_pub_rows[-eff_limit:]
            public_posts: List[Dict[str, Any]] = [_msg_row_to_dict(pr, wrap_untrusted=True) for pr in win_pub_rows]

            direct_messages: List[Dict[str, Any]] = []
            all_visible_dm_seqs: List[int] = []
            if eff_sid:
                if eff_sid == "human":
                    dm_cand_rows = conn.execute(
                        "SELECT * FROM board_messages WHERE visibility = 'direct' ORDER BY seq ASC;"
                    ).fetchall()
                else:
                    dm_cand_rows = conn.execute(
                        "SELECT * FROM board_messages WHERE visibility = 'direct' AND (from_id = ? OR to_ids_json LIKE ?) ORDER BY seq ASC;",
                        (eff_sid, f'%"{eff_sid}"%'),
                    ).fetchall()
                win_dm_cands: List[sqlite3.Row] = []
                for dr in dm_cand_rows:
                    if not _can_caller_view_msg(dr, eff_sid):
                        continue
                    dsq = int(dr["seq"])
                    all_visible_dm_seqs.append(dsq)
                    if eff_since_seq is not None and dsq <= eff_since_seq:
                        continue
                    if eff_before_seq is not None and dsq >= eff_before_seq:
                        continue
                    win_dm_cands.append(dr)
                sel_dm_rows = win_dm_cands[:eff_limit] if eff_since_seq is not None else win_dm_cands[-eff_limit:]
                direct_messages = [_msg_row_to_dict(dr, wrap_untrusted=True) for dr in sel_dm_rows]

            unread: List[Dict[str, Any]] = []
            unread_full_for_enrich: List[Dict[str, Any]] = []
            returned_dm_seqs = {int(m["seq"]) for m in direct_messages}
            returned_pub_seqs = {int(m["seq"]) for m in public_posts}
            prev_board_seq = board_cur_by_sid.get(eff_sid, 0) if (eff_sid and eff_sid != "human") else 0
            if eff_sid and eff_sid != "human":
                unread_cands = conn.execute(
                    "SELECT * FROM board_messages WHERE seq > ? AND (to_ids_json != '[]' OR mentions_json != '[]') ORDER BY seq ASC;",
                    (prev_board_seq,),
                ).fetchall()
                for ur in unread_cands:
                    u_from = str(_row_val(ur, "from_id", "") or "")
                    if u_from == eff_sid:
                        continue
                    u_vis = _effective_msg_visibility(ur)
                    u_to = [str(x) for x in _loads_list(ur["to_ids_json"]) if str(x)]
                    u_ment = [str(x) for x in _loads_list(_row_val(ur, "mentions_json", "[]")) if str(x)]
                    if (u_vis == "direct" and eff_sid in u_to) or (
                        u_vis == "public" and (eff_sid in u_ment or eff_sid in u_to)
                    ):
                        u_seq = int(ur["seq"])
                        already_in_stream = (
                            "direct_messages"
                            if u_seq in returned_dm_seqs
                            else ("public_posts" if u_seq in returned_pub_seqs else "")
                        )
                        new_deliv_u: Optional[Dict[str, float]] = None
                        if _is_human_message_row(ur) and not already_in_stream:
                            new_deliv_u = _mark_human_msg_delivered_in_tx(conn, ur, eff_sid, now)
                        if already_in_stream:
                            u_ts = float(_row_val(ur, "created_at", 0.0) or 0.0)
                            ud_ref: Dict[str, Any] = {
                                "seq": u_seq,
                                "channel_seq": int(_row_val(ur, "channel_seq", 0) or 0),
                                "from_id": u_from,
                                "to_ids": u_to,
                                "mentions": u_ment,
                                "kind": str(_row_val(ur, "kind", "note") or "note"),
                                "visibility": u_vis,
                                "created_at": round(u_ts, 3),
                                "created_iso": _utc_iso(u_ts),
                                "dedup_in": already_in_stream,
                            }
                            unread.append(ud_ref)
                        else:
                            ud = _msg_row_to_dict(ur, wrap_untrusted=True)
                            if new_deliv_u is not None:
                                ud["delivered_by"] = new_deliv_u
                            unread.append(ud)
                            unread_full_for_enrich.append(ud)

            all_to_enrich = [*public_posts, *direct_messages, *unread_full_for_enrich]
            if all_to_enrich:
                _enrich_reply_context_in_tx(conn, all_to_enrich, eff_sid)

            all_visible_seqs = sorted({int(pr["seq"]) for pr in valid_pub_rows} | set(all_visible_dm_seqs))
            view_seqs = sorted({int(m["seq"]) for m in [*public_posts, *direct_messages]})
            min_pub_all = int(valid_pub_rows[0]["seq"]) if valid_pub_rows else 0
            max_pub_all = int(valid_pub_rows[-1]["seq"]) if valid_pub_rows else 0
            if public_posts:
                min_pub_view = int(public_posts[0]["seq"])
                max_pub_view = int(public_posts[-1]["seq"])
                has_more_older = bool(min_pub_all > 0 and min_pub_all < min_pub_view)
                has_more_newer = bool(max_pub_all > max_pub_view)
            else:
                min_pub_view = 0
                max_pub_view = 0
                has_more_older = bool(
                    total_public_count > 0
                    and (
                        (eff_before_seq is not None and min_pub_all < eff_before_seq)
                        or (eff_since_seq is not None and min_pub_all <= eff_since_seq)
                    )
                )
                has_more_newer = bool(
                    total_public_count > 0
                    and eff_before_seq is not None
                    and max_pub_all >= eff_before_seq
                )

            latest_visible_seq = all_visible_seqs[-1] if all_visible_seqs else 0
            earliest_seq_meta = view_seqs[0] if view_seqs else (all_visible_seqs[0] if all_visible_seqs else 0)
            latest_seq_meta = view_seqs[-1] if (view_seqs and has_more_newer) else latest_visible_seq
            board_meta: Dict[str, Any] = {
                "earliest_seq": earliest_seq_meta,
                "latest_seq": latest_seq_meta,
                "total_public_count": total_public_count,
                "has_more_older": has_more_older,
                "has_more_newer": has_more_newer,
                "next_before_seq": min_pub_view if (has_more_older and min_pub_view > 0) else None,
                "next_since_seq": latest_seq_meta,
            }

            if eff_sid and eff_sid != "human" and not (eff_before_seq is not None and eff_since_seq is None):
                returned_max = max([prev_board_seq, *(int(m["seq"]) for m in all_to_enrich)])
                target_board_seq = returned_max if has_more_newer else max(returned_max, latest_visible_seq)
                seen_inbox_seq = max(
                    [
                        0,
                        *(int(m["seq"]) for m in unread),
                        *(int(m["seq"]) for m in all_to_enrich),
                    ]
                )
                if target_board_seq > prev_board_seq or seen_inbox_seq > 0 or eff_sid not in board_cur_by_sid:
                    if eff_sid not in board_cur_by_sid:
                        conn.execute(
                            """
                            INSERT INTO delivery_cursors (
                                session_id, last_dm_seq, last_public_seq, last_board_seq, last_sideband_seq,
                                recent_tools_json, peer_snapshot_sent, activity_json, last_seen_at
                            ) VALUES (?, ?, ?, ?, ?, '[]', 0, '{}', ?);
                            """,
                            (eff_sid, seen_inbox_seq, max_pub_view or max_pub_all, target_board_seq, seen_inbox_seq, now),
                        )
                    else:
                        conn.execute(
                            """
                            UPDATE delivery_cursors
                            SET last_board_seq = MAX(last_board_seq, ?),
                                last_public_seq = MAX(last_public_seq, ?),
                                last_dm_seq = MAX(last_dm_seq, ?),
                                last_sideband_seq = MAX(last_sideband_seq, ?),
                                last_seen_at = ?
                            WHERE session_id = ?;
                            """,
                            (target_board_seq, max_pub_view or max_pub_all, seen_inbox_seq, seen_inbox_seq, now, eff_sid),
                        )

        if woke_activity:
            _notify_board_waiters(eff_db)

        out_b: Dict[str, Any] = {
            "ok": True,
            "action": "inspect_board",
            "sessions": sessions_out,
            "active_sessions": active_sessions,
            "public_posts": public_posts,
            "direct_messages": direct_messages,
            "unread_messages": unread,
            "board_meta": board_meta,
        }
        if eff_only_oq:
            summary_items: List[Dict[str, Any]] = []
            seen_oq_sids: Set[str] = set()
            for s in sessions_out:
                s_id = s["session_id"]
                seen_oq_sids.add(s_id)
                summary_items.append(
                    {
                        "session_id": s_id,
                        "title": title_by_sid.get(s_id, ""),
                        "card": s["card"],
                        "pads_index": s["pads_index"],
                        "open_questions": oq_by_sid.get(s_id, []),
                        "unresolved_posts": [up for up in unresolved_oq_posts if up["from_id"] == s_id],
                    }
                )
            for up in unresolved_oq_posts:
                u_auth = up["from_id"]
                if u_auth and u_auth not in seen_oq_sids:
                    seen_oq_sids.add(u_auth)
                    summary_items.append(
                        {
                            "session_id": u_auth,
                            "title": title_by_sid.get(u_auth, ""),
                            "card": "",
                            "pads_index": {},
                            "open_questions": [],
                            "unresolved_posts": [x for x in unresolved_oq_posts if x["from_id"] == u_auth],
                        }
                    )
            out_b["open_question_posts"] = unresolved_oq_posts
            out_b["open_questions_summary"] = summary_items
        return out_b

    if act == "inspect_session":
        tid_clean, _, tid_err = normalize_session_id(target_id or session_id, allow_new=False)
        if tid_err:
            return {"ok": False, "error_code": "ERR_INVALID_TARGET_ID", "error": tid_err}
        now = time.time()
        with _mindboard_tx(eff_db) as conn:
            if activity is not None and eff_sid and eff_sid != "human":
                _update_session_activity_in_tx(conn, eff_sid, activity, now, guard=guard)
            s_row = conn.execute("SELECT * FROM sessions WHERE session_id = ?;", (tid_clean,)).fetchone()
            cur_row = conn.execute("SELECT * FROM delivery_cursors WHERE session_id = ?;", (tid_clean,)).fetchone()
            posts_out: List[Dict[str, Any]] = []
            if include_posts:
                m_rows = conn.execute(
                    "SELECT * FROM board_messages WHERE from_id = ? OR to_ids_json LIKE ? ORDER BY seq ASC;",
                    (tid_clean, f'%"{tid_clean}"%'),
                ).fetchall()
                authorized_rows: List[sqlite3.Row] = []
                for mr in m_rows:
                    t_list = [str(x) for x in _loads_list(mr["to_ids_json"]) if str(x)]
                    if not (str(mr["from_id"]) == tid_clean or tid_clean in t_list):
                        continue
                    if not _can_caller_view_msg(mr, eff_sid):
                        continue
                    authorized_rows.append(mr)
                posts_out = [_msg_row_to_dict(mr, wrap_untrusted=True) for mr in authorized_rows[-eff_limit:]]
                if posts_out:
                    _enrich_reply_context_in_tx(conn, posts_out, eff_sid)

        turns_payload: Optional[Dict[str, Any]] = None
        if turn_range is not None and callable(turn_reader):
            try:
                if isinstance(turn_range, (list, tuple)) and len(turn_range) == 2:
                    try:
                        turns_payload = turn_reader(tid_clean, int(turn_range[0]), int(turn_range[1]))
                    except TypeError:
                        turns_payload = turn_reader(tid_clean, turn_range)
                else:
                    turns_payload = turn_reader(tid_clean, turn_range)
            except Exception as tr_exc:
                turns_payload = {"ok": False, "error": f"turn_reader_failed: {tr_exc}"}

        if s_row is None and not posts_out and turns_payload is None:
            return {
                "ok": False,
                "error_code": "ERR_SESSION_NOT_FOUND",
                "target_id": tid_clean,
                "error": f"Session `{tid_clean}` has no recorded mindboard state or posts.",
            }

        allow_priv_is = bool(eff_sid and (eff_sid == tid_clean or eff_sid == "human"))
        sess_view: Optional[Dict[str, Any]] = None
        top_card = ""
        top_pads_index: Dict[str, int] = {}
        top_pad_revs: Dict[str, int] = {}
        if s_row is not None:
            sess_view = _session_row_to_full_dict(
                s_row,
                include_scope_history=bool(include_scope_history),
                include_private=allow_priv_is,
            )
            top_card = str(sess_view.get("card") or "")
            top_pads_index = dict(sess_view.get("pads_index") or {})
            top_pad_revs = dict(sess_view.get("pad_revs") or {})
            if not include_slots and not allow_priv_is and raw_sid_str:
                sess_view.pop("thought", None)

        res_s: Dict[str, Any] = {
            "ok": True,
            "action": "inspect_session",
            "target_id": tid_clean,
            "card": top_card,
            "pads_index": top_pads_index,
            "pad_revs": top_pad_revs,
            "session": sess_view,
            "recent_tools": _loads_list(cur_row["recent_tools_json"]) if cur_row is not None else [],
        }
        if include_posts:
            res_s["posts"] = posts_out
        if turns_payload is not None:
            res_s["turn_slice"] = turns_payload
            res_s["turns_slice"] = turns_payload
        return res_s

    if readonly_only and not readonly_allow_post:
        return {
            "ok": False,
            "error_code": "ERR_READONLY_ACTION_BLOCKED",
            "blocked_by_readonly_endpoint": True,
            "action": "post_board",
            "error": "`blackboard(action='post_board')` is disabled on `/mcp/readonly` by `mindboard_policy.readonly_allow_post=false`.",
        }

    sender = eff_sid
    if not sender:
        if raw_sid_str.lower() == "human":
            sender = "human"
        else:
            return {
                "ok": False,
                "error_code": "ERR_SESSION_ID_REQUIRED",
                "suggested_session_id": mint_session_id(),
                "error": "`post_board` requires a valid sender `session_id` (call `think(session_id='new', ...)` first or pass your session ID).",
            }

    clean_body = _redact(str(content or "").strip(), guard)[:MAX_POST_CHARS]
    if not clean_body:
        return {"ok": False, "error_code": "ERR_EMPTY_CONTENT", "error": "`content` cannot be empty for `post_board`."}

    clean_targets: List[str] = []
    if to_ids:
        raw_t_list = _clean_str_list(to_ids, max_items=20, max_item_chars=80, guard=guard)
        for rt in raw_t_list:
            tsid, _, terr = normalize_session_id(rt.lstrip("@"), allow_new=False)
            if terr:
                return {"ok": False, "error_code": "ERR_INVALID_TARGET_ID", "error": f"Invalid target in `to_ids`: {terr}"}
            if tsid not in clean_targets:
                clean_targets.append(tsid)

    explicit_mentions_clean: List[str] = []
    if mentions:
        raw_m_list = _clean_str_list(mentions, max_items=20, max_item_chars=80, guard=guard)
        for rm in raw_m_list:
            msid, _, merr = normalize_session_id(rm.lstrip("@"), allow_new=False)
            if merr:
                return {"ok": False, "error_code": "ERR_INVALID_TARGET_ID", "error": f"Invalid target in `mentions`: {merr}"}
            if msid and msid != sender and msid not in explicit_mentions_clean:
                explicit_mentions_clean.append(msid)

    raw_vis_arg = str(visibility or "").strip().lower() if visibility is not None else ""
    if raw_vis_arg and raw_vis_arg not in BOARD_VISIBILITY_MODES:
        return {
            "ok": False,
            "error_code": "INVALID_PARAMETER",
            "visibility": visibility,
            "allowed_visibility": list(BOARD_VISIBILITY_MODES),
            "error": f"Invalid `visibility` `{visibility}`; expected 'public' or 'direct'.",
        }
    if raw_vis_arg == "direct":
        if not clean_targets:
            return {
                "ok": False,
                "error_code": "ERR_TARGET_REQUIRED",
                "error": "`visibility='direct'` requires at least one recipient in `to_ids`.",
            }
        eff_visibility = "direct"
    elif raw_vis_arg == "public":
        eff_visibility = "public"
    else:
        eff_visibility = "direct" if clean_targets else "public"

    eff_trust = "human" if sender == "human" else ("readonly" if readonly_only else "trusted")
    eff_kind = _redact(str(kind or "note").strip(), guard)[:40] or "note"
    if signoff_target is not None and eff_kind == "note":
        eff_kind = "signoff"
    is_signoff = eff_kind.lower() == "signoff" or signoff_target is not None

    parsed_signoff_req: Optional[Tuple[str, str, int]] = None
    ack_challenge_set: Set[int] = set()
    if is_signoff:
        if not isinstance(signoff_target, Mapping):
            return {
                "ok": False,
                "error_code": "ERR_SIGNOFF_TARGET_REQUIRED",
                "error": "`kind='signoff'` requires `signoff_target={'session_id': ..., 'pad': ..., 'rev': N}`.",
            }
        so_raw_sid = signoff_target.get("session_id") or signoff_target.get("target_id")
        so_sid, _, so_err = normalize_session_id(so_raw_sid, allow_new=False)
        if so_err or not so_sid:
            return {"ok": False, "error_code": "INVALID_PARAMETER", "error": f"Invalid `signoff_target.session_id`: {so_err}"}
        so_pad = str(signoff_target.get("pad") or signoff_target.get("pad_name") or "").strip()[:64]
        if not so_pad:
            return {"ok": False, "error_code": "INVALID_PARAMETER", "error": "`signoff_target.pad` cannot be empty."}
        so_rev_raw = signoff_target.get("rev") if signoff_target.get("rev") is not None else signoff_target.get("pad_rev")
        if so_rev_raw is None or isinstance(so_rev_raw, bool):
            return {"ok": False, "error_code": "INVALID_PARAMETER", "error": "`signoff_target.rev` must be a positive integer."}
        try:
            so_rev = int(so_rev_raw)
        except (TypeError, ValueError):
            return {"ok": False, "error_code": "INVALID_PARAMETER", "error": f"Invalid `signoff_target.rev`: {so_rev_raw!r}."}
        if so_rev < 1:
            return {"ok": False, "error_code": "INVALID_PARAMETER", "error": "`signoff_target.rev` must be >= 1."}
        parsed_signoff_req = (so_sid, so_pad, so_rev)

        if ack_challenges is not None:
            if not isinstance(ack_challenges, (list, tuple, set)):
                return {"ok": False, "error_code": "INVALID_PARAMETER", "error": "`ack_challenges` must be a list of integer seqs."}
            for ac_item in ack_challenges:
                if isinstance(ac_item, bool):
                    continue
                try:
                    ack_challenge_set.add(int(ac_item))
                except (TypeError, ValueError):
                    return {"ok": False, "error_code": "INVALID_PARAMETER", "error": f"Invalid challenge seq in `ack_challenges`: {ac_item!r}."}

    eff_refs = _clean_str_list(refs, max_items=MAX_REFS, max_item_chars=260, guard=guard)
    eff_rpred = _redact(str(reader_prediction or "").strip(), guard)[:1200]
    eff_reply: Optional[int] = None
    if reply_to_seq is not None and not isinstance(reply_to_seq, bool):
        try:
            eff_reply = int(reply_to_seq)
        except (TypeError, ValueError):
            return {"ok": False, "error_code": "ERR_INVALID_REPLY_SEQ", "error": "`reply_to_seq` must be an integer."}

    dmeta_json = json.dumps({"directive_kind": eff_kind}, ensure_ascii=False) if sender == "human" else "{}"
    prio_val = 10 if sender == "human" else 0
    now = time.time()
    signoff_meta: Dict[str, Any] = {}
    target_conf_items: List[Dict[str, Any]] = []
    target_status_items: List[Dict[str, Any]] = []
    concurrent_msgs: List[Dict[str, Any]] = []

    with _mindboard_tx(eff_db) as conn:
        if parsed_signoff_req is not None:
            so_sid, so_pad, so_rev = parsed_signoff_req
            tgt_s_row = conn.execute("SELECT * FROM sessions WHERE session_id = ?;", (so_sid,)).fetchone()
            if tgt_s_row is None:
                _safe_rollback(conn)
                return {
                    "ok": False,
                    "error_code": "ERR_SESSION_NOT_FOUND",
                    "target_id": so_sid,
                    "error": f"Signoff target session `{so_sid}` not found.",
                }
            tgt_slots = _loads_dict(_row_val(tgt_s_row, "slots_json", "{}"))
            tgt_pads_all = _extract_user_pads(tgt_slots, include_private=True)
            tgt_pads_meta = _extract_pads_meta(tgt_slots)
            if so_pad not in tgt_pads_all:
                _safe_rollback(conn)
                return {
                    "ok": False,
                    "error_code": "ERR_PAD_NOT_FOUND",
                    "target_id": so_sid,
                    "pad": so_pad,
                    "error": f"Reasoning pad `{so_pad}` not found on session `{so_sid}`.",
                }
            if _get_pad_visibility(tgt_pads_meta, so_pad) == "private" and sender != so_sid and sender != "human":
                _safe_rollback(conn)
                return {
                    "ok": False,
                    "error_code": "ERR_PAD_PRIVATE",
                    "target_id": so_sid,
                    "pad": so_pad,
                    "error": f"Cannot sign off private reasoning pad `{so_pad}` owned by `{so_sid}`.",
                }
            cur_pad_rev = _get_pad_rev(tgt_pads_meta, so_pad, exists=True)
            if cur_pad_rev != so_rev:
                diff_so, _, avail_so = _compute_pad_unified_diff(tgt_slots, so_pad, so_rev)
                if diff_so is None and avail_so:
                    diff_so, _, _ = _compute_pad_unified_diff(tgt_slots, so_pad, avail_so[0])
                _safe_rollback(conn)
                return {
                    "ok": False,
                    "error_code": "ERR_SIGNOFF_REV_MISMATCH",
                    "signoff_target": {"session_id": so_sid, "pad": so_pad, "rev": so_rev},
                    "expected_pad_rev": so_rev,
                    "pad_rev": cur_pad_rev,
                    "current_pad_rev": cur_pad_rev,
                    "unified_diff": diff_so or "",
                    "error": (
                        f"Signoff CAS mismatch on `{so_sid}` reasoning pad `{so_pad}`: expected rev={so_rev}, "
                        f"current pad_rev={cur_pad_rev}. Review `unified_diff` before signing off."
                    ),
                }

            prev_rev_ts = 0.0
            p_entry = tgt_pads_meta.get(so_pad)
            if so_rev > 1 and isinstance(p_entry, Mapping) and isinstance(p_entry.get("history"), list):
                for h_it in p_entry["history"]:
                    if isinstance(h_it, Mapping) and int(h_it.get("rev") or 0) == (so_rev - 1):
                        prev_rev_ts = float(h_it.get("ts") or 0.0)
                        break

            replied_all = {
                int(rr[0])
                for rr in conn.execute("SELECT DISTINCT reply_to_seq FROM board_messages WHERE reply_to_seq IS NOT NULL;").fetchall()
                if rr[0] is not None
            }
            author_by_seq_so = {
                int(ar[0]): str(ar[1] or "")
                for ar in conn.execute("SELECT seq, from_id FROM board_messages;").fetchall()
            }
            chall_rows = conn.execute(
                "SELECT * FROM board_messages WHERE LOWER(kind) = 'challenge' AND created_at >= ? ORDER BY seq ASC;",
                (prev_rev_ts,),
            ).fetchall()
            unresolved_challs: List[Dict[str, Any]] = []
            for cr in chall_rows:
                c_seq_i = int(cr["seq"])
                if c_seq_i in replied_all or c_seq_i in ack_challenge_set:
                    continue
                if not _can_caller_view_msg(cr, sender) and not _can_caller_view_msg(cr, so_sid):
                    continue
                cr_vis = _effective_msg_visibility(cr)
                cr_to = [str(x) for x in _loads_list(cr["to_ids_json"]) if str(x)]
                cr_ment = [str(x) for x in _loads_list(_row_val(cr, "mentions_json", "[]")) if str(x)]
                cr_refs = [str(x) for x in _loads_list(_row_val(cr, "refs_json", "[]")) if str(x)]
                cr_body = str(_row_val(cr, "content", "") or "")
                cr_body_ments = _extract_body_mentions(cr_body)
                cr_rep = _row_val(cr, "reply_to_seq", None)
                rep_author = author_by_seq_so.get(int(cr_rep), "") if cr_rep is not None else ""

                targets_so = (
                    (so_sid in cr_to)
                    or (so_sid in cr_ment)
                    or (so_sid in cr_body_ments)
                    or (rep_author == so_sid)
                    or any(so_pad in rf or so_sid in rf for rf in cr_refs)
                )
                if targets_so:
                    unresolved_challs.append(_msg_row_to_dict(cr, wrap_untrusted=True))

            if unresolved_challs:
                _safe_rollback(conn)
                return {
                    "ok": False,
                    "error_code": "ERR_UNRESOLVED_CHALLENGE",
                    "signoff_target": {"session_id": so_sid, "pad": so_pad, "rev": so_rev},
                    "pad_rev": cur_pad_rev,
                    "unresolved_challenges": unresolved_challs,
                    "error": (
                        f"Cannot sign off `{so_sid}` reasoning pad `{so_pad}` (rev={so_rev}): "
                        f"{len(unresolved_challs)} unresolved `challenge` post(s) {[c['seq'] for c in unresolved_challs]}. "
                        "Reply to resolve them or pass `ack_challenges=[...]` after reviewing."
                    ),
                }
            signoff_meta = {
                "session_id": so_sid,
                "pad": so_pad,
                "rev": so_rev,
                "ack_challenges": sorted(ack_challenge_set),
            }

        eff_mentions: List[str] = []
        cand_mentions: List[str] = []
        if eff_visibility == "public":
            cand_mentions.extend(clean_targets)
        cand_mentions.extend(explicit_mentions_clean)
        cand_mentions.extend(_extract_body_mentions(clean_body, exclude_sender=sender))
        if eff_reply is not None:
            parent_r = conn.execute("SELECT from_id FROM board_messages WHERE seq = ?;", (eff_reply,)).fetchone()
            if parent_r is not None:
                p_auth = str(parent_r[0] or "").strip()
                if p_auth and p_auth != sender:
                    cand_mentions.append(p_auth)
        if signoff_meta and signoff_meta["session_id"] != sender:
            cand_mentions.append(str(signoff_meta["session_id"]))

        for m_id in cand_mentions:
            if not m_id or m_id == sender or m_id in eff_mentions:
                continue
            if eff_visibility == "direct" and m_id not in clean_targets:
                continue
            eff_mentions.append(m_id)

        cur_sender_row = (
            conn.execute("SELECT last_board_seq FROM delivery_cursors WHERE session_id = ?;", (sender,)).fetchone()
            if sender != "human"
            else None
        )
        prev_sender_board_seq = int(_row_val(cur_sender_row, "last_board_seq", 0) or 0) if cur_sender_row is not None else 0

        new_channel_seq = _next_channel_seq_in_tx(conn, eff_visibility, sender, clean_targets)
        stored_to_ids = clean_targets if (eff_visibility == "direct" or clean_targets) else []
        cur = conn.execute(
            """
            INSERT INTO board_messages (
                from_id, to_ids_json, kind, content, refs_json, reader_prediction,
                reply_to_seq, source_trust, created_at, delivered_map_json, acked_map_json,
                directive_meta_json, priority, visibility, channel_seq, mentions_json, signoff_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', '{}', ?, ?, ?, ?, ?, ?);
            """,
            (
                sender,
                json.dumps(stored_to_ids, ensure_ascii=False),
                eff_kind,
                clean_body,
                json.dumps(eff_refs, ensure_ascii=False),
                eff_rpred,
                eff_reply,
                eff_trust,
                now,
                dmeta_json,
                prio_val,
                eff_visibility,
                new_channel_seq,
                json.dumps(eff_mentions, ensure_ascii=False),
                json.dumps(signoff_meta, ensure_ascii=False),
            ),
        )
        new_seq = int(cur.lastrowid or 0)

        if sender != "human":
            conc_rows = (
                conn.execute(
                    "SELECT * FROM board_messages WHERE seq > ? AND seq < ? ORDER BY seq ASC;",
                    (prev_sender_board_seq, new_seq),
                ).fetchall()
                if prev_sender_board_seq > 0
                else []
            )
            for cr_m in conc_rows:
                c_from = str(_row_val(cr_m, "from_id", "") or "")
                if c_from == sender:
                    continue
                c_vis = _effective_msg_visibility(cr_m)
                c_to = [str(x) for x in _loads_list(cr_m["to_ids_json"]) if str(x)]
                c_ment = [str(x) for x in _loads_list(_row_val(cr_m, "mentions_json", "[]")) if str(x)]
                if c_vis == "public" or sender in c_to or sender in c_ment:
                    concurrent_msgs.append(_msg_row_to_dict(cr_m, wrap_untrusted=True))
            if concurrent_msgs:
                _enrich_reply_context_in_tx(conn, concurrent_msgs, sender)

            ack_seen_seq = max(
                [
                    0,
                    int(eff_reply or 0),
                    *(int(x) for x in ack_challenge_set),
                    *(int(m["seq"]) for m in concurrent_msgs),
                ]
            )
            if cur_sender_row is None:
                conn.execute(
                    """
                    INSERT INTO delivery_cursors (
                        session_id, last_dm_seq, last_public_seq, last_board_seq, last_sideband_seq,
                        recent_tools_json, peer_snapshot_sent, activity_json, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, '[]', 0, '{}', ?);
                    """,
                    (sender, ack_seen_seq, new_seq if eff_visibility == "public" else 0, new_seq, ack_seen_seq, now),
                )
            else:
                conn.execute(
                    """
                    UPDATE delivery_cursors
                    SET last_board_seq = MAX(last_board_seq, ?),
                        last_dm_seq = MAX(last_dm_seq, ?),
                        last_sideband_seq = MAX(last_sideband_seq, ?),
                        last_seen_at = ?
                    WHERE session_id = ?;
                    """,
                    (new_seq, ack_seen_seq, ack_seen_seq, now, sender),
                )
            if activity is not None:
                _update_session_activity_in_tx(conn, sender, activity, now, guard=guard)

        if is_signoff or eff_kind.lower() == "handoff":
            cand_conf_sids: List[str] = []
            if parsed_signoff_req is not None:
                cand_conf_sids.append(parsed_signoff_req[0])
            for c_sid in [*clean_targets, *eff_mentions]:
                if c_sid and c_sid != "human" and c_sid not in cand_conf_sids:
                    cand_conf_sids.append(c_sid)
            for c_sid in cand_conf_sids:
                if not c_sid or c_sid == "human":
                    continue
                c_row = conn.execute("SELECT * FROM sessions WHERE session_id = ?;", (c_sid,)).fetchone()
                if c_row is None:
                    continue
                c_st = str(_row_val(c_row, "status", "active") or "active").strip() or "active"
                c_scope_locked = int(_row_val(c_row, "scope_locked", 0) or 0) > 0
                if eff_kind.lower() == "handoff" and c_st.lower() in ("done", "archived"):
                    target_status_items.append(
                        {
                            "session_id": c_sid,
                            "status": c_st,
                            "note": f"Target session `{c_sid}` is marked `{c_st}` and may no longer be polling blackboard.",
                        }
                    )
                c_sec = _extract_session_security_fields(c_row)
                has_non_default_conf = (
                    c_sec["max_tier"] != "inherit"
                    or c_sec["lock_mode"] != "unlocked"
                    or bool(c_sec["locked_roots"])
                    or not c_sec["allow_native_shell"]
                    or c_scope_locked
                )
                if has_non_default_conf:
                    target_conf_items.append(
                        {
                            "session_id": c_sid,
                            "status": c_st,
                            "max_tier": c_sec["max_tier"],
                            "lock_mode": c_sec["lock_mode"],
                            "locked_roots": c_sec["locked_roots"],
                            "allow_native_shell": c_sec["allow_native_shell"],
                            "scope_locked": c_scope_locked,
                            "note": "Text handoff/signoff does not alter physical session confinement locks.",
                        }
                    )

    _notify_board_waiters(eff_db)
    refresh_mindboard_views(
        eff_db,
        session_id=None,
        force_overview=flush_views,
        views_dir_override=views_dir_override,
    )

    post_res: Dict[str, Any] = {
        "ok": True,
        "action": "post_board",
        "seq": new_seq,
        "channel_seq": new_channel_seq,
        "visibility": eff_visibility,
        "from_id": sender,
        "to_ids": clean_targets,
        "mentions": eff_mentions,
        "delivery_scope": eff_visibility,
        "kind": eff_kind,
        "source_trust": eff_trust,
        "concurrent_messages": concurrent_msgs,
    }
    if eff_visibility == "public":
        post_res["pub_seq"] = new_channel_seq
    if signoff_meta:
        post_res["signoff"] = signoff_meta
    if target_status_items:
        post_res["target_session_status"] = str(target_status_items[0]["status"])
        post_res["target_session_warning"] = str(target_status_items[0]["note"])
        if len(target_status_items) > 1:
            post_res["target_session_statuses"] = target_status_items
    if target_conf_items:
        post_res["target_confinement"] = target_conf_items[0]
        if len(target_conf_items) > 1:
            post_res["target_confinements"] = target_conf_items
    return post_res


def _probe_board_watermark_for_caller(
    db_path: Path,
    eff_sid: str,
) -> Tuple[int, int, float, int]:
    """Lightweight read-only watermark `(max_visible_msg_seq, sess_rev_sum, max_sess_updated, data_version)`."""
    if not _db_exists_or_degraded(db_path):
        return (0, 0, 0.0, 0)
    with _managed_mindboard_db(db_path).read_conn() as conn:
        dv_row = conn.execute("PRAGMA data_version;").fetchone()
        dv = int((dv_row[0] if dv_row is not None else 0) or 0)
        s_agg = conn.execute("SELECT COALESCE(SUM(rev), 0), COALESCE(MAX(updated_at), 0.0) FROM sessions;").fetchone()
        rev_sum = int((s_agg[0] if s_agg is not None else 0) or 0)
        max_upd = round(float((s_agg[1] if s_agg is not None else 0.0) or 0.0), 4)

        pub_r = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM board_messages WHERE visibility = 'public';"
        ).fetchone()
        max_vis_seq = int((pub_r[0] if pub_r is not None else 0) or 0)
        if eff_sid:
            if eff_sid == "human":
                all_r = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM board_messages;").fetchone()
                max_vis_seq = max(max_vis_seq, int((all_r[0] if all_r is not None else 0) or 0))
            else:
                dm_r = conn.execute(
                    "SELECT seq, from_id, to_ids_json FROM board_messages WHERE visibility = 'direct' AND seq > ? AND (from_id = ? OR to_ids_json LIKE ?);",
                    (max_vis_seq, eff_sid, f'%"{eff_sid}"%'),
                ).fetchall()
                for r in dm_r:
                    t_l = [str(x) for x in _loads_list(r[2]) if str(x)]
                    if str(r[1] or "") == eff_sid or eff_sid in t_l:
                        max_vis_seq = max(max_vis_seq, int(r[0] or 0))
        return (max_vis_seq, rev_sum, max_upd, dv)


async def run_blackboard_with_wait_async(**kwargs: Any) -> Dict[str, Any]:
    """
    Pure `async` zero-threadpool-blocking wrapper for `run_blackboard(..., wait_seconds=0..25)`.
    """
    raw_wait = kwargs.get("wait_seconds", 0.0)
    try:
        eff_wait = min(float(MAX_BLACKBOARD_WAIT_SEC), max(0.0, float(raw_wait or 0.0)))
    except (TypeError, ValueError):
        eff_wait = 0.0

    act = str(kwargs.get("action") or "inspect_board").strip().lower()
    if act != "inspect_board" or eff_wait <= 0.0:
        return await asyncio.to_thread(run_blackboard, **kwargs)

    eff_db = resolve_mindboard_db_path(
        state_root=kwargs.get("state_root"),
        workspace_root=kwargs.get("workspace_root"),
        guard=kwargs.get("guard"),
        isolation=str(kwargs.get("isolation") or "per_workspace"),
        db_path=kwargs.get("db_path_override") if kwargs.get("db_path_override") is not None else kwargs.get("db_path"),
    )
    raw_sid = str(kwargs.get("session_id") or "").strip()
    eff_sid = "human" if raw_sid.lower() == "human" else extract_usable_caller_id(
        kwargs.get("session_id"),
        kwargs.get("caller") or kwargs.get("author"),
    )
    baseline_wm = await asyncio.to_thread(_probe_board_watermark_for_caller, eff_db, eff_sid)

    t0 = time.monotonic()
    res = await asyncio.to_thread(run_blackboard, **kwargs)
    if not isinstance(res, dict) or not res.get("ok"):
        return res

    has_since = kwargs.get("since_seq") is not None
    has_immediate_hit = bool(res.get("unread_messages")) or (
        has_since and (bool(res.get("public_posts")) or bool(res.get("direct_messages")))
    )
    if has_immediate_hit:
        res["waited_ms"] = round((time.monotonic() - t0) * 1000.0, 1)
        res["woke_early"] = True
        return res

    poll_kwargs = dict(kwargs)
    poll_kwargs["activity"] = None
    norm_db_k = _norm_db_wait_key(eff_db)

    loop = asyncio.get_running_loop()
    wake_ev = asyncio.Event()
    reg_pair = (loop, wake_ev)
    with _BOARD_WAITERS_LOCK:
        _BOARD_WAITERS.setdefault(norm_db_k, []).append(reg_pair)

    deadline = t0 + eff_wait
    woke_early = False
    try:
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                break
            step_s = min(float(BLACKBOARD_POLL_INTERVAL_SEC), rem)
            try:
                await asyncio.wait_for(wake_ev.wait(), timeout=step_s)
            except asyncio.TimeoutError:
                pass
            wake_ev.clear()

            cur_wm = await asyncio.to_thread(_probe_board_watermark_for_caller, eff_db, eff_sid)
            msg_changed = cur_wm[0] > baseline_wm[0]
            sess_changed = (cur_wm[1] != baseline_wm[1]) or (cur_wm[2] > baseline_wm[2])
            if msg_changed or sess_changed:
                baseline_wm = cur_wm
                cand_res = await asyncio.to_thread(run_blackboard, **poll_kwargs)
                if isinstance(cand_res, dict) and cand_res.get("ok"):
                    res = cand_res
                    got_msgs = bool(res.get("unread_messages")) or (
                        has_since and (bool(res.get("public_posts")) or bool(res.get("direct_messages")))
                    )
                    if got_msgs:
                        woke_early = True
                        break
    finally:
        with _BOARD_WAITERS_LOCK:
            lst = _BOARD_WAITERS.get(norm_db_k)
            if lst and reg_pair in lst:
                lst.remove(reg_pair)
                if not lst:
                    _BOARD_WAITERS.pop(norm_db_k, None)

    res["waited_ms"] = round((time.monotonic() - t0) * 1000.0, 1)
    res["woke_early"] = woke_early
    return res


def _normalize_resume_conn_fp(raw_fp: str) -> str:
    fp = str(raw_fp or "").strip()
    if not fp or fp.lower() in _ABSENT_CONN_KEYS:
        return ""
    return fp[:120]


def _query_unresolved_challenges_for_session_in_tx(
    conn: sqlite3.Connection,
    sid: str,
    *,
    session_pads: Sequence[str] = (),
    max_items: int = 3,
) -> List[Dict[str, Any]]:
    if not sid:
        return []
    cand_rows = conn.execute(
        "SELECT seq, from_id, content, to_ids_json, mentions_json, refs_json, acked_map_json "
        "FROM board_messages WHERE LOWER(kind) = 'challenge' ORDER BY seq DESC LIMIT 60;"
    ).fetchall()
    if not cand_rows:
        return []
    replied_rows = conn.execute(
        "SELECT DISTINCT reply_to_seq FROM board_messages WHERE reply_to_seq IS NOT NULL;"
    ).fetchall()
    replied_seqs = {int(r[0]) for r in replied_rows if r[0] is not None}
    signoff_rows = conn.execute(
        "SELECT signoff_json FROM board_messages WHERE LOWER(kind) = 'signoff' AND signoff_json != '{}';"
    ).fetchall()
    for sr in signoff_rows:
        so_d = _loads_dict(_row_val(sr, "signoff_json", "{}"))
        if str(so_d.get("session_id") or "") == sid and isinstance(so_d.get("ack_challenges"), list):
            for ac_s in so_d["ack_challenges"]:
                if isinstance(ac_s, int) and not isinstance(ac_s, bool):
                    replied_seqs.add(ac_s)
    out: List[Dict[str, Any]] = []
    mention_tok = f"@{sid}"
    pad_set = [str(p) for p in session_pads if str(p)]
    for r in cand_rows:
        seq = int(r["seq"])
        from_s = str(_row_val(r, "from_id", "") or "")
        if from_s == sid or seq in replied_seqs:
            continue
        acked_map = _loads_dict(_row_val(r, "acked_map_json", "{}"))
        if sid in acked_map:
            continue
        to_ids = [str(x) for x in _loads_list(_row_val(r, "to_ids_json", "[]")) if str(x)]
        mentions = [str(x) for x in _loads_list(_row_val(r, "mentions_json", "[]")) if str(x)]
        refs_c = [str(x) for x in _loads_list(_row_val(r, "refs_json", "[]")) if str(x)]
        body_s = str(_row_val(r, "content", "") or "")
        targets_ref = any(sid in rf or any(pn in rf for pn in pad_set) for rf in refs_c)
        if sid not in to_ids and sid not in mentions and mention_tok not in body_s and not targets_ref:
            continue
        out.append(
            {
                "seq": seq,
                "from_id": from_s[:40],
                "excerpt": body_s.replace("\r", " ").replace("\n", " ").strip()[:90],
            }
        )
        if len(out) >= max(1, int(max_items)):
            break
    out.reverse()
    return out


def build_session_recovery_anchor(
    conn: sqlite3.Connection,
    session_id: str,
    *,
    reason: str = "explicit_status_recover",
    tool_prefix: str = "pc",
    guard: Optional[WorkspaceGuard] = None,
    max_chars: int = 800,
) -> Optional[Dict[str, Any]]:
    """
    Build a `<= 800`-char session recovery anchor when `session_id` has substantive
    registered Mindboard state (`rev >= 1` and non-empty `card / pads_index / open_questions / unresolved_challenges`).
    Returns `None` for unregistered or empty shell sessions.
    """
    sid = str(session_id or "").strip()
    if not sid or sid.lower() in _PLACEHOLDER_IDS or sid.startswith("s-conn-"):
        return None
    s_row = conn.execute("SELECT * FROM sessions WHERE session_id = ?;", (sid,)).fetchone()
    if s_row is None:
        return None
    rev = int(_row_val(s_row, "rev", 0) or 0)
    if rev < 1:
        return None

    slots_raw = _loads_dict(_row_val(s_row, "slots_json", "{}"))
    pads_index = _extract_pads_index(slots_raw, include_private=True)
    pad_revs = _extract_pad_revs(slots_raw, include_private=True)
    open_qs = [str(x).strip() for x in _loads_list(_row_val(s_row, "open_questions_json", "[]")) if str(x).strip()]
    refs_list = _resolve_visible_session_refs(s_row, allow_private=True)
    raw_card = str(
        _row_val(s_row, "current_scope", "")
        or _row_val(s_row, "title", "")
        or _row_val(s_row, "thought", "")
        or ""
    ).strip()
    card_clean = _redact(raw_card, guard).replace("\r", " ").replace("\n", " ").strip()
    unresolved_ch = _query_unresolved_challenges_for_session_in_tx(
        conn, sid, session_pads=list(pads_index.keys()), max_items=3
    )
    locked_roots = [str(x) for x in _loads_list(_row_val(s_row, "locked_roots_json", "[]")) if str(x)]
    lock_mode = str(_row_val(s_row, "lock_mode", "unlocked") or "unlocked")
    max_tier = str(_row_val(s_row, "max_tier", "inherit") or "inherit")

    has_substance = bool(
        card_clean
        or pads_index
        or open_qs
        or unresolved_ch
        or locked_roots
        or lock_mode != "unlocked"
        or max_tier == "readonly"
    )
    if not has_substance:
        return None

    eff_p = str(tool_prefix or "pc").strip().rstrip("_")
    hint_fn = f"{eff_p}_think" if eff_p else "think"
    first_pad = next(iter(pads_index.keys()), "")
    hint_s = (
        f"Call {hint_fn}(session_id='{sid}', action='read', pad='{first_pad[:32]}') to reload pad slices before re-deriving."
        if first_pad
        else f"Call {hint_fn}(session_id='{sid}', action='list') to inspect session state."
    )

    anchor: Dict[str, Any] = {
        "session_id": sid,
        "reason": str(reason or "explicit_status_recover")[:48],
        "rev": rev,
        "status": str(_row_val(s_row, "status", "active") or "active"),
        "card_digest": card_clean[:180],
        "pads_index": dict(list(pads_index.items())[:8]),
        "pad_revs": dict(list(pad_revs.items())[:8]),
        "refs": [r[:80] for r in refs_list[:6]],
        "open_questions": [q[:90] for q in open_qs[:4]],
        "unresolved_challenges": unresolved_ch,
    }
    if locked_roots or lock_mode != "unlocked" or max_tier == "readonly":
        anchor["confinement"] = {
            "max_tier": max_tier,
            "lock_mode": lock_mode,
            "locked_roots": [r[:80] for r in locked_roots[:3]],
        }
    anchor["hint"] = hint_s

    cap = max(320, int(max_chars or 800))
    if len(json.dumps(anchor, ensure_ascii=False)) > cap:
        anchor["card_digest"] = card_clean[:80]
        anchor["open_questions"] = [q[:52] for q in open_qs[:2]]
        anchor["refs"] = [r[:52] for r in refs_list[:3]]
        anchor["unresolved_challenges"] = [
            {**c, "excerpt": str(c.get("excerpt") or "")[:40]}
            for c in unresolved_ch[:2]
        ]
    if len(json.dumps(anchor, ensure_ascii=False)) > cap:
        anchor["pads_index"] = dict(list(pads_index.items())[:4])
        anchor["pad_revs"] = dict(list(pad_revs.items())[:4])
        anchor["card_digest"] = card_clean[:40]
        anchor["refs"] = [r[:36] for r in refs_list[:2]]
        anchor["open_questions"] = [q[:36] for q in open_qs[:2]]
        anchor["unresolved_challenges"] = [
            {**c, "excerpt": str(c.get("excerpt") or "")[:24]}
            for c in unresolved_ch[:1]
        ]
    if len(json.dumps(anchor, ensure_ascii=False)) > cap:
        anchor.pop("confinement", None)
        anchor["hint"] = f"Call {hint_fn}(session_id='{sid}', action='list')."
    return anchor


def _build_compact_peers_snapshot_in_tx(
    conn: sqlite3.Connection,
    viewer_sid: str,
    now: float,
    *,
    max_chars: int = 0,
    limit: int = 8,
) -> List[Dict[str, Any]]:
    peer_rows = conn.execute(
        """
        SELECT *
        FROM sessions
        WHERE session_id != ?
          AND status NOT IN ('done', 'archived')
          AND updated_at >= ?
          AND (TRIM(current_scope) != '' OR TRIM(title) != '' OR TRIM(role_tag) != '' OR rev >= 1)
        ORDER BY updated_at DESC LIMIT ?;
        """,
        (viewer_sid, now - PEER_SNAPSHOT_ACTIVE_WINDOW_SEC, max(1, int(limit))),
    ).fetchall()
    if not peer_rows:
        return []
    peer_act_map = {
        str(ar["session_id"]): _row_val(ar, "activity_json", "{}")
        for ar in conn.execute("SELECT session_id, activity_json FROM delivery_cursors;").fetchall()
    }
    peers_out: List[Dict[str, Any]] = []
    for pr in peer_rows:
        p_sid = str(pr["session_id"])
        card_d = _session_row_to_agent_card_dict(
            pr,
            viewer_sid=viewer_sid,
            activity_raw=peer_act_map.get(p_sid),
            now_ts=now,
        )
        if max_chars > 0:
            compact_d: Dict[str, Any] = {
                "session_id": card_d["session_id"],
                "status": card_d["status"],
                "card": str(card_d.get("card") or "")[:72],
                "pads_index": dict(list((card_d.get("pads_index") or {}).items())[:3]),
                "pad_revs": dict(list((card_d.get("pad_revs") or {}).items())[:3]),
            }
            if card_d.get("activity"):
                compact_d["activity"] = str(card_d["activity"])[:40]
            if len(json.dumps([*peers_out, compact_d], ensure_ascii=False)) > max_chars and peers_out:
                break
            peers_out.append(compact_d)
        else:
            peers_out.append(card_d)
    return peers_out


def _locate_existing_session_db(session_id: str, primary_db: Path, cands: Sequence[Path]) -> Path:
    if not session_id:
        return primary_db
    for cand_db in cands:
        if not _db_exists_or_degraded(cand_db):
            continue
        try:
            with _managed_mindboard_db(cand_db).read_conn() as conn_chk:
                found = conn_chk.execute("SELECT 1 FROM sessions WHERE session_id = ?;", (session_id,)).fetchone()
            if found is not None:
                return cand_db
        except sqlite3.Error:
            continue
    return primary_db


def recover_session_state_explicit(
    state_root: Optional[Union[Path, str]] = None,
    *,
    session_id: str = "",
    caller: str = "",
    conn_fingerprint: str = "",
    tool_prefix: str = "pc",
    workspace_root: Optional[Union[Path, str]] = None,
    guard: Optional[WorkspaceGuard] = None,
    isolation: str = "per_workspace",
    db_path: Optional[Union[Path, str]] = None,
    db_path_override: Optional[Union[Path, str]] = None,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Deterministic active recovery entry for `get_status(recover_session=True | reset_rules_cache=True)`.
    """
    eff_sid = extract_usable_caller_id(session_id, caller, allow_transport_fallback=False)
    if not eff_sid or eff_sid.startswith("s-conn-"):
        return {"session_registered": False}
    primary_db, cands = _resolve_session_db_candidates(
        state_root,
        workspace_root=workspace_root,
        guard=guard,
        isolation=isolation,
        db_path=db_path_override if db_path_override is not None else db_path,
    )
    target_db = _locate_existing_session_db(eff_sid, primary_db, cands)
    if not _db_exists_or_degraded(target_db):
        return {"session_registered": False}

    now = float(now_ts) if now_ts is not None else time.time()
    norm_fp = _normalize_resume_conn_fp(conn_fingerprint)
    eff_pref = str(tool_prefix if tool_prefix is not None else (guard.tool_prefix if guard is not None else "pc"))

    with _mindboard_tx(target_db) as conn:
        anchor = build_session_recovery_anchor(
            conn,
            eff_sid,
            reason="explicit_status_recover",
            tool_prefix=eff_pref,
            guard=guard,
            max_chars=800,
        )
        if anchor is None:
            _safe_rollback(conn)
            return {"session_registered": False}
        peers_snap = _build_compact_peers_snapshot_in_tx(conn, eff_sid, now, max_chars=600, limit=6)
        cur_row = conn.execute(
            "SELECT last_resume_conn_fp FROM delivery_cursors WHERE session_id = ?;",
            (eff_sid,),
        ).fetchone()
        eff_fp_save = norm_fp or (str(_row_val(cur_row, "last_resume_conn_fp", "") or "") if cur_row is not None else "")
        if cur_row is None:
            conn.execute(
                """
                INSERT INTO delivery_cursors (
                    session_id, last_dm_seq, last_public_seq, last_board_seq, last_sideband_seq,
                    recent_tools_json, peer_snapshot_sent, activity_json, last_seen_at,
                    last_resume_at, last_resume_conn_fp
                ) VALUES (?, 0, 0, 0, 0, '[]', 1, '{}', ?, ?, ?);
                """,
                (eff_sid, now, now, eff_fp_save),
            )
        else:
            conn.execute(
                """
                UPDATE delivery_cursors
                SET peer_snapshot_sent = 1, last_seen_at = ?, last_resume_at = ?, last_resume_conn_fp = ?
                WHERE session_id = ?;
                """,
                (now, now, eff_fp_save, eff_sid),
            )

    out: Dict[str, Any] = {
        "session_registered": True,
        "_session_recovery_anchor": anchor,
    }
    if peers_snap:
        out["_active_peers_snapshot"] = peers_snap
    return out


def _is_self_board_read_call(
    eff_tool: str,
    full_tool: str,
    *,
    tool_action: str,
    tool_target_id: str,
    caller_sid: str,
) -> bool:
    if not caller_sid:
        return False
    act = str(tool_action or "").strip().lower()
    tgt = str(tool_target_id or "").strip()
    if eff_tool == "think" or full_tool.endswith("_think"):
        if act in ("read", "list") and (not tgt or tgt == caller_sid):
            return True
        return False
    if eff_tool == "blackboard" or full_tool.endswith("_blackboard"):
        if act in ("", "inspect_board"):
            return True
        if act == "inspect_session" and (not tgt or tgt == caller_sid):
            return True
    return False


def collect_sideband_piggyback(
    *,
    db_path: Optional[Union[Path, str]] = None,
    db_path_override: Optional[Union[Path, str]] = None,
    state_root: Optional[Union[Path, str]] = None,
    workspace_root: Optional[Union[Path, str]] = None,
    guard: Optional[WorkspaceGuard] = None,
    isolation: str = "per_workspace",
    mode: str = "collab",
    session_id: Optional[str] = "",
    explicit_session_id: Optional[str] = "",
    caller: str = "",
    mcp_session_header: str = "",
    transport_hint: str = "http",
    conn_fingerprint: str = "",
    tool_name: str = "",
    tool_base_name: str = "",
    tool_action: str = "",
    tool_target_id: str = "",
    target_summary: str = "",
    session_id_policy: str = "auto",
    piggyback_mode: str = "all_tools",
    max_piggyback_chars: int = DEFAULT_PIGGYBACK_MAX_CHARS,
    is_mutating_or_exec: bool = False,
    suppress_recovery_anchor: bool = False,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Record recent tool footprint and atomically collect unread `_incoming_messages` via `last_sideband_seq`
    (independent of `last_board_seq`!), top-placed `_session_recovery_anchor` / `_peer_inbox_alert`,
    compact `_active_peers_snapshot`, or desensitized single-chime `_blackboard_bell`.
    Returns a small dict of extra `_`-prefixed sideband keys (empty `{}` when silent!).
    """
    if str(mode or "collab").strip().lower() == "off":
        return {}
    eff_pb_mode = str(piggyback_mode or "all_tools").strip().lower()
    full_tool = str(tool_name or tool_base_name or "").strip()
    eff_tool = str(tool_base_name or _strip_tool_device_prefix(full_tool)).strip()
    is_think_tool = eff_tool == "think" or full_tool.endswith("_think")
    is_mb_tool = eff_tool in ("think", "blackboard", "workspace_memory") or full_tool.endswith(
        ("_think", "_blackboard", "_workspace_memory")
    )
    if eff_pb_mode == "off":
        return {}
    if eff_pb_mode == "mindboard_only" and not is_mb_tool:
        return {}

    sid_pol_low = str(session_id_policy or "auto").strip().lower()
    allow_auto = sid_pol_low == "auto"
    strict_explicit_sid = extract_usable_caller_id(
        explicit_session_id or session_id,
        caller,
        allow_transport_fallback=False,
    )
    if strict_explicit_sid and strict_explicit_sid.startswith("s-conn-"):
        strict_explicit_sid = ""
    eff_sid = strict_explicit_sid or extract_usable_caller_id(
        explicit_session_id or session_id,
        caller,
        mcp_session_header,
        allow_transport_fallback=allow_auto,
    )

    primary_db, db_cands = _resolve_session_db_candidates(
        state_root,
        workspace_root=workspace_root,
        guard=guard,
        isolation=isolation,
        db_path=db_path_override if db_path_override is not None else db_path,
    )
    eff_db = _locate_existing_session_db(strict_explicit_sid or eff_sid, primary_db, db_cands) if (strict_explicit_sid or eff_sid) else primary_db
    ingest_human_outbox(eff_db)

    eff_conn_hint = (conn_fingerprint or transport_hint or "http").strip() or "http"
    conn_key = f"{os.path.normcase(str(eff_db))}:{eff_conn_hint}"
    bell_bucket_key = (conn_key, eff_sid or "__anon__")
    extra: Dict[str, Any] = {}
    is_nudge = sid_pol_low == "nudge"

    def _get_or_mint_conn_suggested_sid() -> str:
        sug_existing = _SUGGESTED_SID_BY_CONN.get(conn_key)
        if not sug_existing:
            sug_existing = mint_session_id("s")
            _SUGGESTED_SID_BY_CONN[conn_key] = sug_existing
        return sug_existing

    if not eff_sid and is_nudge and is_mutating_or_exec:
        with _BELL_SEEN_LOCK:
            if conn_key not in _NUDGE_SEEN_CONNS:
                _NUDGE_SEEN_CONNS.add(conn_key)
                sug = _get_or_mint_conn_suggested_sid()
                extra["_session_id_hint"] = (
                    f"Pass `session_id='{sug}'` (or `caller='{sug}'`) on tool calls to isolate scope "
                    f"and receive peer notes; suggested new ID: `{sug}`."
                )
                extra["suggested_session_id"] = sug

    if not _db_exists_or_degraded(eff_db) and not eff_sid:
        return extra

    now = float(now_ts) if now_ts is not None else time.time()
    norm_resume_fp = _normalize_resume_conn_fp(conn_fingerprint)
    eff_pref_hint = str(guard.tool_prefix if (guard is not None and guard.tool_prefix is not None) else "pc")
    is_self_board_read = _is_self_board_read_call(
        eff_tool,
        full_tool,
        tool_action=tool_action,
        tool_target_id=tool_target_id,
        caller_sid=strict_explicit_sid,
    )

    with _mindboard_tx(eff_db) as conn:
        if eff_sid:
            cur_row = conn.execute(
                "SELECT last_dm_seq, recent_tools_json, peer_snapshot_sent, last_seen_at, last_resume_at, last_resume_conn_fp "
                "FROM delivery_cursors WHERE session_id = ?;",
                (eff_sid,),
            ).fetchone()
            recent_tools = _loads_list(cur_row["recent_tools_json"]) if cur_row is not None else []
            if eff_tool and not is_mb_tool:
                recent_tools.append(
                    {
                        "ts": round(now, 3),
                        "iso": _utc_iso(now),
                        "tool": str(eff_tool)[:64],
                        "target": _redact(str(target_summary or "").strip(), guard)[:160],
                    }
                )
                recent_tools = recent_tools[-MAX_RECENT_TOOLS:]

            prev_seen_at = float(_row_val(cur_row, "last_seen_at", 0.0) or 0.0) if cur_row is not None else 0.0
            prev_resume_at = float(_row_val(cur_row, "last_resume_at", 0.0) or 0.0) if cur_row is not None else 0.0
            prev_resume_fp = str(_row_val(cur_row, "last_resume_conn_fp", "") or "") if cur_row is not None else ""
            next_resume_at = prev_resume_at
            next_resume_fp = prev_resume_fp

            snap_sent = int(cur_row["peer_snapshot_sent"]) if cur_row is not None else 0
            peers_snap: List[Dict[str, Any]] = []
            recovery_anchor: Optional[Dict[str, Any]] = None

            if strict_explicit_sid and not suppress_recovery_anchor:
                cand_anchor_probe = build_session_recovery_anchor(
                    conn,
                    strict_explicit_sid,
                    reason="probe",
                    tool_prefix=eff_pref_hint,
                    guard=guard,
                    max_chars=800,
                )
                if cand_anchor_probe is not None:
                    if is_self_board_read:
                        next_resume_at = now
                        if norm_resume_fp:
                            next_resume_fp = norm_resume_fp
                    else:
                        idle_gap_s = (now - prev_seen_at) if prev_seen_at > 0.0 else 0.0
                        is_idle_gap = prev_seen_at > 0.0 and idle_gap_s >= float(RESUME_IDLE_GAP_SEC)
                        is_conn_switch = bool(
                            norm_resume_fp
                            and prev_resume_fp
                            and norm_resume_fp != prev_resume_fp
                        )
                        cooldown_ready = (prev_resume_at <= 0.0) or ((now - prev_resume_at) >= float(RESUME_COOLDOWN_SEC))
                        if is_idle_gap:
                            cand_anchor_probe["reason"] = f"idle_gap_{int(round(idle_gap_s))}s"
                            recovery_anchor = cand_anchor_probe
                            next_resume_at = now
                            if norm_resume_fp:
                                next_resume_fp = norm_resume_fp
                            if str(mode or "collab").strip().lower() == "collab":
                                peers_snap = _build_compact_peers_snapshot_in_tx(
                                    conn, strict_explicit_sid, now, max_chars=600, limit=6
                                )
                                snap_sent = 1
                        elif is_conn_switch:
                            if cooldown_ready:
                                cand_anchor_probe["reason"] = "conn_rebound"
                                recovery_anchor = cand_anchor_probe
                                next_resume_at = now
                                next_resume_fp = norm_resume_fp
                        else:
                            if norm_resume_fp and not prev_resume_fp:
                                next_resume_fp = norm_resume_fp
                                if next_resume_at <= 0.0:
                                    next_resume_at = now
                            elif is_think_tool and next_resume_at <= 0.0:
                                next_resume_at = now
                else:
                    if norm_resume_fp and not prev_resume_fp:
                        next_resume_fp = norm_resume_fp

            if snap_sent == 0 and not suppress_recovery_anchor and not is_self_board_read:
                peers_snap = _build_compact_peers_snapshot_in_tx(conn, eff_sid, now, max_chars=0, limit=8)
                snap_sent = 1

            if not suppress_recovery_anchor or cur_row is not None:
                if cur_row is None:
                    conn.execute(
                        """
                        INSERT INTO delivery_cursors (
                            session_id, last_dm_seq, last_public_seq, last_board_seq, last_sideband_seq,
                            recent_tools_json, peer_snapshot_sent, activity_json, last_seen_at,
                            last_resume_at, last_resume_conn_fp
                        ) VALUES (?, 0, 0, 0, 0, ?, ?, '{}', ?, ?, ?);
                        """,
                        (eff_sid, json.dumps(recent_tools, ensure_ascii=False), snap_sent, now, next_resume_at, next_resume_fp),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE delivery_cursors
                        SET recent_tools_json = ?, peer_snapshot_sent = ?, last_seen_at = ?,
                            last_resume_at = ?, last_resume_conn_fp = ?
                        WHERE session_id = ?;
                        """,
                        (json.dumps(recent_tools, ensure_ascii=False), snap_sent, now, next_resume_at, next_resume_fp, eff_sid),
                    )

            if recovery_anchor is not None:
                extra["_session_recovery_anchor"] = recovery_anchor

            if not is_mb_tool:
                unread = _consume_unread_in_tx(
                    conn,
                    eff_sid,
                    max_chars=max_piggyback_chars,
                    wrap_untrusted=True,
                )
                if unread:
                    peer_unread = [m for m in unread if not _is_human_message_row(m)]
                    if peer_unread:
                        senders_s = ", ".join(dict.fromkeys(str(m.get("from_id") or "") for m in peer_unread[:3]))
                        seqs_s = ", ".join(f"#{m.get('seq')}" for m in peer_unread[:4])
                        extra["_peer_inbox_alert"] = (
                            f"[黑板收件提醒] 收到 {len(peer_unread)} 条来自 {senders_s} 的同伴消息 ({seqs_s})，"
                            "详见顶部 `_incoming_messages` 或调用 `blackboard(action='inspect_board')` 查收。"
                        )
                    extra["_incoming_messages"] = unread
            if peers_snap:
                extra["_active_peers_snapshot"] = peers_snap
        else:
            recent_targeted = conn.execute(
                "SELECT * FROM board_messages WHERE (to_ids_json != '[]' OR mentions_json != '[]') AND created_at >= ? ORDER BY seq DESC LIMIT 30;",
                (now - BELL_ACTIVE_WINDOW_SEC,),
            ).fetchall()
            max_unclaimed_seq = 0
            if recent_targeted:
                cursors_map = {
                    str(cr["session_id"]): max(
                        int(_row_val(cr, "last_dm_seq", 0) or 0),
                        int(_row_val(cr, "last_sideband_seq", 0) or 0),
                        int(_row_val(cr, "last_board_seq", 0) or 0),
                    )
                    for cr in conn.execute(
                        "SELECT session_id, last_dm_seq, last_sideband_seq, last_board_seq FROM delivery_cursors;"
                    ).fetchall()
                }
                for dr in recent_targeted:
                    seq = int(dr["seq"])
                    cand_tids = [
                        *(str(t) for t in _loads_list(dr["to_ids_json"]) if str(t)),
                        *(str(m) for m in _loads_list(_row_val(dr, "mentions_json", "[]")) if str(m)),
                    ]
                    for ts in cand_tids:
                        if ts == "human":
                            continue
                        if seq > cursors_map.get(ts, 0):
                            max_unclaimed_seq = max(max_unclaimed_seq, seq)
            if max_unclaimed_seq > 0:
                with _BELL_SEEN_LOCK:
                    prev_bell_seq = _BELL_SEEN_SEQ_BY_CONN.get(bell_bucket_key, 0)
                    if max_unclaimed_seq > prev_bell_seq:
                        _BELL_SEEN_SEQ_BY_CONN[bell_bucket_key] = max_unclaimed_seq
                        extra["_blackboard_bell"] = (
                            "当前黑板存在待认领的未读协作消息，请传入你本席固定的 `session_id`/`caller` 或调用 `blackboard` 查收。"
                        )
                        if is_nudge and conn_key not in _NUDGE_SEEN_CONNS and "_session_id_hint" not in extra:
                            _NUDGE_SEEN_CONNS.add(conn_key)
                            sug_b = _get_or_mint_conn_suggested_sid()
                            extra["_session_id_hint"] = (
                                f"Pass `session_id='{sug_b}'` (or `caller='{sug_b}'`) on tool calls to isolate scope "
                                f"and receive peer notes; suggested new ID: `{sug_b}`."
                            )
                            extra["suggested_session_id"] = sug_b

    return extra


_PRIORITY_SIDEBAND_LEAD_KEYS: Tuple[str, ...] = (
    "_session_recovery_anchor",
    "_peer_inbox_alert",
    "_incoming_messages",
    "_blackboard_bell",
    "_session_id_hint",
    "suggested_session_id",
)


def _merge_sideband_top_first(base_dict: Mapping[str, Any], sideband_fields: Mapping[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for pk in _PRIORITY_SIDEBAND_LEAD_KEYS:
        if pk in base_dict:
            out[pk] = base_dict[pk]
        elif pk in sideband_fields:
            out[pk] = sideband_fields[pk]
    for bk, bv in base_dict.items():
        if bk not in out:
            out[bk] = bv
    for sk, sv in sideband_fields.items():
        if sk not in out:
            out[sk] = sv
    return out


def attach_sideband_fields_to_result(result: Any, sideband_fields: Dict[str, Any]) -> Any:
    """
    Safely merge `sideband_fields` into either a `dict` payload or the leading JSON `text`
    block of a multimodal block list (`ImageContent` / `EmbeddedResource` safe!), placing
    `_peer_inbox_alert` & `_incoming_messages` at the top so large payloads never bury alerts.
    """
    if not sideband_fields:
        return result
    if isinstance(result, dict):
        return _merge_sideband_top_first(result, sideband_fields)
    if isinstance(result, list) and result:
        for idx, blk in enumerate(result):
            if isinstance(blk, dict) and blk.get("type") == "text" and isinstance(blk.get("text"), str):
                try:
                    parsed = json.loads(blk["text"])
                    if isinstance(parsed, dict):
                        if all(k in parsed for k in sideband_fields):
                            return result
                        reordered = _merge_sideband_top_first(parsed, sideband_fields)
                        new_list = list(result)
                        new_list[idx] = {**blk, "text": json.dumps(reordered, ensure_ascii=False)}
                        return new_list
                except Exception:
                    continue
    return result


def _cursor_row_to_synthetic_session_dict(cur_row: Union[sqlite3.Row, Mapping[str, Any]], *, full: bool = False) -> Dict[str, Any]:
    sid = str(_row_val(cur_row, "session_id", ""))
    recent_tools = _loads_list(_row_val(cur_row, "recent_tools_json", "[]"))
    last_seen = float(_row_val(cur_row, "last_seen_at", 0.0) or 0.0)
    last_tool = ""
    last_target = ""
    if recent_tools and isinstance(recent_tools[-1], dict):
        last_tool = str(recent_tools[-1].get("tool") or "")
        last_target = str(recent_tools[-1].get("target") or "")
    synth_row: Dict[str, Any] = {
        "session_id": sid,
        "title": "",
        "initial_scope": "",
        "current_scope": "",
        "scope_history_json": "[]",
        "status": "active",
        "retention": "working",
        "thought": "",
        "associations": "",
        "assumptions": "",
        "open_questions_json": "[]",
        "reader_prediction": "",
        "skeleton": "",
        "slots_json": "{}",
        "refs_json": "[]",
        "scope_locked": 0,
        "rev": 0,
        "created_at": last_seen,
        "updated_at": last_seen,
        "issued_by": "auto",
        "custom_label": "",
        "default_cwd": "",
        "locked_roots_json": "[]",
        "lock_mode": "unlocked",
        "max_tier": "inherit",
        "allow_native_shell": 1,
        "last_tool": last_tool,
        "last_target_path": last_target,
    }
    if full:
        return _session_row_to_full_dict(synth_row, include_scope_history=True)
    return _session_row_to_summary_dict(synth_row)

def _normalize_and_validate_session_paths(
    *,
    default_cwd: Optional[Union[str, Path]] = None,
    locked_roots: Optional[Union[str, Sequence[Union[str, Path]]]] = None,
    guard: Optional[WorkspaceGuard] = None,
) -> Tuple[Optional[str], Optional[List[str]]]:
    """
    Canonicalize `default_cwd` and `locked_roots` via `canonical_realpath` and enforce the
    strict workspace intersection invariant (`guard.restrict_to_workspace` never escalated).
    """
    norm_cwd: Optional[str] = None
    if default_cwd is not None:
        raw_dc = str(default_cwd).strip()
        if not raw_dc:
            norm_cwd = ""
        else:
            dc_real = canonical_realpath(expand_env_and_tilde(raw_dc))
            if guard is not None and guard.restrict_to_workspace and guard.workspace_roots:
                if not guard._is_under_any_workspace(dc_real):
                    ws_disp = ", ".join(f"`{w}`" for w in guard.workspace_roots)
                    raise SessionPolicyError(
                        f"[SESSION POLICY INTERSECTION VIOLATION]: `default_cwd` (`{dc_real}`) escapes authorized global workspace roots [{ws_disp}]."
                    )
            if guard is not None:
                dc_low = str(dc_real).lower().rstrip("\\/")
                if guard._is_state_secret_or_conn_file(dc_real) or any(
                    dc_low == p or dc_low.startswith(p + ("\\" if os.name == "nt" else "/"))
                    for p in guard._read_blocked_prefixes()
                ):
                    raise SessionPolicyError(
                        f"[SESSION POLICY INTERSECTION VIOLATION]: `default_cwd` (`{dc_real}`) points inside protected MCP state/secrets."
                    )
            norm_cwd = str(dc_real)

    norm_roots: Optional[List[str]] = None
    if locked_roots is not None:
        if isinstance(locked_roots, (str, Path)):
            s_lr = str(locked_roots).strip()
            if not s_lr:
                raw_items: List[Any] = []
            elif s_lr.startswith("["):
                parsed_lr = _loads_list(s_lr)
                raw_items = parsed_lr if parsed_lr else [s_lr]
            else:
                raw_items = [s_lr]
        elif isinstance(locked_roots, Sequence):
            raw_items = list(locked_roots)
        else:
            raise SessionPolicyError(f"`locked_roots` must be a sequence of directory paths, got {type(locked_roots).__name__}.")

        dedup_roots: List[str] = []
        seen_keys: Set[str] = set()
        for item in raw_items:
            if item is None or isinstance(item, bool):
                continue
            item_s = str(item).strip()
            if not item_s:
                continue
            lr_real = canonical_realpath(expand_env_and_tilde(item_s))
            if guard is not None and guard.restrict_to_workspace and guard.workspace_roots:
                if not guard._is_under_any_workspace(lr_real):
                    ws_disp = ", ".join(f"`{w}`" for w in guard.workspace_roots)
                    raise SessionPolicyError(
                        f"[SESSION POLICY INTERSECTION VIOLATION]: locked root `{lr_real}` is outside global authorized workspace roots [{ws_disp}]."
                    )
            if guard is not None:
                lr_low = str(lr_real).lower().rstrip("\\/")
                if guard._is_state_secret_or_conn_file(lr_real) or any(
                    lr_low == p or lr_low.startswith(p + ("\\" if os.name == "nt" else "/"))
                    for p in guard._write_blocked_prefixes()
                ):
                    raise SessionPolicyError(
                        f"[SESSION POLICY INTERSECTION VIOLATION]: locked root `{lr_real}` overlaps protected MCP internal state/config directory."
                    )
            k = os.path.normcase(str(lr_real)).rstrip("\\/")
            if k not in seen_keys:
                seen_keys.add(k)
                dedup_roots.append(str(lr_real))
        norm_roots = dedup_roots

    return norm_cwd, norm_roots


def _validate_session_policy_enums(
    *,
    lock_mode: Optional[str] = None,
    max_tier: Optional[str] = None,
    issued_by: Optional[str] = None,
    new_session_permission: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
    clean_lm: Optional[str] = None
    if lock_mode is not None:
        clean_lm = str(lock_mode).strip().lower()
        if clean_lm not in SESSION_LOCK_MODES:
            raise SessionPolicyError(f"Invalid `lock_mode` {lock_mode!r}; expected one of {SESSION_LOCK_MODES}.")

    clean_mt: Optional[str] = None
    if max_tier is not None:
        clean_mt = str(max_tier).strip().lower()
        if clean_mt not in SESSION_MAX_TIERS:
            raise SessionPolicyError(f"Invalid `max_tier` {max_tier!r}; expected one of {SESSION_MAX_TIERS}.")

    clean_ib: Optional[str] = None
    if issued_by is not None:
        clean_ib = str(issued_by).strip().lower()
        if clean_ib not in SESSION_ISSUED_BY_MODES:
            raise SessionPolicyError(f"Invalid `issued_by` {issued_by!r}; expected one of {SESSION_ISSUED_BY_MODES}.")

    clean_nsp: Optional[str] = None
    if new_session_permission is not None:
        clean_nsp = str(new_session_permission).strip().lower()
        if clean_nsp not in MINDBOARD_NEW_SESSION_PERMISSIONS:
            raise SessionPolicyError(
                f"Invalid `new_session_permission` {new_session_permission!r}; expected one of {MINDBOARD_NEW_SESSION_PERMISSIONS}."
            )

    return clean_lm, clean_mt, clean_ib, clean_nsp


def _resolve_session_db_candidates(
    state_root: Optional[Union[Path, str]] = None,
    *,
    workspace_root: Optional[Union[Path, str]] = None,
    guard: Optional[WorkspaceGuard] = None,
    isolation: str = "per_workspace",
    db_path: Optional[Union[Path, str]] = None,
) -> Tuple[Path, List[Path]]:
    """
    Resolve `(primary_db_path, candidate_db_paths)` so session profiles minted with or without
    `guard` (`per_workspace` vs base `<state_root>/mindboard/mindboard.sqlite3`) remain seamlessly
    discoverable across Protocol and Studio endpoints.
    """
    explicit_db: Optional[Path] = None
    if db_path is not None and str(db_path).strip():
        explicit_db = Path(expand_env_and_tilde(str(db_path).strip())).expanduser().resolve()
    elif state_root is not None and str(state_root).strip():
        sr_cand = Path(expand_env_and_tilde(str(state_root).strip())).expanduser().resolve()
        if sr_cand.suffix.lower() in (".sqlite3", ".db", ".sqlite") or sr_cand.is_file():
            explicit_db = sr_cand

    if explicit_db is not None:
        primary = explicit_db
    else:
        primary = resolve_mindboard_db_path(
            state_root=state_root,
            workspace_root=workspace_root,
            guard=guard,
            isolation=isolation,
        )

    cands: List[Path] = [primary]
    seen_norm: Set[str] = {os.path.normcase(str(primary))}

    def _add_cand(p: Path) -> None:
        nk = os.path.normcase(str(p))
        if nk not in seen_norm:
            seen_norm.add(nk)
            cands.append(p)

    mb_root: Optional[Path] = None
    if explicit_db is not None:
        if explicit_db.parent.parent.name.lower() == "workspaces" and explicit_db.parent.parent.parent.name.lower() == "mindboard":
            mb_root = explicit_db.parent.parent.parent
        elif explicit_db.parent.name.lower() == "mindboard":
            mb_root = explicit_db.parent
    else:
        if state_root is not None and str(state_root).strip():
            mb_root = Path(expand_env_and_tilde(str(state_root).strip())).expanduser().resolve() / "mindboard"
        elif guard is not None:
            mb_root = guard.effective_state_root() / "mindboard"

    if mb_root is not None:
        root_db = mb_root / "mindboard.sqlite3"
        if root_db.is_file():
            _add_cand(root_db)
        ws_parent = mb_root / "workspaces"
        if ws_parent.is_dir():
            try:
                ws_dbs = [
                    sub / "mindboard.sqlite3"
                    for sub in ws_parent.iterdir()
                    if sub.is_dir() and (sub / "mindboard.sqlite3").is_file()
                ]
                ws_dbs.sort(key=lambda p: p.stat().st_mtime_ns if p.exists() else 0, reverse=True)
                for wdb in ws_dbs:
                    _add_cand(wdb)
            except OSError:
                pass

    return primary, cands


def _normalize_and_normalize_pair(
    default_cwd: str,
    locked_roots: Optional[Sequence[Union[str, Path]]],
    guard: Optional[WorkspaceGuard],
) -> Tuple[str, List[str]]:
    nc, nr = _normalize_and_validate_session_paths(
        default_cwd=default_cwd,
        locked_roots=locked_roots if locked_roots is not None else [],
        guard=guard,
    )
    return (nc or ""), (nr or [])


def _session_row_to_security_profile(row: Union[sqlite3.Row, Mapping[str, Any]]) -> Dict[str, Any]:
    sec = _extract_session_security_fields(row)
    upd_ts = float(_row_val(row, "updated_at", 0.0) or 0.0)
    return {
        "session_id": str(_row_val(row, "session_id", "")),
        **sec,
        "updated_at": upd_ts,
        "updated_iso": _utc_iso(upd_ts),
        "title": str(_row_val(row, "title", "") or ""),
        "status": str(_row_val(row, "status", "exploring") or "exploring"),
    }


def _infer_auto_anchor_cwd(target_path: str, *, guard: Optional[WorkspaceGuard] = None) -> str:
    raw_t = str(target_path or "").strip()
    if not raw_t:
        return ""
    try:
        expanded = expand_env_and_tilde(raw_t)
        p = Path(expanded)
        if not p.is_absolute():
            if guard is not None and callable(getattr(guard, "normalize_target_path", None)):
                rp = guard.normalize_target_path(raw_t)
            elif guard is not None:
                sess_anchor = (
                    guard._resolve_session_default_anchor()
                    if callable(getattr(guard, "_resolve_session_default_anchor", None))
                    else None
                )
                base_root = (
                    sess_anchor
                    if sess_anchor is not None
                    else (guard.workspace_roots[0] if guard.workspace_roots else None)
                )
                if base_root is None:
                    return ""
                rp = canonical_realpath(base_root / p)
            else:
                return ""
        else:
            rp = canonical_realpath(p)
        cand_dir: Optional[Path] = None
        if rp.is_dir():
            cand_dir = rp
        elif rp.parent.is_dir() and (rp.exists() or rp.parent != Path(rp.anchor)):
            cand_dir = canonical_realpath(rp.parent)
        if cand_dir is None:
            return ""
        if guard is not None:
            if guard.restrict_to_workspace and guard.workspace_roots:
                if not guard._is_under_any_workspace(cand_dir):
                    return ""
            if callable(getattr(guard, "check_path_access", None)):
                if guard.check_path_access(str(cand_dir), mode="read") is not None:
                    return ""
        return str(cand_dir)
    except Exception:
        return ""


def mint_and_register_session(
    state_root: Optional[Union[Path, str]] = None,
    *,
    prefix: str = "sid",
    custom_label: str = "",
    default_cwd: str = "",
    locked_roots: Optional[Sequence[Union[str, Path]]] = None,
    lock_mode: str = "unlocked",
    max_tier: str = _DEFAULT_MAX_TIER,
    allow_native_shell: bool = True,
    issued_by: str = "server_minted",
    new_session_permission: str = "inherit",
    guard: Optional[WorkspaceGuard] = None,
    session_id: Optional[str] = None,
    workspace_root: Optional[Union[Path, str]] = None,
    isolation: str = "per_workspace",
    db_path: Optional[Union[Path, str]] = None,
) -> Dict[str, Any]:
    """
    Mint a high-entropy short session token (`sid-<6hex>`) and immediately persist its
    initial security/lock profile into `sessions` (with automatic `max_tier='readonly'`
    enforcement when `issued_by=='server_minted'` and `new_session_permission=='readonly'`).
    """
    clean_lm, _, clean_ib, clean_nsp = _validate_session_policy_enums(
        lock_mode=lock_mode,
        issued_by=issued_by,
        new_session_permission=new_session_permission,
    )
    assert clean_lm is not None and clean_ib is not None and clean_nsp is not None
    if clean_ib == "server_minted" and clean_nsp == "deny":
        raise SessionPolicyError(
            "[PRESET SESSION REQUIRED]: Auto-minting temporary sessions (`issued_by='server_minted'`) "
            "is disabled under `new_session_permission='deny'`."
        )
    if clean_ib == "server_minted" and clean_nsp == "readonly" and max_tier is _DEFAULT_MAX_TIER:
        eff_max_tier = "readonly"
    else:
        _, validated_mt, _, _ = _validate_session_policy_enums(max_tier=str(max_tier))
        assert validated_mt is not None
        eff_max_tier = validated_mt

    norm_cwd, norm_roots = _normalize_and_normalize_pair(default_cwd, locked_roots, guard)
    clean_pfx = re.sub(r"[^A-Za-z0-9_]", "", str(prefix or "sid").strip())[:16] or "sid"
    clean_lbl = _redact(str(custom_label or "").strip(), guard)[:MAX_TITLE_CHARS]
    allow_shell_int = 1 if bool(allow_native_shell) else 0

    explicit_sid = ""
    if session_id is not None and str(session_id).strip() and str(session_id).strip().lower() != "new":
        explicit_sid, _, sid_err = normalize_session_id(session_id, allow_new=False)
        if sid_err:
            raise SessionPolicyError(sid_err)

    primary_db, _ = _resolve_session_db_candidates(
        state_root,
        workspace_root=workspace_root,
        guard=guard,
        isolation=isolation,
        db_path=db_path,
    )

    now = time.time()
    with _mindboard_tx(primary_db) as conn:
        if explicit_sid:
            sid = explicit_sid
            exists = conn.execute("SELECT 1 FROM sessions WHERE session_id = ?;", (sid,)).fetchone()
            if exists is not None:
                raise SessionPolicyError(f"Session `{sid}` already exists; use `update_session_lock_policy` to modify it.")
        else:
            sid = f"{clean_pfx}-{secrets.token_hex(3)}"
            for _ in range(16):
                dup = conn.execute("SELECT 1 FROM sessions WHERE session_id = ?;", (sid,)).fetchone()
                if dup is None:
                    break
                sid = f"{clean_pfx}-{secrets.token_hex(3)}"

        conn.execute(
            """
            INSERT INTO sessions (
                session_id, title, initial_scope, current_scope, scope_history_json,
                status, retention, thought, associations, assumptions,
                open_questions_json, reader_prediction, skeleton, slots_json, refs_json,
                scope_locked, rev, created_at, updated_at,
                issued_by, custom_label, default_cwd, locked_roots_json,
                lock_mode, max_tier, allow_native_shell, last_tool, last_target_path
            ) VALUES (?, ?, '', '', '[]', 'active', 'working', '', '', '', '[]', '', '', '{}', '[]', 0, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '');
            """,
            (
                sid,
                clean_lbl,
                now,
                now,
                clean_ib,
                clean_lbl,
                norm_cwd,
                json.dumps(norm_roots, ensure_ascii=False),
                clean_lm,
                eff_max_tier,
                allow_shell_int,
            ),
        )
        saved_row = conn.execute("SELECT * FROM sessions WHERE session_id = ?;", (sid,)).fetchone()

    return _session_row_to_summary_dict(saved_row)


def get_session_security_profile(
    state_root: Optional[Union[Path, str]],
    session_id: str,
    *,
    workspace_root: Optional[Union[Path, str]] = None,
    guard: Optional[WorkspaceGuard] = None,
    isolation: str = "per_workspace",
    db_path: Optional[Union[Path, str]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Look up `session_id` in the Mindboard session ledger and return its security/lock profile
    (or `None` if unknown/unregistered).
    """
    sid, _, sid_err = normalize_session_id(session_id, allow_new=False)
    if sid_err:
        return None

    _, cands = _resolve_session_db_candidates(
        state_root,
        workspace_root=workspace_root,
        guard=guard,
        isolation=isolation,
        db_path=db_path,
    )
    for cand_db in cands:
        if not _db_exists_or_degraded(cand_db):
            continue
        try:
            with _managed_mindboard_db(cand_db).read_conn() as conn:
                row = conn.execute("SELECT * FROM sessions WHERE session_id = ?;", (sid,)).fetchone()
            if row is not None:
                return _session_row_to_security_profile(row)
        except sqlite3.Error:
            continue

    return None


def update_session_lock_policy(
    state_root: Optional[Union[Path, str]],
    session_id: str,
    *,
    custom_label: Optional[str] = None,
    default_cwd: Optional[str] = None,
    locked_roots: Optional[Sequence[Union[str, Path]]] = None,
    lock_mode: Optional[str] = None,
    max_tier: Optional[str] = None,
    allow_native_shell: Optional[bool] = None,
    guard: Optional[WorkspaceGuard] = None,
    workspace_root: Optional[Union[Path, str]] = None,
    isolation: str = "per_workspace",
    db_path: Optional[Union[Path, str]] = None,
) -> Dict[str, Any]:
    """
    Update (or pre-create as `issued_by='human_preset'`) a session's directory lock mode,
    locked roots, default cwd, label, max tier, or native shell permission.
    Enforces strict path canonicalization and global `WorkspaceGuard` intersection.
    """
    sid, _, sid_err = normalize_session_id(session_id, allow_new=False)
    if sid_err:
        raise SessionPolicyError(sid_err)

    clean_lm, clean_mt, _, _ = _validate_session_policy_enums(lock_mode=lock_mode, max_tier=max_tier)
    norm_cwd, norm_roots = _normalize_and_validate_session_paths(
        default_cwd=default_cwd,
        locked_roots=locked_roots,
        guard=guard,
    )

    primary_db, cands = _resolve_session_db_candidates(
        state_root,
        workspace_root=workspace_root,
        guard=guard,
        isolation=isolation,
        db_path=db_path,
    )

    target_dbs: List[Path] = []
    for cand_db in cands:
        if not _db_exists_or_degraded(cand_db):
            continue
        try:
            with _managed_mindboard_db(cand_db).read_conn() as conn_chk:
                found = conn_chk.execute("SELECT 1 FROM sessions WHERE session_id = ?;", (sid,)).fetchone()
            if found is not None:
                target_dbs.append(cand_db)
        except sqlite3.Error:
            continue

    if not target_dbs:
        target_dbs = [primary_db]

    latest_summary: Optional[Dict[str, Any]] = None
    now = time.time()
    for t_db in target_dbs:
        with _mindboard_tx(t_db) as conn:
            existing = conn.execute("SELECT * FROM sessions WHERE session_id = ?;", (sid,)).fetchone()
            if existing is None:
                init_lbl = _redact(str(custom_label or "").strip(), guard)[:MAX_TITLE_CHARS] if custom_label is not None else ""
                conn.execute(
                    """
                    INSERT INTO sessions (
                        session_id, title, initial_scope, current_scope, scope_history_json,
                        status, retention, thought, associations, assumptions,
                        open_questions_json, reader_prediction, skeleton, slots_json, refs_json,
                        scope_locked, rev, created_at, updated_at,
                        issued_by, custom_label, default_cwd, locked_roots_json,
                        lock_mode, max_tier, allow_native_shell, last_tool, last_target_path
                    ) VALUES (?, ?, '', '', '[]', 'active', 'working', '', '', '', '[]', '', '', '{}', '[]', 0, 0, ?, ?, 'human_preset', ?, ?, ?, ?, ?, ?, '', '');
                    """,
                    (
                        sid,
                        init_lbl,
                        now,
                        now,
                        init_lbl,
                        norm_cwd if norm_cwd is not None else "",
                        json.dumps(norm_roots if norm_roots is not None else [], ensure_ascii=False),
                        clean_lm if clean_lm is not None else "unlocked",
                        clean_mt if clean_mt is not None else "inherit",
                        (1 if bool(allow_native_shell) else 0) if allow_native_shell is not None else 1,
                    ),
                )
            else:
                cur_sec = _extract_session_security_fields(existing)
                eff_lbl = (
                    _redact(str(custom_label).strip(), guard)[:MAX_TITLE_CHARS]
                    if custom_label is not None
                    else cur_sec["custom_label"]
                )
                cur_title = str(existing["title"] or "")
                eff_title = eff_lbl if (custom_label is not None and not cur_title) else cur_title
                eff_cwd = norm_cwd if norm_cwd is not None else cur_sec["default_cwd"]
                eff_roots = norm_roots if norm_roots is not None else cur_sec["locked_roots"]
                eff_lm = clean_lm if clean_lm is not None else cur_sec["lock_mode"]
                eff_mt = clean_mt if clean_mt is not None else cur_sec["max_tier"]
                eff_sh = (1 if bool(allow_native_shell) else 0) if allow_native_shell is not None else (1 if cur_sec["allow_native_shell"] else 0)
                conn.execute(
                    """
                    UPDATE sessions SET
                        title = ?, custom_label = ?, default_cwd = ?, locked_roots_json = ?,
                        lock_mode = ?, max_tier = ?, allow_native_shell = ?, updated_at = ?
                    WHERE session_id = ?;
                    """,
                    (
                        eff_title,
                        eff_lbl,
                        eff_cwd,
                        json.dumps(eff_roots, ensure_ascii=False),
                        eff_lm,
                        eff_mt,
                        eff_sh,
                        now,
                        sid,
                    ),
                )
            updated_row = conn.execute("SELECT * FROM sessions WHERE session_id = ?;", (sid,)).fetchone()
            if latest_summary is None:
                latest_summary = _session_row_to_summary_dict(updated_row)

    assert latest_summary is not None
    return latest_summary


def record_session_tool_activity(
    state_root: Optional[Union[Path, str]],
    session_id: str,
    *,
    tool_name: str = "",
    target_path: str = "",
    auto_anchor_cwd: bool = True,
    guard: Optional[WorkspaceGuard] = None,
    workspace_root: Optional[Union[Path, str]] = None,
    isolation: str = "per_workspace",
    db_path: Optional[Union[Path, str]] = None,
) -> None:
    """
    Lightweight activity touch recording `last_tool`, `last_target_path`, and `updated_at`
    for `session_id` (including sessions that never called `think`), and gently anchoring
    `default_cwd` on first file/directory target when `default_cwd` is empty.
    """
    sid, _, sid_err = normalize_session_id(session_id, allow_new=False)
    if sid_err:
        return

    clean_tool = str(tool_name or "").strip()[:80]
    clean_target = _redact(str(target_path or "").strip(), guard)[:500]
    anchor_dir = _infer_auto_anchor_cwd(target_path, guard=guard) if auto_anchor_cwd else ""

    primary_db, cands = _resolve_session_db_candidates(
        state_root,
        workspace_root=workspace_root,
        guard=guard,
        isolation=isolation,
        db_path=db_path,
    )

    target_db = primary_db
    for cand_db in cands:
        if not _db_exists_or_degraded(cand_db):
            continue
        try:
            with _managed_mindboard_db(cand_db).read_conn() as conn_chk:
                found = conn_chk.execute("SELECT 1 FROM sessions WHERE session_id = ?;", (sid,)).fetchone()
            if found is not None:
                target_db = cand_db
                break
        except sqlite3.Error:
            continue

    now = time.time()
    with _mindboard_tx(target_db) as conn:
        existing = conn.execute(
            "SELECT default_cwd, last_tool, last_target_path FROM sessions WHERE session_id = ?;",
            (sid,),
        ).fetchone()
        if existing is None:
            conn.execute(
                """
                INSERT INTO sessions (
                    session_id, title, initial_scope, current_scope, scope_history_json,
                    status, retention, thought, associations, assumptions,
                    open_questions_json, reader_prediction, skeleton, slots_json, refs_json,
                    scope_locked, rev, created_at, updated_at,
                    issued_by, custom_label, default_cwd, locked_roots_json,
                    lock_mode, max_tier, allow_native_shell, last_tool, last_target_path
                ) VALUES (?, '', '', '', '[]', 'active', 'working', '', '', '', '[]', '', '', '{}', '[]', 0, 0, ?, ?, 'auto', '', ?, '[]', 'unlocked', 'inherit', 1, ?, ?);
                """,
                (sid, now, now, anchor_dir, clean_tool, clean_target),
            )
        else:
            cur_dcwd = str(existing["default_cwd"] or "").strip()
            eff_dcwd = anchor_dir if (auto_anchor_cwd and anchor_dir and not cur_dcwd) else cur_dcwd
            eff_tool = clean_tool if clean_tool else str(existing["last_tool"] or "")
            eff_target = clean_target if clean_target else str(existing["last_target_path"] or "")
            conn.execute(
                """
                UPDATE sessions SET
                    default_cwd = ?, last_tool = ?, last_target_path = ?, updated_at = ?
                WHERE session_id = ?;
                """,
                (eff_dcwd, eff_tool, eff_target, now, sid),
            )


def get_mindboard_overview(
    state_root: Optional[Union[Path, str]] = None,
    *,
    workspace_root: Optional[Union[Path, str]] = None,
    guard: Optional[WorkspaceGuard] = None,
    isolation: str = "per_workspace",
    db_path: Optional[Union[Path, str]] = None,
    max_sessions: int = 50,
    max_messages: int = 60,
) -> Dict[str, Any]:
    """
    Return active/recent Mindboard sessions (including sessions that only called regular
    file/exec tools without `think`), security/directory-lock attributes, and board messages.
    """
    primary_db, cands = _resolve_session_db_candidates(
        state_root,
        workspace_root=workspace_root,
        guard=guard,
        isolation=isolation,
        db_path=db_path,
    )

    sessions_by_id: Dict[str, Dict[str, Any]] = {}
    recent_tools_map: Dict[str, List[Any]] = {}
    messages_out: List[Dict[str, Any]] = []

    scan_dbs: List[Path] = [primary_db]
    for c_db in cands[1:]:
        if c_db.parent.name.lower() == "mindboard":
            scan_dbs.append(c_db)
        elif workspace_root is None and guard is None and db_path is None:
            scan_dbs.append(c_db)

    degraded = any(is_shared_memory_fallback_active(s_db) for s_db in scan_dbs)
    for idx_db, s_db in enumerate(scan_dbs):
        if not _db_exists_or_degraded(s_db):
            continue
        try:
            mgr = _managed_mindboard_db(s_db)
            with mgr.read_conn() as conn:
                if mgr.degraded_in_memory:
                    degraded = True
                s_rows = conn.execute(
                    "SELECT * FROM sessions ORDER BY updated_at DESC LIMIT ?;",
                    (int(max_sessions),),
                ).fetchall()
                c_rows = conn.execute(
                    "SELECT session_id, recent_tools_json, last_seen_at FROM delivery_cursors ORDER BY last_seen_at DESC LIMIT 100;"
                ).fetchall()
                m_rows = (
                    conn.execute("SELECT * FROM board_messages ORDER BY seq DESC LIMIT ?;", (int(max_messages),)).fetchall()
                    if idx_db == 0
                    else []
                )
        except sqlite3.Error:
            continue

        for sr in s_rows:
            sid_k = str(sr["session_id"])
            cand_summary = _session_row_to_summary_dict(sr)
            prev = sessions_by_id.get(sid_k)
            if prev is None or float(cand_summary.get("updated_at") or 0.0) > float(prev.get("updated_at") or 0.0):
                sessions_by_id[sid_k] = cand_summary

        for cr in c_rows:
            csid = str(cr["session_id"])
            rt_list = _loads_list(cr["recent_tools_json"])
            if csid not in recent_tools_map and rt_list:
                recent_tools_map[csid] = rt_list
            if csid and csid not in sessions_by_id:
                sessions_by_id[csid] = _cursor_row_to_synthetic_session_dict(cr, full=False)
            elif csid in sessions_by_id and rt_list:
                cur_doc = sessions_by_id[csid]
                if not cur_doc.get("last_tool") and isinstance(rt_list[-1], dict):
                    cur_doc["last_tool"] = str(rt_list[-1].get("tool") or "")
                    cur_doc["last_target_path"] = str(rt_list[-1].get("target") or "")

        if idx_db == 0:
            messages_out = [_msg_row_to_dict(r, wrap_untrusted=False) for r in m_rows]

    ordered_sessions = sorted(
        sessions_by_id.values(),
        key=lambda d: float(d.get("updated_at") or 0.0),
        reverse=True,
    )[: max(1, int(max_sessions))]

    return {
        "ok": True,
        "generated_iso": _utc_iso(),
        "db_path": str(primary_db),
        "degraded_in_memory": degraded,
        "sessions": ordered_sessions,
        "active_sessions": [s for s in ordered_sessions if s.get("status") not in ("done", "archived")],
        "messages": messages_out,
        "recent_tools_by_session": recent_tools_map,
    }


def export_mindboard_snapshot(db_path: Path, *, max_sessions: int = 50, max_messages: int = 60) -> Dict[str, Any]:
    """Export compact JSON snapshot of `sessions` and `board_messages` for cross-node view mirroring."""
    eff_db = Path(db_path).expanduser().resolve()
    if not _db_exists_or_degraded(eff_db):
        return {"ok": True, "sessions": [], "messages": [], "cursors": {}}
    with _managed_mindboard_db(eff_db).read_conn() as conn:
        s_rows = conn.execute("SELECT * FROM sessions ORDER BY updated_at DESC LIMIT ?;", (int(max_sessions),)).fetchall()
        m_rows = conn.execute("SELECT * FROM board_messages ORDER BY seq DESC LIMIT ?;", (int(max_messages),)).fetchall()
        c_rows = conn.execute("SELECT session_id, recent_tools_json, last_seen_at FROM delivery_cursors ORDER BY last_seen_at DESC LIMIT 100;").fetchall()

    sessions_list: List[Dict[str, Any]] = [_session_row_to_full_dict(r, include_scope_history=True) for r in s_rows]
    seen_sids = {str(s.get("session_id") or "") for s in sessions_list}
    tools_by_sid: Dict[str, List[Any]] = {}
    for cr in c_rows:
        csid = str(cr["session_id"])
        rt_l = _loads_list(cr["recent_tools_json"])
        tools_by_sid[csid] = rt_l
        if csid and csid not in seen_sids:
            seen_sids.add(csid)
            sessions_list.append(_cursor_row_to_synthetic_session_dict(cr, full=True))

    sessions_list.sort(key=lambda d: float(d.get("updated_at") or 0.0), reverse=True)
    return {
        "ok": True,
        "generated_iso": _utc_iso(),
        "sessions": sessions_list[: max(1, int(max_sessions))],
        "messages": [_msg_row_to_dict(r, wrap_untrusted=False) for r in m_rows],
        "recent_tools_by_session": tools_by_sid,
    }


def render_snapshot_to_views_dir(snapshot: Dict[str, Any], views_dir: Path) -> int:
    """Render an exported mindboard snapshot directly into a local `views/*.md` directory."""
    sessions = snapshot.get("sessions") if isinstance(snapshot, dict) else None
    messages = snapshot.get("messages") if isinstance(snapshot, dict) else None
    tools_map = (snapshot.get("recent_tools_by_session") or {}) if isinstance(snapshot, dict) else {}
    if not isinstance(sessions, list):
        return 0
    eff_views = Path(views_dir).expanduser().resolve()
    written = 0
    for s_doc in sessions:
        if isinstance(s_doc, dict) and s_doc.get("session_id"):
            sid = str(s_doc["session_id"])
            if _atomic_write_view_best_effort(
                eff_views / safe_view_filename(sid),
                render_session_markdown(s_doc, tools_map.get(sid)),
            ):
                written += 1
    ov_lines: List[str] = [
        "# Mindboard Overview (`think + blackboard`)",
        "",
        f"_Synced at `{_utc_iso()}`_",
        "",
        "## Active & Recent Sessions",
        "",
        "| Session ID | Title | Status | Initial -> Current Scope | Open Qs | Rev | Updated |",
        "| :--- | :--- | :--- | :--- | :---: | :---: | :--- |",
    ]
    for s_doc in sessions:
        if not isinstance(s_doc, dict):
            continue
        isc = _escape_md_cell(str(s_doc.get("initial_scope") or ""), 80)
        csc = _escape_md_cell(str(s_doc.get("current_scope") or ""), 80)
        sc_disp = f"{isc} -> {csc}" if (isc and isc != csc) else (csc or isc or "-")
        ttl = _escape_md_cell(str(s_doc.get("title") or s_doc.get("custom_label") or "-"), 50)
        ov_lines.append(
            f"| `{s_doc.get('session_id', '')}` | {ttl} | `{s_doc.get('status', '')}` | {sc_disp} | {s_doc.get('open_questions_count', 0)} | {s_doc.get('rev', 1)} | `{s_doc.get('updated_iso', '')}` |"
        )
    if isinstance(messages, list) and messages:
        ov_lines.extend(["", "## Recent Blackboard Stream (Public & Direct)", ""])
        for md in messages:
            if not isinstance(md, dict):
                continue
            t_ids = md.get("to_ids") or []
            target_str = (", ".join(f"`{t}`" for t in t_ids)) if t_ids else "**PUBLIC**"
            trust = str(md.get("source_trust") or "trusted")
            trust_badge = f" `[{trust}]`" if trust != "trusted" else ""
            snippet = str(md.get("content") or "").replace("\n", " ")[:240]
            ov_lines.append(
                f"- **#{md.get('seq', 0)}** `{md.get('created_iso', '')}` `{md.get('from_id', '')}` -> {target_str} (`{md.get('kind', 'note')}`){trust_badge}: {snippet}"
            )
    ov_lines.append("")
    if _atomic_write_view_best_effort(eff_views / "_overview.md", "\n".join(ov_lines)):
        written += 1
    return written


def _extract_file_diff_detail(
    base_op: str,
    res_dict: Optional[Mapping[str, Any]],
    *,
    fallback_path: str = "",
    guard: Optional[WorkspaceGuard] = None,
) -> Dict[str, Any]:
    d: Dict[str, Any] = dict(res_dict) if isinstance(res_dict, Mapping) else {}
    diff_prev = _redact(str(d.get("diff_preview") or d.get("unified_diff") or ""), guard)[:4000]
    added_opt = d.get("lines_added") if d.get("lines_added") is not None else d.get("added")
    removed_opt = d.get("lines_removed") if d.get("lines_removed") is not None else d.get("removed")
    changed_opt = d.get("lines_changed")
    if diff_prev and (added_opt is None or removed_opt is None):
        add_c = 0
        rem_c = 0
        for ln in diff_prev.splitlines():
            if ln.startswith("+") and not ln.startswith("+++"):
                add_c += 1
            elif ln.startswith("-") and not ln.startswith("---"):
                rem_c += 1
        if added_opt is None:
            added_opt = add_c
        if removed_opt is None:
            removed_opt = rem_c

    if base_op == "multi_patch" and isinstance(d.get("results"), list):
        sub_add = 0
        sub_rem = 0
        sub_snaps: List[str] = []
        for item in d["results"]:
            if not isinstance(item, Mapping):
                continue
            sp = str(item.get("diff_preview") or "")
            if sp:
                for ln in sp.splitlines():
                    if ln.startswith("+") and not ln.startswith("+++"):
                        sub_add += 1
                    elif ln.startswith("-") and not ln.startswith("---"):
                        sub_rem += 1
            if item.get("undo_snapshot"):
                sub_snaps.append(str(item["undo_snapshot"]))
        if added_opt is None and sub_add:
            added_opt = sub_add
        if removed_opt is None and sub_rem:
            removed_opt = sub_rem
        if not d.get("undo_snapshot") and sub_snaps:
            d["undo_snapshot"] = sub_snaps[0]

    added_i = int(added_opt or 0) if isinstance(added_opt, (int, float)) and not isinstance(added_opt, bool) else 0
    removed_i = int(removed_opt or 0) if isinstance(removed_opt, (int, float)) and not isinstance(removed_opt, bool) else 0
    if isinstance(changed_opt, (int, float)) and not isinstance(changed_opt, bool):
        lines_changed_i = int(changed_opt)
    elif added_i or removed_i:
        lines_changed_i = added_i + removed_i
    elif isinstance(d.get("lines_written"), (int, float)) and not isinstance(d.get("lines_written"), bool):
        lines_changed_i = int(d["lines_written"])
    else:
        lines_changed_i = 0

    undo_snap = str(
        d.get("undo_snapshot")
        or d.get("snapshot_path")
        or d.get("backup_path")
        or d.get("trash_path")
        or d.get("trashed_to")
        or ""
    )[:400]
    eff_path = _redact(str(d.get("path") or fallback_path or ""), guard)[:300]
    return {
        "path": eff_path,
        "op": base_op,
        "lines_changed": lines_changed_i,
        "added": added_i,
        "removed": removed_i,
        "undo_snapshot": undo_snap,
    }


def record_tool_call_start(
    state_root: Optional[Union[Path, str]] = None,
    *,
    call_id: str = "",
    session_id: str = "",
    explicit_session_id: str = "",
    caller: str = "",
    conn_key: str = "",
    mcp_session_header: str = "",
    tool_name: str = "",
    tool_base_name: str = "",
    target_path: str = "",
    args_summary: str = "",
    guard: Optional[WorkspaceGuard] = None,
    workspace_root: Optional[Union[Path, str]] = None,
    isolation: str = "per_workspace",
    db_path: Optional[Union[Path, str]] = None,
    db_path_override: Optional[Union[Path, str]] = None,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Record an active row in `inflight_calls` (cleaning `>=900s` expired zombies) using `ManagedWalDatabase`.
    Skips DB creation when anonymous (`eff_sid == ''`) and no Mindboard DB exists yet, or for `get_status`.
    """
    cid = str(call_id or "").strip()[:80] or f"call-{secrets.token_hex(6)}"
    clean_tool = _redact(str(tool_name or tool_base_name or "").strip(), guard)[:80]
    base_op = str(tool_base_name or _strip_tool_device_prefix(clean_tool)).strip()
    if base_op == "get_status":
        return {"ok": True, "call_id": cid, "recorded": False}

    eff_sid = extract_usable_caller_id(
        explicit_session_id or session_id,
        caller,
        mcp_session_header,
        allow_transport_fallback=False,
    )
    primary_db, cands = _resolve_session_db_candidates(
        state_root,
        workspace_root=workspace_root,
        guard=guard,
        isolation=isolation,
        db_path=db_path_override if db_path_override is not None else db_path,
    )
    target_db = _locate_existing_session_db(eff_sid, primary_db, cands) if eff_sid else primary_db
    if not eff_sid and not _db_exists_or_degraded(target_db):
        return {"ok": True, "call_id": cid, "recorded": False}

    clean_target = _redact(str(target_path or "").strip(), guard)[:260]
    clean_args = _redact(str(args_summary or "").strip(), guard)[:500]
    clean_conn = str(conn_key or "").strip()[:120]
    now = float(now_ts) if now_ts is not None else time.time()

    with _mindboard_tx(target_db) as conn:
        conn.execute(
            "DELETE FROM inflight_calls WHERE heartbeat_at < ?;",
            (now - float(INFLIGHT_ZOMBIE_TTL_SEC) * 4.0,),
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO inflight_calls (
                call_id, session_id, conn_key, tool_name, target_path, args_summary, started_at, heartbeat_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (cid, eff_sid, clean_conn, clean_tool, clean_target, clean_args, now, now),
        )
    return {"ok": True, "call_id": cid, "session_id": eff_sid, "recorded": True}


def record_tool_call_finish(
    state_root: Optional[Union[Path, str]] = None,
    *,
    call_id: str = "",
    session_id: str = "",
    explicit_session_id: str = "",
    caller: str = "",
    conn_key: str = "",
    mcp_session_header: str = "",
    tool_name: str = "",
    tool_base_name: str = "",
    target_path: str = "",
    duration_ms: Optional[float] = None,
    ok: bool = True,
    outcome_unknown: bool = False,
    headline: str = "",
    error_summary: str = "",
    extra_detail: Optional[Mapping[str, Any]] = None,
    result_payload: Any = None,
    guard: Optional[WorkspaceGuard] = None,
    workspace_root: Optional[Union[Path, str]] = None,
    isolation: str = "per_workspace",
    db_path: Optional[Union[Path, str]] = None,
    db_path_override: Optional[Union[Path, str]] = None,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Remove completed `call_id` from `inflight_calls` and persist `call_diff_refs` (`undo_snapshot`,
    `lines_changed`) for mutating file tools.
    """
    _ = (conn_key, duration_ms, headline, error_summary, extra_detail)
    cid = str(call_id or "").strip()[:80]
    if not cid:
        return {"ok": True, "recorded": False}
    clean_tool = _redact(str(tool_name or tool_base_name or "").strip(), guard)[:80]
    base_op = str(tool_base_name or _strip_tool_device_prefix(clean_tool)).strip()
    if base_op == "get_status":
        return {"ok": True, "call_id": cid, "recorded": False}

    eff_sid = extract_usable_caller_id(
        explicit_session_id or session_id,
        caller,
        mcp_session_header,
        allow_transport_fallback=False,
    )
    primary_db, cands = _resolve_session_db_candidates(
        state_root,
        workspace_root=workspace_root,
        guard=guard,
        isolation=isolation,
        db_path=db_path_override if db_path_override is not None else db_path,
    )
    target_db = _locate_existing_session_db(eff_sid, primary_db, cands) if eff_sid else primary_db
    if not _db_exists_or_degraded(target_db):
        return {"ok": True, "call_id": cid, "recorded": False}

    res_dict: Optional[Dict[str, Any]] = None
    if isinstance(result_payload, dict):
        res_dict = result_payload
    elif isinstance(result_payload, list) and result_payload:
        b0 = result_payload[0]
        if isinstance(b0, Mapping) and b0.get("type") == "text" and isinstance(b0.get("text"), str):
            with contextlib.suppress(Exception):
                parsed = json.loads(b0["text"])
                if isinstance(parsed, dict):
                    res_dict = parsed

    eff_ok = bool(ok) and not bool(outcome_unknown)
    if res_dict is not None and res_dict.get("ok") is False:
        eff_ok = False
    clean_target = _redact(str(target_path or "").strip(), guard)[:260]
    now = float(now_ts) if now_ts is not None else time.time()

    with _mindboard_tx(target_db) as conn:
        conn.execute("DELETE FROM inflight_calls WHERE call_id = ?;", (cid,))
        if eff_ok and base_op in FILE_DIFF_BASE_TOOLS:
            diff_info = _extract_file_diff_detail(base_op, res_dict, fallback_path=clean_target, guard=guard)
            conn.execute(
                """
                INSERT OR REPLACE INTO call_diff_refs (call_id, session_id, ts, target_path, detail_json)
                VALUES (?, ?, ?, ?, ?);
                """,
                (
                    cid,
                    eff_sid,
                    now,
                    diff_info["path"] or clean_target,
                    json.dumps(diff_info, ensure_ascii=False),
                ),
            )
            conn.execute(
                """
                DELETE FROM call_diff_refs
                WHERE call_id NOT IN (SELECT call_id FROM call_diff_refs ORDER BY ts DESC LIMIT 300);
                """
            )
    return {"ok": True, "call_id": cid, "recorded": True, "outcome_unknown": bool(outcome_unknown)}


def _read_audit_jsonl_tail(fp: Path, max_bytes: int = 128 * 1024) -> List[Dict[str, Any]]:
    if not fp.is_file():
        return []
    try:
        st_size = fp.stat().st_size
        if st_size <= 0:
            return []
        with fp.open("rb") as fh:
            offset = max(0, st_size - max(4096, int(max_bytes)))
            fh.seek(offset)
            raw = fh.read(max(4096, int(max_bytes)))
        lines = raw.decode("utf-8", errors="replace").splitlines()
        if offset > 0 and len(lines) > 1:
            lines = lines[1:]
        rows: List[Dict[str, Any]] = []
        for ln in lines:
            s_ln = ln.strip()
            if not s_ln:
                continue
            try:
                obj = json.loads(s_ln)
                if isinstance(obj, dict):
                    rows.append(obj)
            except Exception:
                continue
        return rows
    except Exception:
        return []


def reconcile_session_calls(
    state_root: Optional[Union[Path, str]] = None,
    *,
    session_id: str = "",
    caller: str = "",
    limit: int = 5,
    since_epoch: float = 0.0,
    target_path: str = "",
    workspace_root: Optional[Union[Path, str]] = None,
    guard: Optional[WorkspaceGuard] = None,
    isolation: str = "per_workspace",
    db_path: Optional[Union[Path, str]] = None,
    db_path_override: Optional[Union[Path, str]] = None,
    audit_tail_path: Optional[Union[Path, str]] = None,
    recent_audit_events: Optional[Sequence[Any]] = None,
    proc_boot_epoch: Optional[float] = None,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Pure read-only deterministic call reconciliation aggregating:
    1) Local SQLite `inflight_calls` (with `started_at < PROC_BOOT_EPOCH` instant crash detection
       and `>= 900s` zombie suspect flagging; never mutates or deletes rows),
    2) Local `audit.jsonl` / `mcp_audit.jsonl` tail (`<= 128 KiB`) + optional in-memory `recent_audit_events`,
    3) Local SQLite `call_diff_refs` `undo_snapshot` & line-change anchors.
    """
    eff_limit = max(1, min(20, int(limit or 5)))
    now = float(now_ts) if now_ts is not None else time.time()
    boot_ep = float(proc_boot_epoch) if proc_boot_epoch is not None else float(PROC_BOOT_EPOCH)
    eff_since = float(since_epoch or 0.0)
    clean_tgt_filter = str(target_path or "").strip()

    clean_sid = extract_usable_caller_id(session_id, caller, allow_transport_fallback=False)
    match_ids: Set[str] = {
        s
        for s in (clean_sid, str(session_id or "").strip(), str(caller or "").strip())
        if s and s.lower() not in _PLACEHOLDER_IDS
    }
    matched_by = (
        "caller_or_session_id"
        if match_ids
        else ("recent_window_unscoped" if clean_tgt_filter else "unscoped_empty")
    )

    primary_db, cands = _resolve_session_db_candidates(
        state_root,
        workspace_root=workspace_root,
        guard=guard,
        isolation=isolation,
        db_path=db_path_override if db_path_override is not None else db_path,
    )
    target_db = _locate_existing_session_db(clean_sid, primary_db, cands) if clean_sid else primary_db
    dbs_to_read = [p for p in dict.fromkeys([target_db, primary_db, *cands]) if _db_exists_or_degraded(p)]

    inflight_by_cid: Dict[str, Dict[str, Any]] = {}
    file_diff_by_cid: Dict[str, Dict[str, Any]] = {}

    for cand_db in dbs_to_read:
        with _managed_mindboard_db(cand_db).read_conn() as conn:
            inf_rows = conn.execute("SELECT * FROM inflight_calls ORDER BY started_at DESC LIMIT 80;").fetchall()
            diff_rows = conn.execute("SELECT * FROM call_diff_refs ORDER BY ts DESC LIMIT 120;").fetchall()

        for dr in diff_rows:
            d_cid = str(_row_val(dr, "call_id", "") or "").strip()
            if d_cid and d_cid not in file_diff_by_cid:
                det = _loads_dict(_row_val(dr, "detail_json", "{}"))
                file_diff_by_cid[d_cid] = {
                    "undo_snapshot": str(det.get("undo_snapshot") or ""),
                    "lines_changed": int(det.get("lines_changed") or 0),
                    "added": int(det.get("added") or 0),
                    "removed": int(det.get("removed") or 0),
                    "path": str(det.get("path") or _row_val(dr, "target_path", "") or ""),
                }

        for ir in inf_rows:
            i_cid = str(_row_val(ir, "call_id", "") or "").strip()
            if not i_cid or i_cid in inflight_by_cid:
                continue
            i_tool = str(_row_val(ir, "tool_name", "") or "").strip()
            i_base = _strip_tool_device_prefix(i_tool)
            if i_base == "get_status":
                continue
            i_sid = str(_row_val(ir, "session_id", "") or "").strip()
            i_tgt = str(_row_val(ir, "target_path", "") or "").strip()
            st_at = float(_row_val(ir, "started_at", 0.0) or 0.0)
            hb_at = float(_row_val(ir, "heartbeat_at", 0.0) or st_at)
            if eff_since > 0.0 and st_at < (eff_since - 5.0):
                continue
            if match_ids:
                if i_sid not in match_ids:
                    continue
            elif clean_tgt_filter:
                if clean_tgt_filter not in i_tgt or (now - st_at) > 120.0:
                    continue
            else:
                continue
            inflight_by_cid[i_cid] = {
                "call_id": i_cid,
                "session_id": i_sid,
                "tool": i_tool,
                "base_name": i_base,
                "target_path": i_tgt,
                "args_summary": str(_row_val(ir, "args_summary", "") or "")[:200],
                "started_at": st_at,
                "heartbeat_at": hb_at,
            }

    cand_audit_paths: List[Path] = []

    def _add_audit_fp(raw_p: Optional[Union[Path, str]]) -> None:
        if not raw_p:
            return
        try:
            p_obj = Path(str(raw_p)).expanduser().resolve()
        except OSError:
            p_obj = Path(str(raw_p))
        if p_obj not in cand_audit_paths:
            cand_audit_paths.append(p_obj)

    _add_audit_fp(audit_tail_path)
    eff_st = (
        Path(state_root).expanduser()
        if state_root is not None
        else (guard.effective_state_root() if guard is not None else None)
    )
    if eff_st is not None:
        _add_audit_fp(eff_st / "logs" / "audit.jsonl")
        _add_audit_fp(eff_st / "logs" / "mcp_audit.jsonl")
        _add_audit_fp(eff_st.parent / "logs" / "audit.jsonl")
        _add_audit_fp(eff_st.parent / "logs" / "mcp_audit.jsonl")
    env_logs = (os.environ.get("COSMOS_MCP_LOGS_DIR") or "").strip()
    if env_logs:
        _add_audit_fp(Path(env_logs) / "audit.jsonl")
        _add_audit_fp(Path(env_logs) / "mcp_audit.jsonl")

    audit_end_by_cid: Dict[str, Dict[str, Any]] = {}

    def _ingest_audit_dict(a_row: Mapping[str, Any]) -> None:
        ev_type = str(a_row.get("event") or "mcp_end").strip().lower()
        if ev_type not in ("", "mcp_end"):
            return
        a_tool = str(a_row.get("resolved_tool") or a_row.get("tool") or "").strip()
        a_base = str(a_row.get("base_name") or _strip_tool_device_prefix(a_tool)).strip()
        if a_base == "get_status":
            return
        a_caller = str(a_row.get("caller") or "").strip()
        a_path = str(a_row.get("path") or a_row.get("target_path") or "").strip()
        a_cmd = str(a_row.get("command") or a_row.get("command_preview") or "").strip()
        a_ep = float(
            a_row.get("epoch")
            if a_row.get("epoch") is not None
            else (a_row.get("ts") if isinstance(a_row.get("ts"), (int, float)) else 0.0)
            or 0.0
        )
        if eff_since > 0.0 and a_ep > 0.0 and a_ep < (eff_since - 5.0):
            return
        if match_ids:
            if a_caller not in match_ids:
                return
        elif clean_tgt_filter:
            if clean_tgt_filter not in a_path or (a_ep > 0.0 and (now - a_ep) > 120.0):
                return
        else:
            return
        a_cid = str(a_row.get("call_id") or "").strip() or f"audit-{a_ep:.3f}-{a_tool}"
        err_c = str(a_row.get("error_code") or "").strip()
        err_m = str(a_row.get("error") or "").strip()
        status_raw = str(a_row.get("status") or ("ok" if a_row.get("ok") else "error")).strip().lower()
        is_timed_out = (
            status_raw == "timeout"
            or bool(a_row.get("timed_out"))
            or err_c.upper() in ("MCP_TOOL_TIMEOUT", "ERR_TIMEOUT", "TIMEOUT", "OMNI_ACTION_TIMEOUT")
        )
        if is_timed_out and status_raw != "timeout":
            status_raw = "timeout"
        ok_bool = (not is_timed_out) and bool(a_row.get("ok")) and status_raw == "ok"
        rec_state = "TIMED_OUT" if is_timed_out else ("COMPLETED_OK" if ok_bool else "COMPLETED_FAILED")
        rec_item: Dict[str, Any] = {
            "call_id": a_cid,
            "ts": str(a_row.get("ts") if isinstance(a_row.get("ts"), str) else (_utc_iso(a_ep) if a_ep > 0 else "")),
            "epoch": round(a_ep, 3) if a_ep > 0 else 0.0,
            "tool": a_tool,
            "base_name": a_base,
            "target_path_or_cmd": (a_path or a_cmd)[:240],
            "reconcile_state": rec_state,
            "audit_status": status_raw,
            "duration_ms": round(float(a_row.get("duration_ms") or 0.0), 2),
        }
        if is_timed_out:
            rec_item["timed_out"] = True
        raw_ec = a_row.get("exit_code")
        if isinstance(raw_ec, int) and not isinstance(raw_ec, bool):
            rec_item["exit_code"] = raw_ec
        raw_b = a_row.get("bytes") if a_row.get("bytes") is not None else a_row.get("bytes_count")
        if isinstance(raw_b, int) and not isinstance(raw_b, bool) and raw_b > 0:
            rec_item["bytes"] = raw_b
        if err_c:
            rec_item["error_code"] = err_c
        if err_m:
            rec_item["error_excerpt"] = _redact(err_m, guard)[:200]
        if a_cid in file_diff_by_cid:
            df = file_diff_by_cid[a_cid]
            if df.get("undo_snapshot"):
                rec_item["undo_snapshot"] = df["undo_snapshot"]
            rec_item["lines_changed"] = df.get("lines_changed", 0)
        if is_timed_out:
            rec_item["action_guidance"] = (
                "执行超时被终止，磁盘或子进程可能已产生部分副作用，请先核实目标状态再决定后续动作 "
                "(Execution timed out and was terminated; partial disk or subprocess side-effects may exist — verify target state before retrying)."
            )
        elif ok_bool:
            rec_item["action_guidance"] = (
                "Do NOT retry; operation already succeeded on worker (check undo_snapshot / read_file if needed)."
            )
        else:
            rec_item["action_guidance"] = (
                "Operation failed or was blocked on worker; fix parameters or root cause before retrying."
            )
        audit_end_by_cid[a_cid] = rec_item

    for afp in cand_audit_paths:
        for row_d in _read_audit_jsonl_tail(afp, max_bytes=128 * 1024):
            _ingest_audit_dict(row_d)

    if recent_audit_events:
        for ev_obj in recent_audit_events:
            if isinstance(ev_obj, Mapping):
                _ingest_audit_dict(ev_obj)
            elif hasattr(ev_obj, "call_id") and hasattr(ev_obj, "ok"):
                _ingest_audit_dict(
                    {
                        "event": "mcp_end",
                        "call_id": getattr(ev_obj, "call_id", ""),
                        "epoch": float(getattr(ev_obj, "ts", 0.0) or 0.0),
                        "caller": getattr(ev_obj, "caller", ""),
                        "tool": getattr(ev_obj, "tool", ""),
                        "resolved_tool": getattr(ev_obj, "resolved_tool", ""),
                        "base_name": getattr(ev_obj, "base_name", ""),
                        "ok": bool(getattr(ev_obj, "ok", False)),
                        "timed_out": bool(getattr(ev_obj, "timed_out", False)),
                        "status": (
                            "timeout"
                            if getattr(ev_obj, "timed_out", False)
                            else ("blocked" if getattr(ev_obj, "blocked_reason", "") else ("ok" if getattr(ev_obj, "ok", False) else "error"))
                        ),
                        "duration_ms": float(getattr(ev_obj, "duration_ms", 0.0) or 0.0),
                        "path": getattr(ev_obj, "target_path", ""),
                        "command": getattr(ev_obj, "command_preview", ""),
                        "exit_code": getattr(ev_obj, "exit_code", None),
                        "bytes": int(getattr(ev_obj, "bytes_count", 0) or 0),
                        "error_code": getattr(ev_obj, "error_code", ""),
                        "error": getattr(ev_obj, "error", ""),
                    }
                )

    combined_records: List[Dict[str, Any]] = []

    for cid, inf in inflight_by_cid.items():
        if cid in audit_end_by_cid:
            merged_end = dict(audit_end_by_cid.pop(cid))
            merged_end["telemetry_cleanup_lag"] = True
            combined_records.append(merged_end)
            continue
        st_at = float(inf["started_at"])
        hb_at = float(inf["heartbeat_at"] or st_at)
        age_sec = round(max(0.0, now - max(st_at, hb_at)), 2)
        elapsed_ms = round(max(0.0, (now - st_at) * 1000.0), 2)
        if st_at < boot_ep:
            rec_state = "ABORTED_BY_PROCESS_RESTART"
            guidance = "Worker process restarted mid-execution; inspect target file via read_file before re-applying."
        elif age_sec >= float(INFLIGHT_ZOMBIE_TTL_SEC):
            rec_state = "INFLIGHT_ZOMBIE_SUSPECT"
            guidance = "Call exceeded 900s heartbeat TTL without completion; check bg_command(job_id='list') and file sha256 before retrying."
        else:
            rec_state = "INFLIGHT_ACTIVE"
            guidance = "Do NOT retry; call is actively executing on this worker."
        combined_records.append(
            {
                "call_id": cid,
                "ts": _utc_iso(st_at) if st_at > 0 else "",
                "epoch": round(st_at, 3),
                "tool": inf["tool"],
                "base_name": inf["base_name"],
                "target_path_or_cmd": (inf["target_path"] or inf["args_summary"])[:240],
                "reconcile_state": rec_state,
                "elapsed_ms": elapsed_ms,
                "age_sec": age_sec,
                "started_before_proc_boot": bool(st_at < boot_ep),
                "action_guidance": guidance,
            }
        )

    for end_rec in audit_end_by_cid.values():
        combined_records.append(end_rec)

    combined_records.sort(
        key=lambda r: (
            1 if r.get("reconcile_state") in ("INFLIGHT_ACTIVE", "INFLIGHT_ZOMBIE_SUSPECT", "ABORTED_BY_PROCESS_RESTART") else 0,
            float(r.get("epoch") or 0.0),
        ),
        reverse=True,
    )
    sliced = combined_records[:eff_limit]

    if not sliced:
        latest_state = "NOT_REACHED_WORKER"
        top_guidance = (
            "No matching in-flight or completed call found on this worker; request did not reach worker execution and is safe to retry."
        )
    else:
        latest_state = str(sliced[0]["reconcile_state"])
        top_guidance = str(sliced[0].get("action_guidance") or "")

    return {
        "ok": True,
        "matched_by": matched_by,
        "queried_ids": sorted(match_ids),
        "proc_boot_epoch": round(boot_ep, 3),
        "observed_epoch": round(now, 3),
        "latest_state": latest_state,
        "action_guidance": top_guidance,
        "count": len(sliced),
        "calls": sliced,
    }


__all__ = [
    "ACTIVITY_TTL_SEC",
    "BOARD_VISIBILITY_MODES",
    "CARD_REFS_SLOT_KEY",
    "DEFAULT_BUSY_TIMEOUT_MS",
    "DEFAULT_PIGGYBACK_MAX_CHARS",
    "INFLIGHT_ZOMBIE_TTL_SEC",
    "INSTRUCTIONS_MODES",
    "MINDBOARD_INSTRUCTIONS_MODES",
    "MINDBOARD_ISOLATION_MODES",
    "MINDBOARD_MODES",
    "MINDBOARD_NEW_SESSION_PERMISSIONS",
    "MINDBOARD_PIGGYBACK_MODES",
    "MINDBOARD_SCHEMA_VERSION",
    "MINDBOARD_SCOPE_GUARDS",
    "MINDBOARD_SESSION_ID_POLICIES",
    "PAD_HISTORY_RING_CAP",
    "PAD_VISIBILITY_MODES",
    "PIGGYBACK_MODES",
    "PROC_BOOT_EPOCH",
    "RESUME_COOLDOWN_SEC",
    "RESUME_IDLE_GAP_SEC",
    "SCOPE_GUARD_MODES",
    "SESSION_ID_POLICIES",
    "SESSION_ISSUED_BY_MODES",
    "SESSION_LOCK_MODES",
    "SESSION_MAX_TIERS",
    "SessionPolicyError",
    "THINK_ACTIONS",
    "_session_row_to_full_dict",
    "_session_row_to_summary_dict",
    "attach_sideband_fields_to_result",
    "build_session_recovery_anchor",
    "collect_sideband_piggyback",
    "export_mindboard_snapshot",
    "extract_usable_caller_id",
    "get_mindboard_overview",
    "get_session_security_profile",
    "ingest_human_outbox",
    "mint_and_register_session",
    "mint_session_id",
    "normalize_session_id",
    "parse_bool_arg",
    "post_human_annotation",
    "reconcile_session_calls",
    "record_session_tool_activity",
    "record_tool_call_finish",
    "record_tool_call_start",
    "recover_session_state_explicit",
    "refresh_mindboard_views",
    "render_session_markdown",
    "render_snapshot_to_views_dir",
    "resolve_mindboard_db_path",
    "resolve_mindboard_dir",
    "run_blackboard",
    "run_blackboard_with_wait_async",
    "run_think",
    "safe_view_filename",
    "unlock_session_scope",
    "update_session_lock_policy",
]
