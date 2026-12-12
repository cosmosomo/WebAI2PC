"""Regression tests for `_LocalTunnelIngressShim` & `SrvUsSshTunnelSupervisor` zero-socket-leak lifecycle."""
from __future__ import annotations

import gc
import io
import json
import os
from pathlib import Path
import socket
import threading
import time
from typing import Any, List
import weakref

import pytest

from cosmos_mcp.launcher import app as launcher_app
from cosmos_mcp.launcher import bootstrap, daemon, tunnels

_TRACKED_LISTEN_SOCKETS: "weakref.WeakSet[socket.socket]" = weakref.WeakSet()


@pytest.fixture(autouse=True)
def _track_tunnel_listen_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    real_socket_cls = socket.socket

    class _TrackedSocket(real_socket_cls):
        def listen(self, *args: Any, **kwargs: Any) -> None:
            super().listen(*args, **kwargs)
            _TRACKED_LISTEN_SOCKETS.add(self)

    monkeypatch.setattr(tunnels.socket, "socket", _TrackedSocket)


def _current_pid_listen_ports() -> set[int]:
    ports: set[int] = set()
    for sock in list(_TRACKED_LISTEN_SOCKETS):
        try:
            if sock.fileno() >= 0:
                addr = sock.getsockname()
                if isinstance(addr, tuple) and len(addr) >= 2:
                    ports.add(int(addr[1]))
        except OSError:
            continue
    return ports


def _is_tcp_port_open(port: int) -> bool:
    if port <= 0:
        return False
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.15)
        return s.connect_ex(("127.0.0.1", int(port))) == 0


def test_local_ingress_shim_idempotent_start_stop_and_gc_auto_reap() -> None:
    baseline_ports = _current_pid_listen_ports()

    shim = tunnels._LocalTunnelIngressShim(18096)
    p1 = shim.start()
    p2 = shim.start()
    assert p1 > 0
    assert p1 == p2
    assert shim.is_listening is True
    assert p1 in (_current_pid_listen_ports() - baseline_ports)

    shim.stop()
    shim.stop()
    assert shim.is_listening is False
    assert shim.listen_port == 0
    assert not _is_tcp_port_open(p1)

    # Verify abandoned shim without explicit `.stop()` breaks thread reference cycle and closes via GC
    orphan_shim: Any = tunnels._LocalTunnelIngressShim(18096)
    orphan_port = orphan_shim.start()
    weak_ref = weakref.ref(orphan_shim)
    assert _is_tcp_port_open(orphan_port)

    del orphan_shim
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        gc.collect()
        if weak_ref() is None and not _is_tcp_port_open(orphan_port):
            break
        time.sleep(0.05)

    assert weak_ref() is None
    assert not _is_tcp_port_open(orphan_port)
    assert (_current_pid_listen_ports() - baseline_ports) == set()


def test_srvus_stop_racing_slow_banner_probe_never_resurrects_shim(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reproduces exact 1,485-port leak race: `stop()` returns after 0.1s join while `_select_runtime_command`
    is blocked in banner probe, after which `_select_runtime_command` calls `build_command()` -> `_effective_forward_port()`.
    """
    baseline_ports = _current_pid_listen_ports()
    probe_entered = threading.Event()
    release_probe = threading.Event()
    spawned_cmds: List[List[str]] = []

    class _FakePopen:
        def __init__(self, cmd: List[str], **_kwargs: Any) -> None:
            spawned_cmds.append(list(cmd))
            self.pid = -1
            self.stdout = io.StringIO("")

        def poll(self) -> int:
            return 0

        def wait(self, timeout: float | None = None) -> int:
            _ = timeout
            return 0

        def terminate(self) -> None:
            pass

        def kill(self) -> None:
            pass

    monkeypatch.setattr(tunnels.subprocess, "Popen", _FakePopen)
    (tmp_path / "secrets").mkdir(parents=True, exist_ok=True)
    (tmp_path / "secrets" / "srvus_ed25519").write_text("dummy-priv\n", encoding="utf-8")
    (tmp_path / "secrets" / "srvus_ed25519.pub").write_text("ssh-ed25519 AAAADummy cosmos\n", encoding="utf-8")

    def _slow_prober(_host: str, _port: int, _timeout: float) -> bool:
        probe_entered.set()
        release_probe.wait(timeout=2.0)
        return True

    sup = tunnels.SrvUsSshTunnelSupervisor(
        local_port=18096,
        state_root=tmp_path,
        proxy_detector=lambda _scheme: "http://127.0.0.1:7897",
        tcp_prober=_slow_prober,
    )
    th_start = threading.Thread(target=lambda: sup.start(wait_url_timeout_sec=0.05), daemon=True)
    th_start.start()
    assert probe_entered.wait(timeout=1.5)
    th_start.join(timeout=1.0)

    # Call stop() WHILE `_select_runtime_command` is still blocked in `_slow_prober`
    sup.stop(timeout_sec=0.05)

    # Release the slow probe after `stop()` has already returned
    release_probe.set()
    if sup._thread is not None:
        sup._thread.join(timeout=1.5)

    assert spawned_cmds == []
    assert sup._ingress_shim is None
    assert (_current_pid_listen_ports() - baseline_ports) == set()


def test_srvus_reconnect_reuses_single_shim_and_cleans_up_on_loop_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    baseline_ports = _current_pid_listen_ports()
    seen_forward_ports: List[int] = []
    attempt_counter = [0]
    third_attempt_ready = threading.Event()
    allow_exit = threading.Event()

    class _ReconnectFakePopen:
        def __init__(self, cmd: List[str], **_kwargs: Any) -> None:
            attempt_counter[0] += 1
            r_spec = cmd[cmd.index("-R") + 1]
            fwd_port = int(r_spec.rsplit(":", 1)[1])
            seen_forward_ports.append(fwd_port)
            self.pid = -1
            self._closed = False
            idx = attempt_counter[0]
            r_fd, w_fd = os.pipe()
            self._w_fd: int | None = w_fd
            self.stdout = os.fdopen(r_fd, "r", encoding="utf-8")

            def _writer() -> None:
                try:
                    os.write(w_fd, f"https://reuse{idx}.srv.us\n".encode("utf-8"))
                    if idx >= 3:
                        third_attempt_ready.set()
                        allow_exit.wait(timeout=8.0)
                except OSError:
                    pass
                finally:
                    self._close_w()

            threading.Thread(target=_writer, daemon=True).start()

        def _close_w(self) -> None:
            w = self._w_fd
            self._w_fd = None
            if w is not None:
                try:
                    os.close(w)
                except OSError:
                    pass

        def poll(self) -> int | None:
            return 0 if self._w_fd is None else None

        def wait(self, timeout: float | None = None) -> int:
            _ = timeout
            return 0

        def terminate(self) -> None:
            self._close_w()

        def kill(self) -> None:
            self._close_w()

    monkeypatch.setattr(tunnels.subprocess, "Popen", _ReconnectFakePopen)
    (tmp_path / "secrets").mkdir(parents=True, exist_ok=True)
    (tmp_path / "secrets" / "srvus_ed25519").write_text("dummy-priv\n", encoding="utf-8")
    (tmp_path / "secrets" / "srvus_ed25519.pub").write_text("ssh-ed25519 AAAADummy cosmos\n", encoding="utf-8")

    sup = tunnels.SrvUsSshTunnelSupervisor(
        local_port=18096,
        state_root=tmp_path,
        proxy_detector=lambda _s: "",
        tcp_prober=lambda _h, _p, _t: True,
    )
    try:
        url = sup.start(wait_url_timeout_sec=1.5)
        assert url.startswith("https://reuse")
        assert third_attempt_ready.wait(timeout=8.0)
        # Across 3 SSH reconnects, strictly 1 shim port was allocated and reused
        assert len(seen_forward_ports) >= 3
        assert len(set(seen_forward_ports)) == 1
        shim_port = seen_forward_ports[0]
        assert shim_port != 18096
        assert (_current_pid_listen_ports() - baseline_ports) == {shim_port}
    finally:
        allow_exit.set()
        sup.stop(timeout_sec=0.5)

    assert sup._ingress_shim is None
    assert not _is_tcp_port_open(seen_forward_ports[0])
    assert (_current_pid_listen_ports() - baseline_ports) == set()


def test_daemon_replace_srvus_supervisor_stops_displaced_instance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: List[Any] = []

    class _TrackedSrvUs:
        def __init__(self, **_kwargs: Any) -> None:
            self.stopped = 0
            self.last_error = ""
            self._alive = True
            created.append(self)

        def start(self, wait_url_timeout_sec: float = 4.0) -> str:
            _ = wait_url_timeout_sec
            return f"https://inst{len(created)}.srv.us"

        def is_process_alive(self) -> bool:
            return self._alive and self.stopped == 0

        def stop(self) -> None:
            self.stopped += 1
            self._alive = False

    monkeypatch.setattr(daemon, "SrvUsSshTunnelSupervisor", _TrackedSrvUs)
    monkeypatch.setenv("COSMOS_TEST_ALLOW_SRVUS", "1")
    monkeypatch.setattr(daemon, "_call_probe_public_gateway_online", lambda *_a, **_kw: {"online": False})
    monkeypatch.setattr(daemon.StandaloneSupervisorLoop, "_verify_slot_public_ready_async", lambda *_a, **_kw: None)

    st_dir = tmp_path / "st"
    (st_dir / "secrets").mkdir(parents=True, exist_ok=True)
    (st_dir / "secrets" / "srvus_ed25519").write_text("key-v1\n", encoding="utf-8")

    sup_loop = daemon.StandaloneSupervisorLoop(
        state_root=st_dir,
        runtime_python="python",
        port=18996,
        mode="public_gateway",
        no_tray=True,
        enforce_singleton=False,
    )
    try:
        slot = sup_loop._gateway_slots["instant"]
        slot.enabled = True
        slot.submode = "public_gateway"

        assert sup_loop._start_or_maintain_srvus_tunnel(slot, initial=True) is True
        assert len(created) == 1
        first = created[0]
        assert sup_loop._srvus_supervisor is first
        assert first.stopped == 0

        # Direct replacement must always stop the displaced instance
        second = _TrackedSrvUs()
        sup_loop._replace_srvus_supervisor(second)
        assert first.stopped == 1
        assert sup_loop._srvus_supervisor is second

        # Key rotation + stop must stop all remaining instances
        (st_dir / "secrets" / "srvus_ed25519").write_text("key-v2-rotated\n", encoding="utf-8")
        assert sup_loop._start_or_maintain_srvus_tunnel(slot, initial=False) is True
        assert second.stopped == 1
        assert len(created) == 3
    finally:
        sup_loop._stop_srvus_supervisor()

    assert all(inst.stopped >= 1 for inst in created)


def test_studio_recovery_stat_cache_invalidates_on_index_change_and_sync_avoids_user_undo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import cosmos_mcp.studio.routes as sr

    calls = [0]
    orig_collect = getattr(sr._collect_recovery_state, "_cosmos_orig_fn", sr._collect_recovery_state)

    def _counting_orig(policy: Any, limit: int = 25, *, dispatcher: Any = None) -> dict[str, Any]:
        calls[0] += 1
        return orig_collect(policy, limit=limit, dispatcher=dispatcher)

    monkeypatch.setattr(sr, "_collect_recovery_state", _counting_orig)
    launcher_app._install_studio_recovery_stat_cache()

    st_dir = tmp_path / "state"
    ws_dir = tmp_path / "ws"
    (st_dir / ".undo_history").mkdir(parents=True, exist_ok=True)
    ws_dir.mkdir(parents=True, exist_ok=True)

    app = launcher_app.create_standalone_app(state_dir=str(st_dir), workspace=str(ws_dir), port=18997)
    pol = app.state.policy
    disp = app.state.dispatcher

    r1 = sr._collect_recovery_state(pol, limit=25, dispatcher=disp)
    assert calls[0] == 1
    r2 = sr._collect_recovery_state(pol, limit=25, dispatcher=disp)
    assert calls[0] == 1
    assert r1["snapshots"] == r2["snapshots"]

    # Touching `.undo_history/index.json` invalidates stat signature immediately
    (st_dir / ".undo_history" / "index.json").write_text(json.dumps({}), encoding="utf-8")
    _ = sr._collect_recovery_state(pol, limit=25, dispatcher=disp)
    assert calls[0] == 2

    # Verify `sync_portable_app_src` syncs existing `app_src` even under `direct_repo_mode` without writing to `.undo_history`
    fake_repo = tmp_path / "fake_repo"
    (fake_repo / "src" / "cosmos_mcp").mkdir(parents=True, exist_ok=True)
    (fake_repo / "src" / "cosmos_mcp" / "__init__.py").write_text('__version__ = "9.9.9"\n', encoding="utf-8")
    (fake_repo / "src" / "cosmos_mcp" / "new_mod.py").write_text("X = 1\n", encoding="utf-8")

    st_direct = tmp_path / "st_direct"
    (st_direct / "state").mkdir(parents=True, exist_ok=True)
    (st_direct / "app_src" / "cosmos_mcp").mkdir(parents=True, exist_ok=True)
    (st_direct / "app_src" / "cosmos_mcp" / "__init__.py").write_text('__version__ = "1.0.0"\n', encoding="utf-8")
    (st_direct / "app_src" / "cosmos_mcp" / "stale_old.py").write_text("OLD = 1\n", encoding="utf-8")
    (st_direct / "state" / "repo_source.json").write_text(
        json.dumps({"repo_src": str(fake_repo / "src"), "direct_repo_mode": True}),
        encoding="utf-8",
    )

    ret_p = bootstrap.sync_portable_app_src(st_direct, force_overwrite=True)
    assert ret_p == (fake_repo / "src").resolve()
    assert (st_direct / "app_src" / "cosmos_mcp" / "new_mod.py").is_file()
    assert not (st_direct / "app_src" / "cosmos_mcp" / "stale_old.py").exists()
    assert not (st_direct / ".undo_history" / "trash_index.json").exists()
