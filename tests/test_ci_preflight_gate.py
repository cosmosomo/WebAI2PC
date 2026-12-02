"""Dedicated regression & bad-sample red tests for `scripts/ci_preflight.py` gates.

Covers:
1. `TimeoutExpired` fail-closed gate: impacted pytest timeout MUST append `[IMPACTED-PYTEST-TIMEOUT]`
   and make `main()` exit with code `1` (zero silent exit-0 pass-through), verified via both
   deterministic exception injection and a real hanging pytest subprocess.
2. Default `-m "not browser"` fast-lane isolation: heavy `@pytest.mark.browser` tests are skipped
   during local impacted preflight (including clean exit-code 5 deselection when a browser-only
   test file is touched), while failing non-browser tests trigger `[IMPACTED-PYTEST]` red failure.
3. Expanded `select_impacted_test_files` coverage:
   - `src/cosmos_mcp/studio/*.py` (non-static, including future split route modules) and
     `src/cosmos_mcp/launcher/control_plane.py` include `test_single_writer_and_poll.py`,
     `test_s6_auth_hardening.py`, and `test_secrecy_hardening.py`;
   - `src/cosmos_mcp/core/{crypto_box,fs,patch,code,fs_tx,multimodal,mindboard,net_power,web,guard,proc}.py`
     each map to their dedicated high-signal core test suites;
   - `tests/test_architecture_contracts_matrix.py` is pre-wired across `studio/`, `control_plane.py`,
     `core/`, `packs/`, `launcher/`, `protocol/`, and `capabilities/`, activating automatically once
     the file exists on disk.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_preflight_module() -> Any:
    pf_path = REPO_ROOT / "scripts" / "ci_preflight.py"
    spec = importlib.util.spec_from_file_location("ci_preflight_gate_unit", pf_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _write_minimal_test_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "mini_repo"
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\n'
        'addopts = "-p no:cacheprovider"\n'
        'markers = [\n'
        '    "browser: browser UI test",\n'
        '    "subproc: subprocess test",\n'
        ']\n',
        encoding="utf-8",
    )
    return repo


def test_preflight_timeout_fails_closed_with_explicit_error_and_nonzero_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pf = _load_preflight_module()
    repo = _write_minimal_test_repo(tmp_path)
    hang_test = repo / "tests" / "test_hang_sample.py"
    hang_test.write_text(
        "import time\n\ndef test_hang_forever() -> None:\n    time.sleep(5.0)\n",
        encoding="utf-8",
    )

    # 1) Real hanging pytest subprocess bad-sample red check (`pytest_timeout_sec=0.25`)
    real_timeout_issues = pf.run_preflight(
        repo,
        run_release_gate=False,
        changed_files=["tests/test_hang_sample.py"],
        pytest_timeout_sec=0.25,
    )
    assert real_timeout_issues, "TimeoutExpired must NOT return an empty issues list!"
    assert any("[IMPACTED-PYTEST-TIMEOUT]" in item for item in real_timeout_issues), real_timeout_issues

    # 2) CLI `main()` bad-sample red check: TimeoutExpired must return exit code 1 (never 0)
    monkeypatch.setattr(pf, "REPO_ROOT", repo)
    monkeypatch.setattr(pf, "_git_changed_files", lambda *_a, **_kw: ["tests/test_hang_sample.py"])

    def _raise_timeout(*args: Any, **kwargs: Any) -> Any:
        cmd = args[0] if args else ["pytest"]
        raise subprocess.TimeoutExpired(
            cmd=cmd,
            timeout=float(kwargs.get("timeout", 42)),
            output="tests/test_hang_sample.py .",
            stderr="stuck awaiting deadlocked lock",
        )

    monkeypatch.setattr(pf.subprocess, "run", _raise_timeout)
    rc = pf.main(["--skip-release-check", "--changed-to", "HEAD"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "[AI-PREPUSH-BLOCKED]" in captured.err
    assert "[IMPACTED-PYTEST-TIMEOUT]" in captured.err
    assert "stuck awaiting deadlocked lock" in captured.err


def test_preflight_excludes_browser_marker_and_catches_non_browser_failures(tmp_path: Path) -> None:
    pf = _load_preflight_module()
    repo = _write_minimal_test_repo(tmp_path)

    # 1) Mixed suite: `@pytest.mark.browser` raises unconditionally if run, while fast contract test passes
    mixed_file = repo / "tests" / "test_mixed_lane.py"
    mixed_file.write_text(
        "import pytest\n\n"
        "@pytest.mark.browser\n"
        "def test_heavy_browser_would_fail_if_executed() -> None:\n"
        "    raise AssertionError('browser marker must be excluded by ci_preflight')\n\n"
        "def test_fast_contract_ok() -> None:\n"
        "    assert 2 + 2 == 4\n",
        encoding="utf-8",
    )
    ok_issues = pf.run_preflight(
        repo,
        run_release_gate=False,
        changed_files=["tests/test_mixed_lane.py"],
    )
    assert ok_issues == [], ok_issues

    # 2) Bad sample red check: broken fast contract test MUST fail with `[IMPACTED-PYTEST]`
    mixed_file.write_text(
        "def test_fast_contract_broken() -> None:\n"
        "    assert 2 + 2 == 5, 'deliberate regression'\n",
        encoding="utf-8",
    )
    red_issues = pf.run_preflight(
        repo,
        run_release_gate=False,
        changed_files=["tests/test_mixed_lane.py"],
    )
    assert any("[IMPACTED-PYTEST]" in item and "deliberate regression" in item for item in red_issues), red_issues

    # 3) Pure `@pytest.mark.browser` suite: pytest exit code 5 with `deselected` passes cleanly,
    #    whereas an empty `test_*.py` file with zero tests collected (no `deselected`) flags `[IMPACTED-PYTEST]`.
    browser_only = repo / "tests" / "test_browser_only.py"
    browser_only.write_text(
        "import pytest\n\n"
        "pytestmark = pytest.mark.browser\n\n"
        "def test_ui_only() -> None:\n"
        "    raise AssertionError('deselected by -m not browser')\n",
        encoding="utf-8",
    )
    assert (
        pf.run_preflight(repo, run_release_gate=False, changed_files=["tests/test_browser_only.py"])
        == []
    )

    empty_test = repo / "tests" / "test_empty_broken.py"
    empty_test.write_text("# accidentally deleted all test_* functions\nx = 1\n", encoding="utf-8")
    empty_issues = pf.run_preflight(
        repo,
        run_release_gate=False,
        changed_files=["tests/test_empty_broken.py"],
    )
    assert any("[IMPACTED-PYTEST]" in item for item in empty_issues), empty_issues


def test_select_impacted_test_files_studio_control_plane_core_and_matrix_prewire(tmp_path: Path) -> None:
    pf = _load_preflight_module()

    # 1) All `studio/*.py` (non-static, including future split modules) & `launcher/control_plane.py`
    #    must trigger the full Studio/Auth/Secrecy/Single-Writer safety regression set.
    expected_studio_auth_suites = {
        "tests/test_single_writer_and_poll.py",
        "tests/test_s6_auth_hardening.py",
        "tests/test_secrecy_hardening.py",
        "tests/test_conn_cfg_hardening.py",
        "tests/test_p0_gateway_stop_contract.py",
    }
    for studio_or_cp in (
        "src/cosmos_mcp/studio/routes.py",
        "src/cosmos_mcp/studio/routes_auth.py",
        "src/cosmos_mcp/studio/routes_gateways.py",
        "src/cosmos_mcp/studio/control_plane.py",
        "src/cosmos_mcp/launcher/control_plane.py",
    ):
        selected = set(pf.select_impacted_test_files([studio_or_cp], root=REPO_ROOT))
        assert expected_studio_auth_suites.issubset(selected), (studio_or_cp, selected)

    # Static assets still map cleanly to UI hygiene + conn cfg without breaking existing contract
    static_sel = set(pf.select_impacted_test_files(["src/cosmos_mcp/studio/static/studio.js"], root=REPO_ROOT))
    assert "tests/test_studio_ui_hygiene.py" in static_sel
    assert "tests/test_conn_cfg_hardening.py" in static_sel

    # 2) Every required `src/cosmos_mcp/core/<mod>.py` maps to its high-signal core test file(s)
    expected_core_mappings = {
        "src/cosmos_mcp/core/crypto_box.py": "tests/test_crypto_vault_aead.py",
        "src/cosmos_mcp/core/fs.py": "tests/test_s1_core_fs_code.py",
        "src/cosmos_mcp/core/patch.py": "tests/test_s1_core_fs_code.py",
        "src/cosmos_mcp/core/code.py": "tests/test_s1_core_fs_code.py",
        "src/cosmos_mcp/core/fs_tx.py": "tests/test_conn_security_hardening.py",
        "src/cosmos_mcp/core/multimodal.py": "tests/test_multimodal_core.py",
        "src/cosmos_mcp/core/mindboard.py": "tests/test_mindboard_core.py",
        "src/cosmos_mcp/core/net_power.py": "tests/test_holistic_net_and_packs.py",
        "src/cosmos_mcp/core/web.py": "tests/test_s2_core_exec_web.py",
        "src/cosmos_mcp/core/guard.py": "tests/test_dom02_guard_heal_audit.py",
        "src/cosmos_mcp/core/proc.py": "tests/test_p0_lifecycle_contract.py",
    }
    for core_rel, must_include in expected_core_mappings.items():
        suites = pf.select_impacted_test_files([core_rel], root=REPO_ROOT)
        assert must_include in suites, (core_rel, must_include, suites)
        assert "tests/test_p0_config_contract.py" in suites

    # 3) Pre-wired `tests/test_architecture_contracts_matrix.py` auto-activates as soon as Seat 2 merges!
    sim_root = tmp_path / "sim_merge_root"
    (sim_root / "tests").mkdir(parents=True, exist_ok=True)
    (sim_root / "tests" / "test_p0_config_contract.py").write_text("def test_ok(): pass\n", encoding="utf-8")

    # Before Seat 2 file exists: omitted cleanly via `is_file()` check
    pre_merge = pf.select_impacted_test_files(["src/cosmos_mcp/core/guard.py"], root=sim_root)
    assert "tests/test_architecture_contracts_matrix.py" not in pre_merge

    # Once `tests/test_architecture_contracts_matrix.py` lands: automatically selected across layers!
    matrix_file = sim_root / "tests" / "test_architecture_contracts_matrix.py"
    matrix_file.write_text("def test_matrix(): pass\n", encoding="utf-8")
    for changed_rel in (
        "src/cosmos_mcp/studio/routes_policy.py",
        "src/cosmos_mcp/launcher/control_plane.py",
        "src/cosmos_mcp/core/multimodal.py",
        "src/cosmos_mcp/packs/desktop.py",
        "src/cosmos_mcp/launcher/tunnels.py",
        "src/cosmos_mcp/protocol/oauth.py",
        "src/cosmos_mcp/capabilities/skills/market.py",
    ):
        post_merge = pf.select_impacted_test_files([changed_rel], root=sim_root)
        assert "tests/test_architecture_contracts_matrix.py" in post_merge, (changed_rel, post_merge)
