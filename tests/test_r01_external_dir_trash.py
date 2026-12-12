from __future__ import annotations

"""R0.1 regression tests for `cosmos-mcp-public` external directory trashing & zero dirty writes."""

from pathlib import Path

from cosmos_mcp.core import fs_tx
from cosmos_mcp.core.fs import manage_files, trash_file
from cosmos_mcp.core.fs_tx import (
    compute_workspace_hash,
    restore_trash_item,
    safe_trash_file,
)
from cosmos_mcp.core.guard import WorkspaceGuard


def test_public_external_dir_trash_parent_anchor_and_restore_roundtrip(tmp_path: Path) -> None:
    ws = tmp_path / "ws_main"
    ext_parent = tmp_path / "ext_parent"
    st = tmp_path / "state_root"
    for d in (ws, ext_parent, st):
        d.mkdir(parents=True, exist_ok=True)

    ext_dir = ext_parent / "external_project_dir"
    (ext_dir / ".git").mkdir(parents=True)
    (ext_dir / "pkg").mkdir(parents=True)
    (ext_dir / "pkg" / "mod.py").write_text("VALUE = 42\n", encoding="utf-8")

    # Anchor helpers must point to `ext_dir.parent` (`ext_parent`) both before and after trashing
    proj_undo = fs_tx._find_same_volume_project_undo_dir(ext_dir, (), scope_to_workspace=False)
    assert proj_undo == (ext_parent / ".undo_history").resolve()
    assert not proj_undo.is_relative_to(ext_dir.resolve())

    anc_before = fs_tx._infer_workspace_anchor(ext_dir, [ws], scope_to_workspace=False)
    assert anc_before == ext_parent.resolve()

    guard_l4 = WorkspaceGuard([ws], restrict_to_workspace=False, tier="L4", state_root=st)
    tr = trash_file(ext_dir, reason="r01_public_ext_dir", guard=guard_l4)
    assert tr["ok"] is True, tr
    assert not ext_dir.exists()

    anc_after = fs_tx._infer_workspace_anchor(ext_dir, [ws], scope_to_workspace=False)
    assert compute_workspace_hash(anc_before) == compute_workspace_hash(anc_after)

    moved_p = Path(tr["moved_to"]).resolve()
    assert moved_p.is_dir()
    assert not (moved_p / ".undo_history").exists()
    assert not (moved_p / "trash").exists()

    rs = manage_files(action="restore", trash_id=tr["trash_id"], guard=guard_l4)
    assert rs["ok"] is True, rs
    assert (ext_dir / "pkg" / "mod.py").read_text(encoding="utf-8") == "VALUE = 42\n"
    assert not (ext_dir / ".undo_history").exists()


def test_public_external_dir_trash_rejects_self_contained_undo_dir_and_volume_root_zero_dirty_write(
    tmp_path: Path,
) -> None:
    victim_dir = tmp_path / "self_undo_victim"
    victim_dir.mkdir()
    (victim_dir / "data.txt").write_text("clean\n", encoding="utf-8")

    # 1) Explicit `undo_dir` inside target directory -> rejected with zero dirty directories created
    res_bad_undo = safe_trash_file(victim_dir, undo_dir=victim_dir / ".undo_history")
    assert res_bad_undo["ok"] is False
    assert victim_dir.is_dir()
    assert not (victim_dir / ".undo_history").exists()
    assert [p.name for p in victim_dir.iterdir()] == ["data.txt"]

    # 2) Explicit `state_root` inside target directory -> rejected before `trash` mkdir with zero dirty writes
    res_bad_state = safe_trash_file(victim_dir, state_root=victim_dir / ".cosmos_state")
    assert res_bad_state["ok"] is False
    assert victim_dir.is_dir()
    assert not (victim_dir / ".cosmos_state").exists()
    assert [p.name for p in victim_dir.iterdir()] == ["data.txt"]

    # 3) Filesystem/volume root directory -> cleanly refused with zero dirty writes
    vol_root = Path(tmp_path.resolve().anchor)
    res_root = safe_trash_file(vol_root, state_root=tmp_path / "st_root")
    assert res_root["ok"] is False
    assert "root" in res_root["error"].lower()

    # Confirm normal sibling directory still trashes & restores cleanly
    ok_tr = safe_trash_file(victim_dir, state_root=tmp_path / "st_ok")
    assert ok_tr["ok"] is True
    ok_rs = restore_trash_item(action="restore", trash_id=ok_tr["trash_id"], state_root=tmp_path / "st_ok")
    assert ok_rs["ok"] is True
    assert (victim_dir / "data.txt").read_text(encoding="utf-8") == "clean\n"
