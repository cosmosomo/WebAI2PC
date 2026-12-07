from __future__ import annotations

import asyncio
import json
from pathlib import Path
import time
import zipfile

from cosmos_mcp.core import exec as exec_ops
from cosmos_mcp.core import fs as file_ops
from cosmos_mcp.core.config import LiveRuntimePolicy
from cosmos_mcp.core.contracts import DEFAULT_PROPERTY_DESCRIPTIONS, SafetyBand, ToolSpec
from cosmos_mcp.core.guard import WorkspaceGuard
from cosmos_mcp.core.mindboard import (
    INFLIGHT_ZOMBIE_TTL_SEC,
    RESUME_COOLDOWN_SEC,
    RESUME_IDLE_GAP_SEC,
    collect_sideband_piggyback,
    reconcile_session_calls,
    record_tool_call_start,
    recover_session_state_explicit,
    resolve_mindboard_db_path,
    run_blackboard,
    run_think,
    update_session_lock_policy,
)
from cosmos_mcp.core.multimodal import MAX_SINGLE_READ_CHARS
from cosmos_mcp.core.ooxml_kit import (
    MAX_OFFICE_ZIP_INFLATE_RATIO,
    MAX_OFFICE_ZIP_SUSPICIOUS_RATIO_MIN_BYTES,
)
from cosmos_mcp.core.proc import DiskAuditSink, ProcessManager
from cosmos_mcp.protocol.dispatcher import FAULT_KINDS, KernelDispatcher, classify_tool_fault
from cosmos_mcp.protocol.skill_renderer import build_tool_description, render_skill_markdown
from cosmos_mcp.protocol.tools import build_core_tools
from cosmos_mcp.protocol.transport import build_mindboard_instructions


def _make_minimal_docx(target: Path, paragraphs: list[str]) -> None:
    body_xml = "".join(
        f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>"
        for p in paragraphs
    )
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body_xml}</w:body></w:document>"
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="word/document.xml"/>'
        "</Relationships>"
    )
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels_xml)
        zf.writestr("word/document.xml", doc_xml)


def _make_dispatcher(
    ws_dir: Path,
    st_dir: Path,
    *,
    prefix: str = "pc",
    mindboard_mode: str = "collab",
    audit_path: Path | None = None,
) -> tuple[KernelDispatcher, WorkspaceGuard]:
    ws_dir.mkdir(parents=True, exist_ok=True)
    st_dir.mkdir(parents=True, exist_ok=True)
    pol = LiveRuntimePolicy(
        tier_key="tier4_full_power",
        workspace=str(ws_dir),
        workspace_roots=[str(ws_dir)],
        state_root=st_dir,
        restrict_to_workspace=True,
        tool_prefix=prefix,
        mindboard_policy={
            "mode": mindboard_mode,
            "isolation": "per_workspace",
            "session_id_policy": "auto",
            "instructions_mode": "proactive",
            "piggyback_mode": "all_tools",
        },
    )
    guard = pol.guard if (hasattr(pol, "guard") and pol.guard is not None) else WorkspaceGuard(
        workspace_roots=[ws_dir],
        state_root=st_dir,
        tier="L4",
        tool_prefix=prefix,
        policy=pol,
    )
    pm = ProcessManager(guard=guard, state_root=st_dir)

    def _pol_snap() -> dict:
        snap = {
            "tier": pol.tier_key,
            "workspace": str(ws_dir),
            "state_root": str(st_dir),
            "mindboard_policy": dict(pol.mindboard_policy),
        }
        if audit_path is not None:
            snap["audit_sink_path"] = str(audit_path)
        return snap

    specs, hooks = build_core_tools(
        guard=guard,
        proc_mgr=pm,
        policy=pol,
        policy_getter=_pol_snap,
    )
    disp = KernelDispatcher(pol)
    disp.register_tools(specs)
    for hk in hooks:
        disp.add_execution_hook(hk)
    if audit_path is not None:
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        disp.attach_disk_audit_sink(DiskAuditSink(audit_path))
    return disp, guard


def test_batch_probe_py312_namedtuple_difflib_allowed_while_getframe_and_writes_blocked(tmp_path: Path) -> None:
    ws = tmp_path / "ws_probe"
    st = tmp_path / "st_probe"
    disp, guard = _make_dispatcher(ws, st)

    ok_res = exec_ops.batch_probe(
        project_path=str(ws),
        python_code=(
            "import collections, difflib\n"
            "Pt = collections.namedtuple('Pt', ['x', 'y'])\n"
            "p = Pt(3, 4)\n"
            "diff = list(difflib.unified_diff(['a\\n'], ['b\\n']))\n"
            "RESULT = {'sum': p.x + p.y, 'diff_len': len(diff)}\n"
        ),
        guard=guard,
    )
    assert ok_res["ok"] is True
    assert ok_res["result"] == {"sum": 7, "diff_len": 5}

    blocked_frame, is_err_frame = asyncio.run(
        disp.call_tool_raw(
            "pc_batch_probe",
            {"python_code": "import sys\nRESULT = str(sys._getframe(0))\n", "caller": "s-probe"},
        )
    )
    assert is_err_frame is True
    assert blocked_frame["ok"] is False
    assert blocked_frame["fault_kind"] == "sandbox_denied"
    assert blocked_frame["retryable"] is False

    blocked_cur_frames = exec_ops.batch_probe(
        project_path=str(ws),
        python_code="import sys\nRESULT = len(sys._current_frames())\n",
        guard=guard,
    )
    assert blocked_cur_frames["ok"] is False
    assert "sys._current_frames" in (blocked_cur_frames.get("error", "") + blocked_cur_frames.get("stderr", ""))

    blocked_write, is_err_write = asyncio.run(
        disp.call_tool_raw(
            "pc_batch_probe",
            {
                "python_code": f"open({str(ws / 'escape.txt')!r}, 'w').write('nope')\n",
                "caller": "s-probe",
            },
        )
    )
    assert is_err_write is True
    assert blocked_write["ok"] is False
    assert blocked_write["fault_kind"] == "sandbox_denied"
    assert not (ws / "escape.txt").exists()


def test_ooxml_zip_bomb_tightened_2mib_250_ratio_blocks_3mb_single_part_bomb(tmp_path: Path) -> None:
    assert MAX_OFFICE_ZIP_SUSPICIOUS_RATIO_MIN_BYTES == 2 * 1024 * 1024
    assert MAX_OFFICE_ZIP_INFLATE_RATIO == 250

    ws = tmp_path / "ws_ooxml"
    st = tmp_path / "st_ooxml"
    ws.mkdir(parents=True, exist_ok=True)
    guard = WorkspaceGuard(workspace_roots=[ws], state_root=st, tier="L4")

    normal_docx = ws / "normal.docx"
    _make_minimal_docx(normal_docx, ["Hello Office Kernel", "Safe paragraph two"])
    res_ok = file_ops.read_file(str(normal_docx), guard=guard)
    assert res_ok["ok"] is True
    assert "Hello Office Kernel" in res_ok["content"]

    # 3.14 MiB uncompressed repeated payload -> >250:1 deflate ratio (previously under 5 MiB floor)
    bomb_docx = ws / "single_part_3m_bomb.docx"
    _make_minimal_docx(bomb_docx, ["A" * (3_300_000)])
    assert bomb_docx.stat().st_size < 20_000
    res_bomb = file_ops.read_file(str(bomb_docx), guard=guard)
    assert res_bomb["ok"] is False
    assert res_bomb["error_code"] == "ERR_OFFICE_ZIP_BOMB"


def test_read_file_enforces_200k_char_budget_across_text_streaming_oversized_and_office(tmp_path: Path) -> None:
    assert MAX_SINGLE_READ_CHARS == 200_000
    ws = tmp_path / "ws_read"
    st = tmp_path / "st_read"
    ws.mkdir(parents=True, exist_ok=True)
    guard = WorkspaceGuard(workspace_roots=[ws], state_root=st, tier="L4")

    # 1) Multi-line <= 2 MiB file exceeding 200,000 chars
    multiline_p = ws / "multi_400k.txt"
    multiline_p.write_text(("L" * 199 + "\n") * 2200, encoding="utf-8")
    r_multi = file_ops.read_file(str(multiline_p), start_line=1, max_lines=4000, guard=guard)
    assert r_multi["ok"] is True
    assert r_multi["truncated"] is True
    assert r_multi["truncated_by"] == "char_budget"
    assert len(r_multi["content"]) <= MAX_SINGLE_READ_CHARS
    assert r_multi["next_start_line"] > 1

    # 2) Single giant 320k-char line (<= 2 MiB)
    single_320k = ws / "single_320k.txt"
    single_320k.write_text("S" * 320_000, encoding="utf-8")
    r_single = file_ops.read_file(str(single_320k), start_line=1, max_lines=10, guard=guard)
    assert r_single["ok"] is True
    assert r_single["truncated"] is True
    assert r_single["truncated_by"] == "char_budget"
    assert len(r_single["content"]) <= MAX_SINGLE_READ_CHARS + 64

    # 3) > 2.4 MiB single line hitting streaming max_slice_bytes fallback
    giant_line = ws / "giant_2_4m.log"
    giant_line.write_text("G" * (2_500_000), encoding="utf-8")
    r_giant = file_ops.read_file(str(giant_line), start_line=1, max_lines=5, guard=guard)
    assert r_giant["ok"] is True
    assert r_giant["truncated"] is True
    assert r_giant["truncated_by"] == "char_budget"
    assert len(r_giant["content"]) <= MAX_SINGLE_READ_CHARS + 64

    # 4) > 2 MiB streaming multi-line + negative tail exceeding 200k chars
    stream_multi = ws / "stream_2_6m.txt"
    stream_multi.write_text(("M" * 499 + "\n") * 5500, encoding="utf-8")
    r_stream = file_ops.read_file(str(stream_multi), start_line=1, max_lines=1000, guard=guard)
    assert r_stream["ok"] is True
    assert r_stream["truncated"] is True
    assert r_stream["truncated_by"] == "char_budget"
    assert len(r_stream["content"]) <= MAX_SINGLE_READ_CHARS

    r_tail = file_ops.read_file(str(stream_multi), start_line=-1000, max_lines=1000, guard=guard)
    assert r_tail["ok"] is True
    assert r_tail["truncated"] is True
    assert r_tail["truncated_by"] == "char_budget"
    assert len(r_tail["content"]) <= MAX_SINGLE_READ_CHARS

    # 5) Large .docx with > 200,000 chars across distinct paragraphs (low compression ratio via pseudo-unique lines)
    large_docx = ws / "large_doc.docx"
    paras = [f"Row-{i:05d}-" + "".join(chr(65 + ((i * 7 + k * 13) % 26)) for k in range(180)) for i in range(1400)]
    _make_minimal_docx(large_docx, paras)
    r_docx = file_ops.read_file(str(large_docx), max_lines=4000, guard=guard)
    assert r_docx["ok"] is True
    assert r_docx["truncated"] is True
    assert r_docx["truncated_by"] == "char_budget"
    assert len(r_docx["content"]) <= MAX_SINGLE_READ_CHARS


def test_dispatcher_outcome_unknown_on_mutating_timeout_and_skill_renderer_clause_preservation(tmp_path: Path) -> None:
    assert "outcome_unknown" in FAULT_KINDS

    ws = tmp_path / "ws_disp"
    st = tmp_path / "st_disp"
    disp, guard = _make_dispatcher(ws, st)

    async def _mutating_timeout(**_kw):
        return {"ok": False, "timed_out": True, "error": "Subprocess timed out after 10s"}

    async def _readonly_timeout(**_kw):
        return {"ok": False, "timed_out": True, "error": "Readonly probe timed out"}

    mut_spec = ToolSpec(
        base_name="custom_mut",
        handler=_mutating_timeout,
        safety_band=SafetyBand.WORKSPACE_WRITE,
        title="Custom Mutating Tool",
        description="Mutating tool.",
        input_schema={"type": "object", "properties": {}},
    )
    ro_spec = ToolSpec(
        base_name="custom_ro",
        handler=_readonly_timeout,
        safety_band=SafetyBand.READONLY,
        title="Custom Readonly Tool",
        description=(
            "Readonly diagnostic inspection tool across deep multi-module symbol hierarchies, cross-file references, "
            "and historical snapshot comparisons via `pc_browser_use` with deterministic window pagination and strict "
            "schema checks; never mutate workspace state (ERR_PAD_REV_CONFLICT on mismatch)."
        ),
        input_schema={"type": "object", "properties": {}},
    )
    disp.register_tool(mut_spec)
    disp.register_tool(ro_spec)
    disp.policy.apply_direct(enabled_tools=["custom_ro"], prompt_profile="minimal")

    fk_mut, retry_mut = classify_tool_fault({"ok": False, "timed_out": True, "error": "timed out"}, spec=mut_spec)
    assert (fk_mut, retry_mut) == ("outcome_unknown", False)

    fk_ro, retry_ro = classify_tool_fault({"ok": False, "timed_out": True, "error": "timed out"}, spec=ro_spec)
    assert (fk_ro, retry_ro) == ("internal_error", True)

    res_mut, is_err_mut = asyncio.run(disp.call_tool_raw("pc_custom_mut", {"caller": "s-timeout"}))
    assert is_err_mut is True
    assert res_mut["fault_kind"] == "outcome_unknown"
    assert res_mut["retryable"] is False
    assert "pc_get_status(reconcile_limit=5" in res_mut["reconcile_hint"]

    res_ro, is_err_ro = asyncio.run(disp.call_tool_raw("pc_custom_ro", {"caller": "s-timeout"}))
    assert is_err_ro is True
    assert res_ro["fault_kind"] == "internal_error"
    assert res_ro["retryable"] is True
    assert "reconcile_hint" not in res_ro

    # Skill renderer preserves trailing judgement clauses & strips unmounted tool mentions
    rendered_ro_desc = build_tool_description(ro_spec, disp.active_tool_specs(), disp.policy)
    assert len(rendered_ro_desc) <= 240
    assert "(ERR_PAD_REV_CONFLICT on mismatch)" in rendered_ro_desc
    assert "pc_browser_use" not in rendered_ro_desc

    md_en = render_skill_markdown(disp, disp.policy, lang="en")
    md_zh = render_skill_markdown(disp, disp.policy, lang="zh")
    assert "never stating unverified guesses as established facts" in md_en.lower()
    assert "reconcile_limit" in md_en
    assert "recover_session" in md_en
    assert "expected_pad_rev" in DEFAULT_PROPERTY_DESCRIPTIONS["think"]
    assert "recover_session" in DEFAULT_PROPERTY_DESCRIPTIONS["get_status"]
    assert "reconcile_limit" in DEFAULT_PROPERTY_DESCRIPTIONS["get_status"]

    mb_instr = build_mindboard_instructions(disp, disp.policy)
    assert "expected_pad_rev" in mb_instr
    assert "file:line" in mb_instr
    assert "推理本" in md_zh


def test_think_expected_pad_rev_cas_and_strict_private_pad_refs_zero_leak(tmp_path: Path) -> None:
    ws = tmp_path / "ws_mb"
    st = tmp_path / "st_mb"
    disp, guard = _make_dispatcher(ws, st)
    db_path = resolve_mindboard_db_path(state_root=st, workspace_root=ws, guard=guard)

    # New pad with non-zero expected_pad_rev fails with ERR_PAD_REV_CONFLICT -> precondition_locked
    bad_init, is_err_bad = asyncio.run(
        disp.call_tool_raw(
            "pc_think",
            {
                "session_id": "s-owner",
                "action": "write",
                "pad": "公开契约",
                "content": "v1 contract",
                "expected_pad_rev": 1,
            },
        )
    )
    assert is_err_bad is True
    assert bad_init["error_code"] == "ERR_PAD_REV_CONFLICT"
    assert bad_init["fault_kind"] == "precondition_locked"
    assert bad_init["retryable"] is False

    # Create shared pad with expected_pad_rev=0 and shared refs
    w1 = run_think(
        session_id="s-owner",
        action="write",
        pad="公开契约",
        visibility="shared",
        content="line1: public invariant",
        refs=["src/public_contract.py:12"],
        open_questions=["Does edge X hold under reconnect?"],
        card="Owner · Kernel Contract",
        expected_pad_rev=0,
        db_path=db_path,
    )
    assert w1["ok"] is True
    assert w1["pad_rev"] == 1
    assert w1["rev"] == 1

    # Card & activity updates bump session `rev` (1 -> 2), NOT `pad_rev`!
    c_upd = run_think(
        session_id="s-owner",
        card="Owner · Updated Card Scope",
        activity="verifying:cas",
        db_path=db_path,
    )
    assert c_upd["ok"] is True
    assert c_upd["rev"] == 2

    # `expected_pad_rev=1` still succeeds despite session `rev == 2`!
    w2 = run_think(
        session_id="s-owner",
        action="append",
        pad="公开契约",
        content="line2: verified under WAL",
        expected_pad_rev=1,
        db_path=db_path,
    )
    assert w2["ok"] is True
    assert w2["pad_rev"] == 2

    # Stale `expected_pad_rev=1` now conflicts cleanly
    w_stale = run_think(
        session_id="s-owner",
        action="append",
        pad="公开契约",
        content="stale overwrite attempt",
        expected_pad_rev=1,
        db_path=db_path,
    )
    assert w_stale["ok"] is False
    assert w_stale["error_code"] == "ERR_PAD_REV_CONFLICT"
    assert w_stale["current_pad_rev"] == 2

    # Write a `private` pad with sensitive pre-write hypothesis refs
    w_priv = run_think(
        session_id="s-owner",
        action="write",
        pad="写前预测底本",
        visibility="private",
        content="private pre-write prediction",
        refs=["src/secret_private_hypothesis_xyz.py:404"],
        db_path=db_path,
    )
    assert w_priv["ok"] is True
    assert w_priv["pad_visibility"] == "private"

    # 1) Owner sees both shared and private refs & pad_refs
    self_list = run_think(session_id="s-owner", action="list", db_path=db_path)
    assert "src/secret_private_hypothesis_xyz.py:404" in self_list["refs"]
    assert "写前预测底本" in self_list["pad_refs"]

    # 2) Peer `think(target_id=...)` sees shared pad_refs & open_questions, ZERO private refs
    peer_list = run_think(
        session_id="s-peer",
        caller_id="s-peer",
        target_id="s-owner",
        action="list",
        db_path=db_path,
    )
    assert peer_list["ok"] is True
    assert "公开契约" in peer_list["pads_index"]
    assert "写前预测底本" not in peer_list["pads_index"]
    assert "secret_private_hypothesis_xyz" not in json.dumps(peer_list, ensure_ascii=False)
    assert peer_list["open_questions"] == ["Does edge X hold under reconnect?"]

    # 3) Peer `inspect_session` sees ZERO private pad_refs or session refs
    insp_peer = run_blackboard(
        action="inspect_session",
        session_id="s-peer",
        target_id="s-owner",
        db_path=db_path,
    )
    assert insp_peer["ok"] is True
    assert "secret_private_hypothesis_xyz" not in json.dumps(insp_peer, ensure_ascii=False)
    assert insp_peer["session"]["refs"] == ["src/public_contract.py:12"]

    # 4) Peer `inspect_board(filter=...)` & `ref_filter=...` have ZERO side-channel match on private refs!
    ib_peer_filter = run_blackboard(
        action="inspect_board",
        session_id="s-peer",
        filter="secret_private_hypothesis_xyz",
        db_path=db_path,
    )
    assert ib_peer_filter["sessions"] == []

    ib_peer_refflt = run_blackboard(
        action="inspect_board",
        session_id="s-peer",
        ref_filter="secret_private_hypothesis_xyz",
        db_path=db_path,
    )
    assert ib_peer_refflt["sessions"] == []

    # Whereas owner filtering own board CAN match its own private ref
    ib_owner_filter = run_blackboard(
        action="inspect_board",
        session_id="s-owner",
        filter="secret_private_hypothesis_xyz",
        db_path=db_path,
    )
    assert [s["session_id"] for s in ib_owner_filter["sessions"]] == ["s-owner"]


def test_session_recovery_anchor_active_and_passive_and_call_reconciliation(tmp_path: Path) -> None:
    ws = tmp_path / "ws_rec"
    st = tmp_path / "st_rec"
    audit_fp = st / "logs" / "audit.jsonl"
    disp, guard = _make_dispatcher(ws, st, audit_path=audit_fp)
    db_path = resolve_mindboard_db_path(state_root=st, workspace_root=ws, guard=guard)

    # 1) Unregistered session active recovery -> session_registered: False
    unreg_st, is_err_unreg = asyncio.run(
        disp.call_tool_raw("pc_get_status", {"recover_session": True, "caller": "s-unregistered"})
    )
    assert is_err_unreg is False
    assert unreg_st["session_registered"] is False
    assert "_session_recovery_anchor" not in unreg_st

    # Register `s-main` and an active peer `s-peer2`
    run_think(
        session_id="s-main",
        action="write",
        pad="恢复锚点本",
        content="step 1 verified",
        card="Main Seat · Recovery & Reconcile",
        refs=["src/cosmos_mcp/core/mindboard.py:100"],
        open_questions=["Verify reconnect anchor cap"],
        db_path=db_path,
    )
    run_think(
        session_id="s-peer2",
        card="Peer 2 · Active Collaborator",
        status="active",
        db_path=db_path,
    )
    run_blackboard(
        action="post_board",
        session_id="s-peer2",
        kind="challenge",
        visibility="public",
        to_ids=["s-main"],
        content="Challenge @s-main: check cooldown boundary < 180s",
        db_path=db_path,
    )

    # 2) Active recovery via `pc_get_status(recover_session=True)` places `_session_recovery_anchor` at top
    act_rec, is_err_rec = asyncio.run(
        disp.call_tool_raw("pc_get_status", {"recover_session": True, "caller": "s-main"})
    )
    assert is_err_rec is False
    assert act_rec["session_registered"] is True
    rec_keys = list(act_rec.keys())
    assert "_session_recovery_anchor" in rec_keys[:2]
    assert rec_keys.index("_session_recovery_anchor") < rec_keys.index("ok")
    anchor = act_rec["_session_recovery_anchor"]
    assert anchor["session_id"] == "s-main"
    assert anchor["reason"] == "explicit_status_recover"
    assert "恢复锚点本" in anchor["pads_index"]
    assert len(anchor["unresolved_challenges"]) == 1
    assert len(json.dumps(anchor, ensure_ascii=False)) <= 800
    assert any(p["session_id"] == "s-peer2" for p in act_rec.get("_active_peers_snapshot", []))

    # 3) Passive recovery gating (`conn_rebound` cooldown + `idle_gap >= 1200s` + self-read suppression)
    t0 = time.time() + 1.0
    recover_session_state_explicit(
        st,
        session_id="s-main",
        conn_fingerprint="conn-A",
        workspace_root=ws,
        guard=guard,
        now_ts=t0,
    )
    # Within 180s cooldown: switching to conn-B is suppressed
    pb_cool = collect_sideband_piggyback(
        state_root=st,
        workspace_root=ws,
        guard=guard,
        session_id="s-main",
        conn_fingerprint="conn-B",
        tool_name="pc_read_file",
        tool_base_name="read_file",
        now_ts=t0 + 60.0,
    )
    assert "_session_recovery_anchor" not in pb_cool

    # After >= 180s cooldown: switching to conn-B triggers `conn_rebound`
    pb_rebound = collect_sideband_piggyback(
        state_root=st,
        workspace_root=ws,
        guard=guard,
        session_id="s-main",
        conn_fingerprint="conn-B",
        tool_name="pc_read_file",
        tool_base_name="read_file",
        now_ts=t0 + RESUME_COOLDOWN_SEC + 10.0,
    )
    assert pb_rebound["_session_recovery_anchor"]["reason"] == "conn_rebound"

    # Self board read suppresses passive anchor even after >= 1200s idle gap
    t_after_gap1 = t0 + RESUME_COOLDOWN_SEC + 10.0 + RESUME_IDLE_GAP_SEC + 50.0
    pb_self_read = collect_sideband_piggyback(
        state_root=st,
        workspace_root=ws,
        guard=guard,
        session_id="s-main",
        conn_fingerprint="conn-B",
        tool_name="pc_think",
        tool_base_name="think",
        tool_action="read",
        now_ts=t_after_gap1,
    )
    assert "_session_recovery_anchor" not in pb_self_read

    # Non-mindboard tool after >= 1200s idle gap emits `idle_gap_*` + compact peers snapshot
    t_after_gap2 = t_after_gap1 + RESUME_IDLE_GAP_SEC + 25.0
    pb_idle = collect_sideband_piggyback(
        state_root=st,
        workspace_root=ws,
        guard=guard,
        session_id="s-main",
        conn_fingerprint="conn-B",
        tool_name="pc_read_file",
        tool_base_name="read_file",
        now_ts=t_after_gap2,
    )
    assert pb_idle["_session_recovery_anchor"]["reason"].startswith("idle_gap_")
    assert any(p["session_id"] == "s-peer2" for p in pb_idle.get("_active_peers_snapshot", []))

    # 4) Call reconciliation (`NOT_REACHED_WORKER`, `COMPLETED_OK` w/ `undo_snapshot`, `TIMED_OUT`, `INFLIGHT_*`, `ABORTED_BY_PROCESS_RESTART`)
    rec_empty, _ = asyncio.run(
        disp.call_tool_raw("pc_get_status", {"reconcile_limit": 5, "caller": "s-never-called"})
    )
    assert rec_empty["reconciliation"]["latest_state"] == "NOT_REACHED_WORKER"

    target_txt = ws / "reconcile_demo.txt"
    target_txt.write_text("line1\n", encoding="utf-8")
    asyncio.run(disp.call_tool_raw("pc_read_file", {"path": str(target_txt), "caller": "s-rec-user"}))
    w_res, w_err = asyncio.run(
        disp.call_tool_raw(
            "pc_write_file",
            {"path": str(target_txt), "content": "line1\nline2\n", "caller": "s-rec-user"},
        )
    )
    assert w_err is False and w_res["ok"] is True

    st_rec_ok, _ = asyncio.run(
        disp.call_tool_raw("pc_get_status", {"reconcile_limit": 5, "caller": "s-rec-user"})
    )
    rec_payload = st_rec_ok["reconciliation"]
    assert rec_payload["latest_state"] == "COMPLETED_OK"
    write_entry = next(c for c in rec_payload["calls"] if c["base_name"] == "write_file")
    assert write_entry["reconcile_state"] == "COMPLETED_OK"
    assert write_entry.get("undo_snapshot")

    # Inject synthetic pre-boot, zombie, active inflight rows + timed-out & failed audit events
    boot_now = 2_000_000_000.0
    record_tool_call_start(
        st,
        call_id="cid-preboot",
        session_id="s-states",
        tool_name="pc_write_file",
        target_path="a.py",
        workspace_root=ws,
        guard=guard,
        now_ts=boot_now - 50.0,
    )
    record_tool_call_start(
        st,
        call_id="cid-zombie",
        session_id="s-states",
        tool_name="pc_run_command",
        target_path="b.py",
        workspace_root=ws,
        guard=guard,
        now_ts=boot_now + 10.0,
    )
    record_tool_call_start(
        st,
        call_id="cid-active",
        session_id="s-states",
        tool_name="pc_edit_file",
        target_path="c.py",
        workspace_root=ws,
        guard=guard,
        now_ts=boot_now + INFLIGHT_ZOMBIE_TTL_SEC + 20.0,
    )
    synthetic_audit = [
        {
            "event": "mcp_end",
            "call_id": "cid-timeout",
            "epoch": boot_now + 5.0,
            "caller": "s-states",
            "tool": "pc_run_command",
            "base_name": "run_command",
            "ok": False,
            "timed_out": True,
            "status": "timeout",
            "error_code": "ERR_TIMEOUT",
            "error": "Command timed out",
        },
        {
            "event": "mcp_end",
            "call_id": "cid-failed",
            "epoch": boot_now + 4.0,
            "caller": "s-states",
            "tool": "pc_edit_file",
            "base_name": "edit_file",
            "ok": False,
            "status": "error",
            "error_code": "ERR_MATCH_NOT_FOUND",
            "error": "Snippet not found",
        },
    ]
    rec_all = reconcile_session_calls(
        st,
        session_id="s-states",
        limit=10,
        workspace_root=ws,
        guard=guard,
        recent_audit_events=synthetic_audit,
        proc_boot_epoch=boot_now,
        now_ts=boot_now + INFLIGHT_ZOMBIE_TTL_SEC + 30.0,
    )
    by_cid = {c["call_id"]: c for c in rec_all["calls"]}
    assert by_cid["cid-preboot"]["reconcile_state"] == "ABORTED_BY_PROCESS_RESTART"
    assert by_cid["cid-preboot"]["started_before_proc_boot"] is True
    assert by_cid["cid-zombie"]["reconcile_state"] == "INFLIGHT_ZOMBIE_SUSPECT"
    assert by_cid["cid-active"]["reconcile_state"] == "INFLIGHT_ACTIVE"
    assert by_cid["cid-timeout"]["reconcile_state"] == "TIMED_OUT"
    assert by_cid["cid-timeout"]["timed_out"] is True
    assert by_cid["cid-failed"]["reconcile_state"] == "COMPLETED_FAILED"


def test_blackboard_untargeted_challenge_oversized_pointer_new_post_dedup_and_handoff_warnings(tmp_path: Path) -> None:
    ws = tmp_path / "ws_bb"
    st = tmp_path / "st_bb"
    ws.mkdir(parents=True, exist_ok=True)
    guard = WorkspaceGuard(workspace_roots=[ws], state_root=st, tier="L4")
    db_path = resolve_mindboard_db_path(state_root=st, workspace_root=ws, guard=guard)

    run_think(
        session_id="s-target",
        action="write",
        pad="核心契约切片",
        visibility="shared",
        content="rev1 contract slice",
        card="Target Seat",
        db_path=db_path,
    )
    run_think(session_id="s-reviewer", card="Reviewer Seat", db_path=db_path)

    # 1) New session `s-bystander` first `post_board` gets `concurrent_messages == []` even after prior posts
    run_blackboard(
        action="post_board",
        session_id="s-target",
        visibility="public",
        kind="note",
        content="Historical public post before bystander joined",
        db_path=db_path,
    )
    first_bystander = run_blackboard(
        action="post_board",
        session_id="s-bystander",
        visibility="public",
        kind="challenge",
        content="General untargeted public challenge about unrelated topic",
        db_path=db_path,
    )
    assert first_bystander["ok"] is True
    assert first_bystander["concurrent_messages"] == []

    # 2) Untargeted public `challenge` does NOT block `s-reviewer` from signing off `s-target`'s pad!
    so_ok = run_blackboard(
        action="post_board",
        session_id="s-reviewer",
        kind="signoff",
        signoff_target={"session_id": "s-target", "pad": "核心契约切片", "rev": 1},
        content="LGTM on rev 1",
        db_path=db_path,
    )
    assert so_ok["ok"] is True
    assert so_ok["signoff"]["rev"] == 1

    # Whereas a targeted challenge (`@s-target`) DOES block signoff on rev 2 until acknowledged/replied
    run_think(
        session_id="s-target",
        action="append",
        pad="核心契约切片",
        content="rev2 change",
        db_path=db_path,
    )
    ch_targeted = run_blackboard(
        action="post_board",
        session_id="s-bystander",
        visibility="public",
        kind="challenge",
        content="Wait @s-target: check race condition in rev2",
        db_path=db_path,
    )
    so_blocked = run_blackboard(
        action="post_board",
        session_id="s-reviewer",
        kind="signoff",
        signoff_target={"session_id": "s-target", "pad": "核心契约切片", "rev": 2},
        content="Attempting signoff before challenge resolved",
        db_path=db_path,
    )
    assert so_blocked["ok"] is False
    assert so_blocked["error_code"] == "ERR_UNRESOLVED_CHALLENGE"

    so_acked = run_blackboard(
        action="post_board",
        session_id="s-reviewer",
        kind="signoff",
        signoff_target={"session_id": "s-target", "pad": "核心契约切片", "rev": 2},
        ack_challenges=[ch_targeted["seq"]],
        content="Reviewed challenge and verified fix",
        db_path=db_path,
    )
    assert so_acked["ok"] is True

    # 3) >4000-char unread DM becomes <=280-char summary pointer in sideband AND advances sideband cursor
    huge_dm_body = "LONG_PAYLOAD_" + ("X" * 5200)
    dm_huge = run_blackboard(
        action="post_board",
        session_id="s-reviewer",
        visibility="direct",
        to_ids=["s-target"],
        kind="note",
        content=huge_dm_body,
        db_path=db_path,
    )
    assert dm_huge["ok"] is True

    pb1 = collect_sideband_piggyback(
        db_path=db_path,
        guard=guard,
        session_id="s-target",
        tool_name="pc_read_file",
        tool_base_name="read_file",
    )
    inc = pb1["_incoming_messages"]
    ptr_msg = next(m for m in inc if m["seq"] == dm_huge["seq"])
    assert ptr_msg["truncated"] is True
    assert ptr_msg["total_chars"] == len(huge_dm_body)
    assert "inspect_board(since_seq=" in ptr_msg["pull_hint"]
    assert len(json.dumps(ptr_msg, ensure_ascii=False)) <= 280

    # Next sideband call does NOT re-deliver `dm_huge` (cursor advanced!)
    pb2 = collect_sideband_piggyback(
        db_path=db_path,
        guard=guard,
        session_id="s-target",
        tool_name="pc_read_file",
        tool_base_name="read_file",
    )
    assert "_incoming_messages" not in pb2

    # 4) `inspect_board` returns full DM in `direct_messages` and deduplicates `unread_messages` stub (`dedup_in`)
    ib_target = run_blackboard(action="inspect_board", session_id="s-target", db_path=db_path)
    full_dm = next(m for m in ib_target["direct_messages"] if m["seq"] == dm_huge["seq"])
    assert huge_dm_body in full_dm["content"]
    unread_stub = next(m for m in ib_target["unread_messages"] if m["seq"] == dm_huge["seq"])
    assert unread_stub["dedup_in"] == "direct_messages"
    assert "content" not in unread_stub

    # 5) `handoff` to `done` & confined session surfaces `target_session_status`, `target_session_warning` & `target_confinement`
    run_think(session_id="s-retired", card="Retired Seat", status="done", db_path=db_path)
    update_session_lock_policy(
        st,
        "s-retired",
        max_tier="readonly",
        workspace_root=ws,
        guard=guard,
        db_path=db_path,
    )
    ho_res = run_blackboard(
        action="post_board",
        session_id="s-target",
        kind="handoff",
        to_ids=["s-retired"],
        content="Handing off follow-up audit to @s-retired",
        db_path=db_path,
    )
    assert ho_res["ok"] is True
    assert ho_res["target_session_status"] == "done"
    assert "done" in ho_res["target_session_warning"]
    assert ho_res["target_confinement"]["session_id"] == "s-retired"
    assert ho_res["target_confinement"]["max_tier"] == "readonly"
