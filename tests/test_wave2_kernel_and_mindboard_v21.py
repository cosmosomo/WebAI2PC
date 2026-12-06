"""Wave 2 kernel hardening & Mindboard v2.1 ('推理本') negative-sample verification suite."""
# WAVE2_FINAL_V21_SUITE
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import inspect
import json
from pathlib import Path
import sqlite3
import time
from typing import Any

from starlette.testclient import TestClient

from cosmos_mcp.core import config as cfg_mod
from cosmos_mcp.core.config import LiveRuntimePolicy
from cosmos_mcp.core.contracts import AuditEvent
from cosmos_mcp.core.exec import batch_probe
from cosmos_mcp.core.fs import write_file
from cosmos_mcp.core.fs_tx import (
    _is_undo_base_within_scope,
    resolve_undo_dir,
    restore_from_trash,
    safe_trash_file,
    undo_last_edit,
)
from cosmos_mcp.core.guard import WorkspaceGuard
from cosmos_mcp.core.mindboard import (
    MINDBOARD_SCHEMA_VERSION,
    attach_sideband_fields_to_result,
    collect_sideband_piggyback,
    run_blackboard,
    run_blackboard_with_wait_async,
    run_think,
)
from cosmos_mcp.core.proc import DiskAuditSink
from cosmos_mcp.protocol.dispatcher import KernelDispatcher
from cosmos_mcp.protocol.skill_renderer import render_skill_markdown
from cosmos_mcp.protocol.tools import build_core_tools
from cosmos_mcp.protocol.transport import build_mindboard_instructions, create_protocol_app


def _make_policy(
    ws: Path,
    *,
    tier: str = "tier3_workspace_dev",
    restrict_to_workspace: bool = True,
    mindboard_mode: str = "collab",
) -> LiveRuntimePolicy:
    ws.mkdir(parents=True, exist_ok=True)
    mb_pol: dict[str, Any] = {
        "mode": mindboard_mode,
        "isolation": "per_workspace",
        "session_id_policy": "auto",
        "piggyback_mode": "all_tools",
        "instructions_mode": "on_demand",
    }
    return LiveRuntimePolicy(
        tier_key=tier,
        workspace=str(ws),
        workspace_roots=[str(ws)],
        state_root=ws / ".state_root",
        restrict_to_workspace=restrict_to_workspace,
        mindboard_policy=mb_pol,
    )


def _make_dispatcher(
    ws: Path,
    *,
    tier: str = "tier3_workspace_dev",
    restrict_to_workspace: bool = True,
    mindboard_mode: str = "collab",
    audit_sink: DiskAuditSink | None = None,
) -> KernelDispatcher:
    policy = _make_policy(
        ws,
        tier=tier,
        restrict_to_workspace=restrict_to_workspace,
        mindboard_mode=mindboard_mode,
    )
    dsig = inspect.signature(KernelDispatcher)
    dkw: dict[str, Any] = {}
    if "prefix" in dsig.parameters:
        dkw["prefix"] = "pc_"
    if "policy" in dsig.parameters:
        dkw["policy"] = policy
    if audit_sink is not None:
        if "audit_sink" in dsig.parameters:
            dkw["audit_sink"] = audit_sink
        elif "audit_callbacks" in dsig.parameters:
            dkw["audit_callbacks"] = [audit_sink]
    disp = KernelDispatcher(**dkw)
    if audit_sink is not None and "audit_sink" not in dkw and "audit_callbacks" not in dkw:
        if hasattr(disp, "register_audit_callback"):
            disp.register_audit_callback("disk_audit", audit_sink)
        elif hasattr(disp, "add_audit_callback"):
            disp.add_audit_callback(audit_sink)
    def _pol_snap() -> dict[str, Any]:
        return policy.snapshot() if hasattr(policy, "snapshot") else {"tier": policy.tier_key, "workspace": str(ws)}
    guard_obj = policy.guard if hasattr(policy, "guard") and policy.guard is not None else WorkspaceGuard(policy.workspace_roots, tier=policy.tier_key, restrict_to_workspace=policy.restrict_to_workspace)
    from cosmos_mcp.core.proc import ProcessManager
    proc_mgr = ProcessManager(guard=guard_obj, state_root=ws)
    specs, hooks = build_core_tools(guard=guard_obj, proc_mgr=proc_mgr, policy_getter=_pol_snap, policy=policy)
    if hasattr(disp, "register_tools"):
        disp.register_tools(specs)
    elif hasattr(disp, "register_many"):
        disp.register_many(specs)
    else:
        for sp in specs:
            disp.register(sp)
    for hk in hooks:
        if hasattr(disp, "add_execution_hook"):
            disp.add_execution_hook(hk)
    return disp


def test_l4_explicit_workspace_fence_blocks_outside_escape(tmp_path: Path) -> None:
    """Item 1: Explicit restrict_to_workspace=True must NOT be cleared under L4 tier4_full_power."""
    ws = tmp_path / "ws_fenced"
    outside = tmp_path / "outside_secret"
    ws.mkdir()
    outside.mkdir()
    secret_file = outside / "outside_note.txt"
    secret_file.write_text("do-not-read", encoding="utf-8")

    fenced_guard = WorkspaceGuard([ws], tier="L4", restrict_to_workspace=True)
    assert fenced_guard.restrict_to_workspace is True
    assert fenced_guard.check_path_access(str(secret_file), mode="read") is not None
    assert fenced_guard.check_path_access(str(outside / "pwned.txt"), mode="write") is not None

    fenced_pol = _make_policy(ws, tier="tier4_full_power", restrict_to_workspace=True)
    pol_guard = fenced_pol.guard if hasattr(fenced_pol, "guard") else fenced_pol.build_guard()  # type: ignore[attr-defined]
    assert pol_guard.restrict_to_workspace is True
    assert pol_guard.check_path_access(str(secret_file), mode="read") is not None

    unfenced_guard = WorkspaceGuard([ws], tier="L4", restrict_to_workspace=False)
    assert unfenced_guard.restrict_to_workspace is False
    assert unfenced_guard.check_path_access(str(secret_file), mode="read") is None


def test_trash_and_undo_scope_clamping_blocks_outside_escape(tmp_path: Path) -> None:
    """Item 2: Undo/trash bases outside workspace are rejected when guard restricts to workspace."""
    ws = tmp_path / "ws_main"
    outside = tmp_path / "outside_area"
    ws.mkdir()
    outside.mkdir()

    guard = WorkspaceGuard([ws], tier="L3", restrict_to_workspace=True)
    outside_undo = outside / ".undo_history"
    outside_undo.mkdir()
    assert _is_undo_base_within_scope(outside_undo, guard.workspace_roots) is False
    assert _is_undo_base_within_scope(ws / ".undo_history", guard.workspace_roots) is True

    clamped = resolve_undo_dir(outside / "file.txt", guard=guard)
    assert clamped != outside_undo
    assert not str(clamped).startswith(str(outside))

    outside_target = outside / "victim.txt"
    outside_target.write_text("v1", encoding="utf-8")
    unfenced_guard = WorkspaceGuard([outside], tier="L4", restrict_to_workspace=False)
    w_res = write_file(
        outside_target,
        "v2",
        overwrite_unread=True,
        guard=unfenced_guard,
    )
    assert w_res["ok"] is True
    assert outside_target.read_text(encoding="utf-8") == "v2"

    u_explicit = undo_last_edit(outside_target, workspace_roots=[ws], guard=guard, undo_dir=outside_undo)
    assert u_explicit["ok"] is False
    u_implicit = undo_last_edit("", workspace_roots=[ws], guard=guard, undo_dir=outside_undo)
    assert u_implicit["ok"] is False
    assert outside_target.read_text(encoding="utf-8") == "v2"

    trash_victim = outside / "trash_me.txt"
    trash_victim.write_text("secret-trash", encoding="utf-8")
    tr_entry = safe_trash_file(trash_victim, undo_dir=outside_undo, guard=unfenced_guard)
    assert tr_entry["ok"] is True
    res_restore = restore_from_trash(
        trash_id=tr_entry["trash_id"],
        workspace_roots=[ws],
        guard=guard,
        undo_dir=outside_undo,
    )
    assert res_restore["ok"] is False
    assert not trash_victim.exists()


def test_nonzero_exit_decoupled_from_is_error_and_l3_guardrail_flagged(tmp_path: Path) -> None:
    """Item 3: Normal positive exit codes keep isError=False; L3 guardrail blocks set blocked_by_guardrail=True & isError=True."""
    ws = tmp_path / "ws_exec"
    outside = tmp_path / "outside_exec"
    outside.mkdir(parents=True, exist_ok=True)
    escape_file = (outside / "l3_escape.txt").as_posix()
    disp = _make_dispatcher(ws, tier="tier3_workspace_dev", restrict_to_workspace=True, mindboard_mode="off")

    nz_res, nz_err = asyncio.run(
        disp.call_tool_raw(
            "pc_run_python",
            {"code": "import sys; print('check_failed_cleanly'); sys.exit(1)", "cwd": str(ws)},
        )
    )
    assert nz_err is False
    assert nz_res["ok"] is False
    assert nz_res["exit_code"] == 1
    assert "check_failed_cleanly" in nz_res["stdout"]

    blk_res, blk_err = asyncio.run(
        disp.call_tool_raw(
            "pc_run_python",
            {
                "code": f"open({escape_file!r}, 'w', encoding='utf-8').write('escape')\n",
                "cwd": str(ws),
            },
        )
    )
    assert blk_err is True
    assert blk_res["ok"] is False
    assert blk_res.get("blocked_by_guardrail") is True
    assert blk_res.get("fault_kind") in ("sandbox_denied", "policy_blocked")
    assert blk_res.get("retryable") is False
    assert not (outside / "l3_escape.txt").exists()


def test_batch_probe_allows_inspect_dataclasses_blocks_frame_escape_and_tears_down_cleanly(tmp_path: Path) -> None:
    """Item 4: batch_probe permits inspect.signature & dataclasses, blocks currentframe/_getframe, and formats tracebacks cleanly."""
    ws = tmp_path / "ws_probe"
    ws.mkdir()
    guard = WorkspaceGuard([ws], tier="L1", restrict_to_workspace=True)

    ok_probe = batch_probe(
        python_code=(
            "import dataclasses, inspect\n"
            "@dataclasses.dataclass\n"
            "class Sample:\n"
            "    x: int = 7\n"
            "def fn(a: int, b: str = 'ok') -> str:\n"
            "    return b\n"
            "RESULT = {'sig': str(inspect.signature(fn)), 'val': Sample().x}\n"
        ),
        project_path=ws,
        guard=guard,
    )
    assert ok_probe["ok"] is True
    assert ok_probe["result"]["val"] == 7
    assert "a: int" in ok_probe["result"]["sig"]

    frame_blk = batch_probe(
        python_code="import inspect\nf = inspect.currentframe()\nRESULT = str(f)\n",
        project_path=ws,
        guard=guard,
    )
    assert frame_blk["ok"] is False
    assert "COSMOS BATCH PROBE" in (frame_blk.get("stderr") or frame_blk.get("error") or "")

    getframe_blk = batch_probe(
        python_code="import sys\nf = sys._getframe(0)\nRESULT = str(f)\n",
        project_path=ws,
        guard=guard,
    )
    assert getframe_blk["ok"] is False
    assert "COSMOS BATCH PROBE" in (getframe_blk.get("stderr") or getframe_blk.get("error") or "")

    boom = batch_probe(
        python_code="raise ValueError('intentional_probe_value_error')\n",
        project_path=ws,
        guard=guard,
    )
    assert boom["ok"] is False
    combined_err = (boom.get("stderr") or "") + "\n" + (boom.get("error") or "")
    assert "intentional_probe_value_error" in combined_err
    assert "PermissionError" not in combined_err


def test_disk_audit_sink_rotation_and_healthz_runtime_truth_fields(tmp_path: Path) -> None:
    """Item 5: DiskAuditSink rotates & separates error_ledger.jsonl, and /healthz + get_status expose runtime truth fields."""
    ws = tmp_path / "ws_audit"
    audit_dir = tmp_path / "audit_logs"
    err_ledger = audit_dir / "error_ledger.jsonl"
    sink = DiskAuditSink(audit_dir / "audit.jsonl", error_ledger_path=err_ledger, max_bytes=1200)

    for idx in range(12):
        sink(
            AuditEvent(
                call_id=f"c-{idx}",
                ts=time.time(),
                caller="s-test",
                tool="pc_read_file",
                resolved_tool="pc_read_file",
                base_name="read_file",
                safety_band="READONLY",
                tier="tier3_workspace_dev",
                ok=(idx % 4 != 0),
                duration_ms=2.5,
                error="" if (idx % 4 != 0) else "simulated failure",
                error_code="" if (idx % 4 != 0) else "ERR_NOT_FOUND",
                fault_kind="" if (idx % 4 != 0) else "caller_input",
                retryable=None if (idx % 4 != 0) else True,
            )
        )

    st = sink.status_snapshot()
    assert st["active"] is True
    assert st["write_ok_count"] == 12
    assert (audit_dir / "audit.jsonl").is_file()
    assert (audit_dir / "audit.jsonl.1").is_file()
    assert err_ledger.is_file()
    err_lines = [json.loads(ln) for ln in err_ledger.read_text(encoding="utf-8").splitlines() if ln.strip()]
    err_rot = audit_dir / "error_ledger.jsonl.1"
    if err_rot.is_file():
        err_lines.extend(json.loads(ln) for ln in err_rot.read_text(encoding="utf-8").splitlines() if ln.strip())
    assert len(err_lines) == 3
    assert all(row["severity"] == "ERROR" and row["fault_kind"] == "caller_input" for row in err_lines)

    disp = _make_dispatcher(ws, audit_sink=sink, mindboard_mode="off")
    status_res, status_err = asyncio.run(disp.call_tool_raw("pc_get_status", {}))
    assert status_err is False
    assert "code_fingerprint" in status_res
    assert "git_sha" in status_res

    app_ext = create_protocol_app(disp, policy=disp.policy)
    with TestClient(app_ext, base_url="http://127.0.0.1:8096", client=("203.0.113.5", 54321)) as ext_client:
        ext_resp = ext_client.get("/healthz")
        assert ext_resp.status_code == 200
        assert ext_resp.json() == {"status": "ok"}
    app = create_protocol_app(disp, policy=disp.policy)
    with TestClient(app, base_url="http://127.0.0.1:8096", client=("127.0.0.1", 54321)) as client:
        resp = client.get("/healthz")
        assert resp.status_code == 200
        body = resp.json()
        assert body.get("status") == "ok" or body.get("ok") is True
        assert "code_fingerprint" in body
        assert "git_sha" in body
        assert body["source_mode"] in ("direct_repo", "portable_app_src", "bundled_wheel", "site_packages")
        assert "audit_status" in body


def test_mindboard_v21_legacy_migration_dual_cursors_acl_cas_signoff_and_reasoning_pads(tmp_path: Path) -> None:
    """Item 6: Mindboard v2.1 migration, dual cursors, orthogonal public/direct ACL, private pad ACL, CAS signoff, async wait, and '推理本' contract."""
    db_path = tmp_path / "mb_v21" / "mindboard.sqlite3"
    db_path.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE sessions (
            session_id TEXT PRIMARY KEY,
            title TEXT NOT NULL DEFAULT '',
            initial_scope TEXT NOT NULL DEFAULT '',
            current_scope TEXT NOT NULL DEFAULT '',
            scope_locked INTEGER NOT NULL DEFAULT 0,
            scope_unlocked INTEGER NOT NULL DEFAULT 0,
            scope_history_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'active',
            retention TEXT NOT NULL DEFAULT 'working',
            thought TEXT NOT NULL DEFAULT '',
            associations TEXT NOT NULL DEFAULT '',
            assumptions TEXT NOT NULL DEFAULT '',
            open_questions_json TEXT NOT NULL DEFAULT '[]',
            reader_prediction TEXT NOT NULL DEFAULT '',
            skeleton TEXT NOT NULL DEFAULT '',
            extra_slots_json TEXT NOT NULL DEFAULT '{}',
            refs_json TEXT NOT NULL DEFAULT '[]',
            rev INTEGER NOT NULL DEFAULT 1,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );
        CREATE TABLE board_messages (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            from_id TEXT NOT NULL,
            to_ids_json TEXT NOT NULL DEFAULT '[]',
            kind TEXT NOT NULL DEFAULT 'note',
            content TEXT NOT NULL,
            refs_json TEXT NOT NULL DEFAULT '[]',
            reader_prediction TEXT NOT NULL DEFAULT '',
            reply_to_seq INTEGER,
            source_trust TEXT NOT NULL DEFAULT 'trusted',
            created_at REAL NOT NULL
        );
        CREATE TABLE delivery_cursors (
            session_id TEXT PRIMARY KEY,
            last_dm_seq INTEGER NOT NULL DEFAULT 0,
            last_public_seq INTEGER NOT NULL DEFAULT 0,
            recent_tools_json TEXT NOT NULL DEFAULT '[]',
            peer_snapshot_sent INTEGER NOT NULL DEFAULT 0,
            last_seen_at REAL NOT NULL DEFAULT 0
        );
        """
    )
    now = time.time()
    conn.execute(
        "INSERT INTO sessions (session_id, title, initial_scope, current_scope, thought, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?);",
        ("s-legacy", "Legacy Lead", "src/core", "src/core", "verified invariant", now, now),
    )
    conn.execute(
        "INSERT INTO board_messages (from_id, to_ids_json, kind, content, created_at) VALUES (?, '[]', 'note', 'old public post', ?);",
        ("s-legacy", now),
    )
    conn.commit()
    conn.close()

    ov0 = run_blackboard(action="inspect_board", session_id="s-alice", db_path=db_path)
    assert ov0["ok"] is True
    assert MINDBOARD_SCHEMA_VERSION == 2

    t1 = run_think(
        session_id="s-alice",
        action="write",
        pad="接口契约",
        content="line1: token single-use\nline2: ipv6 loopback csp\n",
        card="Alice · OAuth & Kernel Lead",
        activity="auditing:oauth",
        db_path=db_path,
    )
    assert t1["ok"] is True
    assert t1["pad_rev"] == 1

    t2 = run_think(
        session_id="s-alice",
        action="append",
        pad="接口契约",
        content="line3: wal busy_timeout",
        db_path=db_path,
    )
    assert t2["ok"] is True
    assert t2["pad_rev"] == 2

    diff_read = run_think(
        session_id="s-bob",
        action="read",
        target_id="s-alice",
        pad="接口契约",
        diff_from_rev=1,
        db_path=db_path,
    )
    assert diff_read["ok"] is True
    assert diff_read["pad_rev"] == 2
    assert "+line3: wal busy_timeout" in diff_read["unified_diff"]

    p_sec = run_think(
        session_id="s-alice",
        action="write",
        pad="内部推演",
        visibility="private",
        content="private hypothesis check",
        db_path=db_path,
    )
    assert p_sec["ok"] is True

    peer_list = run_think(session_id="s-eve", action="list", target_id="s-alice", db_path=db_path)
    assert "接口契约" in peer_list["pads_index"]
    assert "内部推演" not in peer_list["pads_index"]

    peer_priv_blk = run_think(
        session_id="s-eve",
        action="read",
        target_id="s-alice",
        pad="内部推演",
        db_path=db_path,
    )
    assert peer_priv_blk["ok"] is False
    assert peer_priv_blk["error_code"] == "ERR_PAD_PRIVATE"

    owner_priv_ok = run_think(session_id="s-alice", action="read", pad="内部推演", db_path=db_path)
    assert owner_priv_ok["ok"] is True
    assert "内部推演" in owner_priv_ok["pads"]

    dm_post = run_blackboard(
        action="post_board",
        session_id="s-bob",
        to_ids=["s-alice"],
        visibility="direct",
        kind="finding",
        content="secret direct contract note for alice",
        db_path=db_path,
    )
    assert dm_post["ok"] is True
    assert dm_post["visibility"] == "direct"

    eve_board = run_blackboard(action="inspect_board", session_id="s-eve", db_path=db_path)
    eve_msgs = eve_board.get("public_posts") or eve_board.get("messages") or []
    assert all("secret direct contract note" not in m["content"] for m in eve_msgs)
    assert all("secret direct contract note" not in m["content"] for m in eve_board.get("direct_messages", []))
    eve_insp = run_blackboard(action="inspect_session", session_id="s-eve", target_id="s-bob", include_posts=True, db_path=db_path)
    assert all("secret direct contract note" not in m["content"] for m in (eve_insp.get("posts") or eve_insp.get("recent_posts") or []))

    pb_on_think = collect_sideband_piggyback(
        db_path=db_path,
        session_id="s-alice",
        tool_name="pc_think",
        tool_base_name="think",
    )
    assert "_incoming_messages" not in pb_on_think

    pb_on_read = collect_sideband_piggyback(
        db_path=db_path,
        session_id="s-alice",
        tool_name="pc_read_file",
        tool_base_name="read_file",
    )
    assert "_peer_inbox_alert" in pb_on_read
    assert any("secret direct contract note" in m["content"] for m in pb_on_read["_incoming_messages"])
    merged_out = attach_sideband_fields_to_result({"ok": True, "content": "file body"}, pb_on_read)
    assert list(merged_out.keys())[0] == "_peer_inbox_alert"

    def _post_idx(i: int) -> int:
        r = run_blackboard(
            action="post_board",
            session_id=f"s-w{i % 3}",
            visibility="public",
            content=f"concurrent-pub-{i}",
            db_path=db_path,
        )
        assert r["ok"] is True
        return int(r["seq"])

    with ThreadPoolExecutor(max_workers=4) as pool:
        seqs = list(pool.map(_post_idx, range(8)))
    assert len(set(seqs)) == 8

    min_s, max_s = min(seqs), max(seqs)
    inc_page = run_blackboard(action="inspect_board", session_id="s-alice", since_seq=min_s, limit=50, db_path=db_path)
    inc_posts = inc_page.get("public_posts") or inc_page.get("messages") or []
    inc_seqs = [m["seq"] for m in inc_posts]
    assert inc_seqs == sorted(inc_seqs)
    assert all(s > min_s for s in inc_seqs)

    back_page = run_blackboard(action="inspect_board", session_id="s-alice", before_seq=max_s, limit=5, db_path=db_path)
    back_posts = back_page.get("public_posts") or back_page.get("messages") or []
    assert all(m["seq"] < max_s for m in back_posts)

    no_tgt = run_blackboard(action="post_board", session_id="s-bob", kind="signoff", content="lgtm", db_path=db_path)
    assert no_tgt["ok"] is False
    assert no_tgt["error_code"] == "ERR_SIGNOFF_TARGET_REQUIRED"

    stale_rev = run_blackboard(
        action="post_board",
        session_id="s-bob",
        kind="signoff",
        signoff_target=dict(session_id="s-alice", pad="接口契约", rev=1),
        content="signing stale rev 1",
        db_path=db_path,
    )
    assert stale_rev["ok"] is False
    assert stale_rev["error_code"] == "ERR_SIGNOFF_REV_MISMATCH"

    chal = run_blackboard(
        action="post_board",
        session_id="s-eve",
        to_ids=["s-alice"],
        visibility="public",
        kind="challenge",
        content="what if cookie is replayed?",
        db_path=db_path,
    )
    assert chal["ok"] is True
    chal_seq = int(chal["seq"])

    unacked = run_blackboard(
        action="post_board",
        session_id="s-bob",
        kind="signoff",
        signoff_target=dict(session_id="s-alice", pad="接口契约", rev=2),
        content="try signoff before resolving challenge",
        db_path=db_path,
    )
    assert unacked["ok"] is False
    assert unacked["error_code"] == "ERR_UNRESOLVED_CHALLENGE"

    valid_signoff = run_blackboard(
        action="post_board",
        session_id="s-bob",
        kind="signoff",
        signoff_target=dict(session_id="s-alice", pad="接口契约", rev=2),
        ack_challenges=[chal_seq],
        content="verified rev 2 and reviewed challenge",
        db_path=db_path,
    )
    assert valid_signoff["ok"] is True
    assert valid_signoff["kind"] == "signoff"

    async def _exercise_async_wait() -> float:
        run_blackboard(action="inspect_board", session_id="s-alice", db_path=db_path)
        cur_max = int(valid_signoff["seq"])

        async def _delayed_poster() -> None:
            await asyncio.sleep(0.08)
            run_blackboard(
                action="post_board",
                session_id="s-bob",
                visibility="public",
                content="wakeup-signal",
                db_path=db_path,
            )

        t0 = time.perf_counter()
        poster_task = asyncio.create_task(_delayed_poster())
        waited = await run_blackboard_with_wait_async(
            action="inspect_board",
            session_id="s-alice",
            since_seq=cur_max,
            wait_seconds=3.0,
            db_path=db_path,
        )
        await poster_task
        elapsed = time.perf_counter() - t0
        assert waited["ok"] is True
        waited_posts = waited.get("public_posts") or waited.get("messages") or []
        assert any(m["content"] == "wakeup-signal" for m in waited_posts)
        return elapsed

    elapsed_wait = asyncio.run(_exercise_async_wait())
    assert elapsed_wait < 1.5

    disp = _make_dispatcher(tmp_path / "ws_skill_doc", mindboard_mode="collab")
    disp.policy.apply_direct(mindboard_policy={"mode": "collab", "instructions_mode": "proactive", "session_id_policy": "auto"})
    instr_collab = build_mindboard_instructions(disp, disp.policy)
    assert "推理本" in instr_collab
    assert "草稿本" not in instr_collab

    skill_zh = render_skill_markdown(disp, disp.policy, lang="zh")
    assert "推理本" in skill_zh
    assert "草稿本" not in skill_zh
