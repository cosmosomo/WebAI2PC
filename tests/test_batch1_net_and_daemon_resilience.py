"""Regression test suite for Batch 1 network self-healing & daemon resilience primitives."""
from __future__ import annotations

from pathlib import Path
import socket
import threading
import time
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
import urllib.request

import pytest

from cosmos_mcp.core import fs_tx, guard, net_power, proc
from cosmos_mcp.launcher import cf_workers_gateway, cli, daemon, tunnels


# ---------------------------------------------------------------------------
# Item 1: Ghost loopback system proxy 800ms TCP probe & dead-proxy auto-bypass
# ---------------------------------------------------------------------------


def _bind_ephemeral_listener() -> tuple[socket.socket, int]:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    return srv, int(srv.getsockname()[1])


def _allocate_dead_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = int(s.getsockname()[1])
    s.close()
    return port


def test_item1_ghost_loopback_proxy_probe_and_bypass(monkeypatch: pytest.MonkeyPatch) -> None:
    net_power.clear_proxy_probe_cache()
    srv, live_port = _bind_ephemeral_listener()
    try:
        live_url = f"http://127.0.0.1:{live_port}"
        assert net_power.is_loopback_proxy_url(live_url) is True
        assert net_power.is_loopback_proxy_url("http://localhost:7890") is True
        assert net_power.is_loopback_proxy_url("http://[::1]:1080") is True
        assert net_power.is_loopback_proxy_url("http://203.0.113.10:8080") is False

        assert net_power.probe_proxy_tcp_alive(live_url, timeout_sec=0.4, use_cache=False) is True

        dead_port = _allocate_dead_port()
        dead_url = f"http://127.0.0.1:{dead_port}"
        t0 = time.monotonic()
        assert net_power.probe_proxy_tcp_alive(dead_url, timeout_sec=0.4, use_cache=True) is False
        assert (time.monotonic() - t0) < 1.2

        # Cached dead result returns without hitting socket again within 5s TTL
        assert net_power.probe_proxy_tcp_alive(dead_url, timeout_sec=0.4, use_cache=True) is False

        # Pure config reader (`verify_alive=False` default) keeps CI contract intact,
        # while `detect_live_proxy` / `verify_alive=True` auto-bypasses ghost loopback proxy!
        monkeypatch.setenv("HTTPS_PROXY", dead_url)
        assert net_power.detect_configured_proxy("https") == dead_url
        assert net_power.detect_live_proxy("https", probe_timeout_sec=0.3) == ""
        assert net_power.get_last_bypassed_ghost_proxy() == dead_url

        # Live proxy passes straight through `detect_live_proxy`
        monkeypatch.setenv("HTTPS_PROXY", live_url)
        assert net_power.detect_live_proxy("https", probe_timeout_sec=0.3) == live_url

        # `tunnels._build_url_opener` unmocked path bypasses dead loopback proxy automatically
        monkeypatch.setenv("HTTPS_PROXY", dead_url)
        captured_proxies: List[Dict[str, str]] = []
        orig_build = urllib.request.build_opener

        def _spy_build_opener(*handlers: Any) -> Any:
            for h in handlers:
                if isinstance(h, urllib.request.ProxyHandler):
                    captured_proxies.append(dict(h.proxies))
            return orig_build(*handlers)

        monkeypatch.setattr(urllib.request, "build_opener", _spy_build_opener)
        tunnels._build_url_opener(use_proxy=True, target_host="demo.trycloudflare.com")
        assert captured_proxies == [{}]
    finally:
        srv.close()
        net_power.clear_proxy_probe_cache()


# ---------------------------------------------------------------------------
# Item 2: Worker stop independent watchdog thread + leaf-first tree termination
# ---------------------------------------------------------------------------


def test_item2_worker_stop_watchdog_and_leaf_first_tree_kill(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Part A: `_terminate_current_server_child` independent OS watchdog kills hung `.terminate()`/`.wait()`
    st_dir = tmp_path / "st_wd"
    ws_dir = tmp_path / "ws_wd"
    ws_dir.mkdir()
    cli.ensure_standalone_state(st_dir, port=18941, workspace_roots=[str(ws_dir)], tunnel_mode="local")

    sup = daemon.StandaloneSupervisorLoop(
        state_root=st_dir,
        runtime_python="python",
        port=18941,
        mode="local",
        no_tray=True,
        enforce_singleton=False,
    )
    killed_calls: List[tuple[int, Optional[str]]] = []
    unblock_evt = threading.Event()

    def _fake_terminate_tree(pid: int, expected_create_token: Optional[str] = None, **_kw: Any) -> Dict[str, Any]:
        killed_calls.append((pid, expected_create_token))
        unblock_evt.set()
        return {"killed": True}

    class _HungProc:
        pid = 994321
        returncode = None

        def poll(self) -> Optional[int]:
            return 0 if unblock_evt.is_set() else None

        def terminate(self) -> None:
            # Simulate a wedged kernel/pipe handle blocking `.terminate()` far past drain!
            unblock_evt.wait(timeout=4.0)

        def wait(self, timeout: float = 1.5) -> int:
            unblock_evt.wait(timeout=timeout)
            return 0

        def kill(self) -> None:
            unblock_evt.set()

    monkeypatch.setattr(daemon, "terminate_verified_pid_tree", _fake_terminate_tree)
    monkeypatch.setattr(sup, "_poke_local_worker_drain", lambda _pid: None)
    sup._server_proc = _HungProc()  # type: ignore[assignment]
    sup._server_create_token = "134000000000000000"
    try:
        t0 = time.monotonic()
        drained = sup._terminate_current_server_child(graceful_drain_sec=0.1, hard_watchdog_sec=0.25)
        elapsed = time.monotonic() - t0
        assert drained is False
        assert elapsed < 1.5
        assert (994321, "134000000000000000") in killed_calls
    finally:
        sup._sup_logger.removeHandler(sup._sup_log_handler)
        sup._sup_log_handler.close()

    # Part B: `_kill_process_tree_win32` terminates descendants strictly leaf-first (`grandchild -> child -> root`)
    # and skips PID-reused entries whose `CreationDate` predates `root_ticks`!
    kill_order: List[int] = []
    # BFS descendant list: root=1000 -> child=2000, reused_pid=2001 -> grandchild=3000
    monkeypatch.setattr(proc, "verify_pid_alive", lambda _p, _t: (True, False))
    monkeypatch.setattr(proc, "_collect_descendant_pids_win32", lambda _p, _t: [2000, 2001, 3000])
    monkeypatch.setattr(proc.subprocess, "run", lambda *_a, **_k: SimpleNamespace(returncode=1))
    monkeypatch.setattr(proc, "_safe_is_pid_alive", lambda p, _e: p not in kill_order)

    birth_map = {
        1000: "100000000",
        2000: "100100000",
        2001: "050000000",  # Predates root by >50ms -> PID reuse! Must be skipped!
        3000: "100200000",
    }
    monkeypatch.setattr(proc, "get_process_create_token", lambda p: birth_map.get(p, ""))

    def _record_term(p: int) -> bool:
        kill_order.append(p)
        return True

    monkeypatch.setattr(proc, "_terminate_single_pid_win32", _record_term)
    terminated, pid_reused = proc._kill_process_tree_win32(1000, expected_create_token="100000000")
    assert terminated is True
    assert pid_reused is False
    assert kill_order == [3000, 2000, 1000]
    assert 2001 not in kill_order


# ---------------------------------------------------------------------------
# Item 3: WSS tunnel ghost proxy fallback, 8s in-flight drain, & post-connect ping
# ---------------------------------------------------------------------------


def test_item3_wss_ghost_proxy_fallback_inflight_drain_and_post_connect_ping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    net_power.clear_proxy_probe_cache()
    dead_port = _allocate_dead_port()
    dead_px = f"http://127.0.0.1:{dead_port}"

    # 1) `_connect_once` on `workers.dev` tries direct `""` FIRST when loopback system proxy is dead!
    sup = cf_workers_gateway.WorkersDevRelaySupervisor(
        public_url="https://demo-node.example.workers.dev",
        tunnel_secret="sec_test_123456",
        local_port=18942,
        state_root=tmp_path / "st_wss",
        app_ping_interval_sec=10.0,
        route_watch_interval_sec=0.05,
    )
    attempted_proxies: List[str] = []

    class _DummyWs:
        def __init__(self) -> None:
            self.closed = False
            self.aborted = False
            self.last_rx_mono = time.monotonic()
            self.last_app_rx_mono = self.last_rx_mono
            self.app_pong_supported = True
            self.sent_frames: List[tuple[bytes, int]] = []

        def connect(self, proxy_url: str = "") -> None:
            p_used = str(proxy_url or "")
            attempted_proxies.append(p_used)
            if p_used:
                raise ConnectionError("dead ghost proxy")

        def send_frame(self, data: bytes, opcode: int = 0x2) -> None:
            self.sent_frames.append((data, opcode))

        def force_abort(self) -> None:
            self.aborted = True
            self.closed = True

        def close(self) -> None:
            self.closed = True

        def recv_message_bytes(self) -> Optional[bytes]:
            sup._stop_event.set()
            return None

    monkeypatch.setattr(cf_workers_gateway, "_detect_system_proxy", lambda *_a, **_k: dead_px)
    monkeypatch.setattr(cf_workers_gateway, "_create_threadsafe_ws_client", lambda *_a, **_k: _DummyWs())
    ws_conn = sup._connect_once()
    assert isinstance(ws_conn, _DummyWs)
    assert attempted_proxies == [""]

    # 2) Post-connect immediate `FRAME_APP_PING` verification frame emitted right upon session establish
    ws_for_loop = _DummyWs()
    monkeypatch.setattr(sup, "_connect_once", lambda: ws_for_loop)
    sup._stop_event.clear()
    sup._supervisor_loop()
    assert len(ws_for_loop.sent_frames) >= 1
    first_frame, first_op = ws_for_loop.sent_frames[0]
    assert first_op == 0x2
    f_type, _req_id, f_payload = cf_workers_gateway.unpack_tunnel_frame(first_frame)
    assert f_type == cf_workers_gateway.FRAME_APP_PING
    assert len(f_payload) == 8

    # 3) Proactive `system_proxy_changed` holds off `ws.force_abort()` while `_inflight` has `dispatched=True`
    #    and aborts immediately as soon as the in-flight request completes!
    proxy_state = {"cur": "http://127.0.0.1:7890"}
    monkeypatch.setattr(cf_workers_gateway, "_detect_system_proxy", lambda *_a, **_k: proxy_state["cur"])

    sup_drain = cf_workers_gateway.WorkersDevRelaySupervisor(
        public_url="https://demo-drain.example.workers.dev",
        tunnel_secret="sec_test_123456",
        local_port=18943,
        state_root=tmp_path / "st_wss_drain",
        ping_interval_sec=5.0,
        idle_timeout_sec=30.0,
        app_ping_interval_sec=0.0,
        route_watch_interval_sec=0.05,
        egress_ip_probe=lambda: "192.168.1.50",
    )
    sup_drain.proactive_switch_drain_sec = 1.5  # type: ignore[attr-defined]
    req_key = b"1234567890abcdef"
    sup_drain._inflight[req_key] = SimpleNamespace(dispatched=True, cancelled=False)  # type: ignore[assignment]

    ws_drain = _DummyWs()
    conn_stop = threading.Event()
    th = threading.Thread(target=sup_drain._heartbeat_and_route_watcher, args=(ws_drain, conn_stop), daemon=True)
    th.start()
    try:
        time.sleep(0.08)
        # Flip system proxy while request is in-flight
        proxy_state["cur"] = ""
        time.sleep(0.22)
        # Must NOT have aborted yet because `req_key` is still dispatched in-flight!
        assert ws_drain.aborted is False

        # Complete in-flight request -> watcher must drain-complete and abort within <0.25s (far before 1.5s cap)
        with sup_drain._lock:
            sup_drain._inflight.clear()
        th.join(timeout=0.6)
        assert ws_drain.aborted is True
        assert "system_proxy_changed:" in sup_drain._last_error
    finally:
        conn_stop.set()
        th.join(timeout=0.5)


# ---------------------------------------------------------------------------
# Item 4: Virtual adapter (Clash/Mihomo TUN, WSL, Docker) filtering & LAN rank
# ---------------------------------------------------------------------------


def test_item4_virtual_adapter_filtering_and_physical_lan_ranking() -> None:
    sample_win_ipconfig = """
Windows IP Configuration

Unknown adapter Mihomo:

   Connection-specific DNS Suffix  . :
   IPv4 Address. . . . . . . . . . . : 198.18.0.1
   Subnet Mask . . . . . . . . . . . : 255.254.0.0

Ethernet adapter vEthernet (WSL (Hyper-V firewall)):

   IPv4 Address. . . . . . . . . . . : 172.24.160.1
   Subnet Mask . . . . . . . . . . . : 255.255.240.0

Unknown adapter Tailscale:

   IPv4 Address. . . . . . . . . . . : 100.88.12.34
   Subnet Mask . . . . . . . . . . . : 255.255.255.255

Wireless LAN adapter WLAN:

   IPv4 Address. . . . . . . . . . . : 192.168.31.88
   Subnet Mask . . . . . . . . . . . : 255.255.255.0
"""
    ranked_win = net_power.parse_ranked_lan_ips_from_text(sample_win_ipconfig, platform_hint="win32")
    ips_win = [r["ip"] for r in ranked_win]
    assert ips_win == ["192.168.31.88", "100.88.12.34"]
    assert ranked_win[0]["kind"] == "lan"
    assert ranked_win[1]["kind"] == "overlay"

    sample_linux_ip_o = """
1: lo    inet 127.0.0.1/8 scope host lo
2: docker0    inet 172.17.0.1/16 brd 172.17.255.255 scope global docker0
3: utun3    inet 198.18.0.2/15 scope global utun3
4: tailscale0    inet 100.101.2.3/32 scope global tailscale0
5: eth0    inet 10.10.5.22/24 brd 10.10.5.255 scope global dynamic eth0
"""
    ranked_posix = net_power.parse_ranked_lan_ips_from_text(sample_linux_ip_o, platform_hint="linux")
    assert [r["ip"] for r in ranked_posix] == ["10.10.5.22", "100.101.2.3"]


# ---------------------------------------------------------------------------
# Item 5: Shell quote-concatenation folding / opacity + GBK JSON self-healing
# ---------------------------------------------------------------------------


def test_item5_shell_quote_folding_opacity_and_json_self_heal(tmp_path: Path) -> None:
    # Part A: Shell quote-concatenation folding & `WorkspaceGuard.check_command_pipelock`
    assert guard.fold_shell_quote_concatenation("r''m -rf /") == "rm -rf /"
    assert guard.fold_shell_quote_concatenation('task""kill /F /IM chrome.exe') == "taskkill /F /IM chrome.exe"
    assert guard.fold_shell_quote_concatenation("'t'\"a\"'skkill' /im notepad.exe") == "taskkill /im notepad.exe"
    assert guard.fold_shell_quote_concatenation("echo 'hello world'") == "echo 'hello world'"

    op_clean = guard.classify_shell_command_opacity("git status -sb")
    assert op_clean["opaque"] is False

    op_obf = guard.classify_shell_command_opacity("ca''t secrets/auth.json")
    assert op_obf["opaque"] is True
    assert "quote_concatenation_folded" in op_obf["reasons"]

    op_sub = guard.classify_shell_command_opacity("echo $(whoami)")
    assert op_sub["opaque"] is True
    assert "subshell_command_substitution" in op_sub["reasons"]

    ws_root = tmp_path / "ws_guard"
    ws_root.mkdir()
    wg = guard.WorkspaceGuard([ws_root])
    err_rm = wg.check_destructive_command("r''m -rf /", str(ws_root))
    assert err_rm is not None
    err_kill = wg.check_destructive_command('task""kill /F /IM explorer.exe', str(ws_root))
    assert err_kill is not None
    err_ssh = wg.check_command_pipelock("ca''t ~/.ssh/id_rsa", str(ws_root))
    assert err_ssh is not None

    # Part B: `load_json_with_self_heal` repairs GBK-eaten trailing quote, saves `.broken-<ms>`, and falls back to `.bak`
    cfg_p = tmp_path / "service_config.json"
    fs_tx.atomic_write_json(cfg_p, {"port": 8096, "label": "good_backup"}, write_backup=True)
    assert cfg_p.with_name("service_config.json.bak").is_file()

    # Simulate classic PowerShell 5.1 GBK corruption where trailing odd byte eats closing `"` before `,`
    corrupted_gbk = '{\n  "label": "桌面端配置,\n  "port": 18096\n}\n'.encode("gb18030")
    cfg_p.write_bytes(corrupted_gbk)

    doc_healed, tag1 = fs_tx.load_json_with_self_heal(cfg_p, default={})
    assert tag1 == "repaired_encoding"
    assert doc_healed == {"label": "桌面端配置", "port": 18096}
    broken_snapshots = list(tmp_path.glob("service_config.json.broken-*"))
    assert len(broken_snapshots) == 1

    # Complete garbage falls back cleanly to `.bak`!
    fs_tx.atomic_write_json(cfg_p, {"port": 8096, "mode": "stable_bak"}, write_backup=True)
    cfg_p.write_bytes(b"\x00\xff{{{totally_corrupted")
    doc_bak, tag2 = fs_tx.load_json_with_self_heal(cfg_p, default={})
    assert tag2 == "restored_from_bak"
    assert doc_bak == {"port": 8096, "mode": "stable_bak"}
