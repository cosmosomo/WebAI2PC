"""Cross-module load-bearing architecture contract matrices (Phase 0 Seat 2).

Guardrails enforced by this suite:
- Zero cross-module private imports (`0` `import _*` / `from ... import _*`).
- Zero monkeypatching of internal `cosmos_mcp.*` business functions or attributes.
- Real in-process ASGI / CLI / dispatcher stacks and local `127.0.0.1` loopback stubs.
- Covers Wave 1 ~ Wave 4 refactoring invariants and empirical red-light bug contracts
  (`Bug-1`, `Bug-3`, `Bug-4`, `Bug-6`, `D2`, and `Codex-12`).
"""
from __future__ import annotations

import ast
import asyncio
import base64
from contextlib import contextmanager
import datetime
import hashlib
import http.server
import io
import ipaddress
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import ssl
import struct
import sys
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
import zipfile

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
import pytest
from starlette.testclient import TestClient

from cosmos_mcp.capabilities.skills.market import MarketClient, MarketError, SSRFError
from cosmos_mcp.capabilities.skills.models import SkillsConfig
from cosmos_mcp.core import fs as core_fs
from cosmos_mcp.core import mindboard as core_mindboard
from cosmos_mcp.core import multimodal as core_multimodal
from cosmos_mcp.core import web as core_web
from cosmos_mcp.core.config import (
    LiveRuntimePolicy,
    load_config,
    load_encrypted_connection_password,
    register_active_server_pid,
    resolve_service_cfg_path,
    save_endpoint_secret,
)
from cosmos_mcp.core.fs import OfficeZipBombError
from cosmos_mcp.core.guard import WorkspaceGuard
from cosmos_mcp.launcher import cli as launcher_cli
from cosmos_mcp.launcher.app import create_standalone_app
from cosmos_mcp.launcher.cf_workers_gateway import (
    FRAME_REQ_END,
    FRAME_REQ_HEAD,
    FRAME_RES_END,
    FRAME_RES_HEAD,
    WorkersDevRelaySupervisor,
    pack_tunnel_frame,
    unpack_tunnel_frame,
)
from cosmos_mcp.launcher.tunnels import SrvUsSshTunnelSupervisor
from cosmos_mcp.protocol.oauth import validate_and_apply_remote_policy_update

# ---------------------------------------------------------------------------
# Static Golden Vectors (Contract-5: precomputed legacy v1 PBKDF2-CTR envelope)
# Key bytes = bytes.fromhex("42" * 32), AAD = "cosmos-vault-v1:pc"
# Plaintext = "Cosmos-Golden-V1-Pass!2026"
# ---------------------------------------------------------------------------
GOLDEN_V1_VAULT_KEY_HEX = "42" * 32
GOLDEN_V1_PLAINTEXT_PASSWORD = "Cosmos-Golden-V1-Pass!2026"
GOLDEN_V1_CONNECTION_ENC_DOC: Dict[str, Any] = {
    "v": 1,
    "alg": "pbkdf2-hmac-ctr-sha256",
    "salt": "EREREREREREREREREREREQ",
    "nonce": "IiIiIiIiIiIiIiIiIiIiIg",
    "ct": "y3I9nVsA-gVJ1PnadAfPEoYUEwNnONDaGrw",
    "tag": "91835861e00b1684f3249e69d74ee4a33e2bbae3339d79257161257fe090dae0",
}

TINY_1X1_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)

# Process-wide lightweight CPython audit hook router (zero monkeypatch)
_ACTIVE_SKILL_SCAN_SINK: Optional[Callable[[str, Tuple[Any, ...]], None]] = None


def _global_audit_router(event: str, args: Tuple[Any, ...]) -> None:
    sink = _ACTIVE_SKILL_SCAN_SINK
    if sink is not None:
        sink(event, args)


sys.addaudithook(_global_audit_router)


@contextmanager
def _suppress_exc() -> Iterator[None]:
    try:
        yield
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Meta-hygiene self-check: guarantee 0 private imports & 0 internal monkeypatch
# ---------------------------------------------------------------------------
def test_self_hygiene_zero_private_imports_and_zero_internal_monkeypatch() -> None:
    src = Path(__file__).read_text(encoding="utf-8")
    tree = ast.parse(src, filename=__file__)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                assert not any(p.startswith("_") for p in parts), f"Forbidden private import: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            mod_parts = [p for p in (node.module or "").split(".") if p and p != "__future__"]
            assert not any(p.startswith("_") for p in mod_parts), f"Forbidden private module: {node.module}"
            for alias in node.names:
                assert not alias.name.startswith("_"), f"Forbidden private symbol import: {alias.name}"
        elif isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id == "monkeypatch" and node.attr == "setattr":
                raise AssertionError("monkeypatch.setattr is forbidden in architecture contract matrix")


# ===========================================================================
# Contract-1: Four-Surface Control Plane State Transitions & L1 Teardown Matrix
# (Guards A1 + A2; empirically catches Bug-1)
# ===========================================================================
@contextmanager
def _standalone_control_plane_ctx(
    tmp_path: Path,
    *,
    name: str,
    tier: str = "L4",
) -> Iterator[Tuple[Any, TestClient, TestClient, Path, Path, str, str, int]]:
    st_dir = tmp_path / f"st_{name}"
    ws_dir = tmp_path / f"ws_{name}"
    ws_dir.mkdir(parents=True, exist_ok=True)
    (st_dir / "config").mkdir(parents=True, exist_ok=True)
    for rel_venv_py in (Path(".venv") / "Scripts" / "python.exe", Path(".venv") / "bin" / "python"):
        vp = st_dir / rel_venv_py
        vp.parent.mkdir(parents=True, exist_ok=True)
        vp.write_bytes(b"")
    (ws_dir / "sample.py").write_text("class Engine:\n    def run(self) -> int:\n        return 7\n", encoding="utf-8")

    port = 18931
    (st_dir / "config" / "service.json").write_text(
        json.dumps(
            {
                "port": -1,
                "tunnel_mode": "local",
                "permission_tier": "tier4_full_power",
                "python_path": sys.executable,
                "workspace": str(ws_dir),
                "workspace_roots": [str(ws_dir)],
            }
        ),
        encoding="utf-8",
    )

    app = create_standalone_app(
        state_dir=str(st_dir),
        workspace=str(ws_dir),
        tier=tier,
        prefix="pc",
        tunnel_mode="local",
        port=port,
    )
    for mirror_rel in (Path("config") / "service.json", Path("state") / "service.json", Path("config.json")):
        mp = st_dir / mirror_rel
        if mp.is_file():
            doc_m = json.loads(mp.read_text(encoding="utf-8"))
            doc_m["port"] = -1
            doc_m["tunnel_mode"] = "local"
            doc_m["python_path"] = sys.executable
            mp.write_text(json.dumps(doc_m), encoding="utf-8")
    owner_pw = load_encrypted_connection_password(st_dir, prefix="pc")
    origin = f"http://127.0.0.1:{port}"
    try:
        with TestClient(app, base_url=origin, client=("127.0.0.1", 52100)) as client:
            # Stop background 80ms polling thread after lifespan boot so `kill_watchdog.poll_once()` is deterministic
            app.state.kill_watchdog.stop()
            state_doc = client.get("/api/studio/state").json()
            csrf = str(state_doc.get("csrf_token") or state_doc.get("csrf") or "")
            fresh_client = TestClient(app, base_url=origin, client=("127.0.0.1", 52200))
            yield app, client, fresh_client, st_dir, ws_dir, owner_pw, csrf, port
    finally:
        with _suppress_exc():
            app.state.proc_mgr.kill_all_active_commands(
                reason="test_cleanup",
                include_persisted_bg=True,
                prefix_filter="",
            )
        with _suppress_exc():
            app.state.kill_watchdog.stop()


@pytest.fixture(scope="module")
def shared_control_plane_env(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Dict[str, Any]]:
    base = tmp_path_factory.mktemp("c1_control_plane")
    with _standalone_control_plane_ctx(base, name="shared", tier="L4") as (
        app,
        client,
        fresh_client,
        st_dir,
        ws_dir,
        owner_pw,
        csrf,
        port,
    ):
        yield {
            "app": app,
            "client": client,
            "fresh_client": fresh_client,
            "st_dir": st_dir,
            "ws_dir": ws_dir,
            "owner_pw": owner_pw,
            "csrf": csrf,
            "port": port,
            "origin": f"http://127.0.0.1:{port}",
        }


@pytest.mark.parametrize(
    "surface,use_custom_tool_prefix",
    [
        pytest.param("cli_main", False, id="cli-main-default-prefix"),
        pytest.param("studio_http", True, id="studio-http-custom-prefix"),
        pytest.param("local_admin", True, id="local-admin-custom-prefix"),
        pytest.param(
            "remote_admin_http",
            True,
            id="remote-admin-http-custom-prefix",
            marks=pytest.mark.xfail(
                strict=True,
                raises=AssertionError,
                reason="Bug-1: remote policy L1 downgrade misses active command teardown (closes in Wave 3 A2)",
            ),
        ),
    ],
)
def test_contract1_l4_to_l1_downgrade_tears_down_active_bg_commands(
    shared_control_plane_env: Dict[str, Any],
    capsys: pytest.CaptureFixture[str],
    surface: str,
    use_custom_tool_prefix: bool,
) -> None:
    app = shared_control_plane_env["app"]
    client: TestClient = shared_control_plane_env["client"]
    st_dir: Path = shared_control_plane_env["st_dir"]
    ws_dir: Path = shared_control_plane_env["ws_dir"]
    owner_pw: str = shared_control_plane_env["owner_pw"]
    csrf: str = shared_control_plane_env["csrf"]
    origin: str = shared_control_plane_env["origin"]
    disp = app.state.dispatcher

    eff_tool_pfx = "desk" if use_custom_tool_prefix else "pc"
    app.state.policy.refresh()
    if app.state.policy.tool_prefix != eff_tool_pfx:
        app.state.policy.persist_changes(tier_key="tier4_full_power", tool_prefix=eff_tool_pfx)
        app.state.provider.tool_prefix = eff_tool_pfx
    elif app.state.policy.tier_key != "tier4_full_power":
        if surface == "cli_main":
            app.state.policy.persist_changes(tier_key="tier4_full_power")
        else:
            app.state.policy.apply_direct(tier_key="tier4_full_power")
    assert app.state.policy.tier_key == "tier4_full_power"

    ready_marker = ws_dir / f".active_cmd_ready_{surface}"
    ready_marker.unlink(missing_ok=True)
    py_tool = f"{eff_tool_pfx}_run_python"
    sleep_dur = 0.34 if surface == "remote_admin_http" else 20.0
    py_code = (
        f"import pathlib, time\n"
        f"pathlib.Path({str(ready_marker)!r}).write_text('ready', encoding='utf-8')\n"
        f"time.sleep({sleep_dur})\n"
    )
    worker_res: List[Tuple[Dict[str, Any], bool]] = []

    def _run_inflight_cmd() -> None:
        worker_res.append(
            asyncio.run(
                disp.call_tool_raw(
                    py_tool,
                    {"code": py_code, "python_path": sys.executable, "timeout_seconds": 20},
                )
            )
        )

    worker = threading.Thread(target=_run_inflight_cmd, daemon=True)
    worker.start()
    t_wait_ready = time.monotonic() + 4.0
    while not ready_marker.is_file() and time.monotonic() < t_wait_ready:
        time.sleep(0.015)
    assert ready_marker.is_file(), f"Active subprocess failed to start on {surface}"

    cmd_confirmed_dead = False
    try:
        if surface == "studio_http":
            resp = client.post(
                "/api/studio/tools-safety",
                json={"tier": "L1", "csrf": csrf},
                headers={"Origin": origin},
            )
            assert resp.status_code == 200, resp.text
        elif surface == "local_admin":
            resp = client.post(
                "/local-admin/permissions",
                json={"tier": "L1", "csrf": csrf},
                headers={"Origin": origin},
            )
            assert resp.status_code == 200, resp.text
        elif surface == "cli_main":
            capsys.readouterr()
            rc = launcher_cli.main(
                ["permissions", "--state-dir", str(st_dir), "--mode", "local", "--tier", "L1", "--json"]
            )
            cli_out = json.loads(capsys.readouterr().out)
            assert rc == 0 and cli_out["ok"] is True
            app.state.kill_watchdog.poll_once()
        elif surface == "remote_admin_http":
            resp = client.post(
                "/remote-admin/policy",
                json={"tier": "L1", "owner_password": owner_pw},
                headers={"Origin": origin},
            )
            assert resp.status_code == 200, resp.text
        else:
            raise ValueError(f"Unknown surface: {surface}")

        app.state.policy.refresh()
        assert app.state.policy.tier_key == "tier1_readonly"
        disk_cfg = load_config(st_dir, prefix="pc")
        assert disk_cfg.get("permission_tier") == "tier1_readonly"

        worker.join(timeout=0.04 if surface == "remote_admin_http" else 2.0)
        cmd_confirmed_dead = not worker.is_alive()
        assert cmd_confirmed_dead, (
            f"Active in-flight subprocess ({py_tool}) survived L4 -> L1 downgrade on surface={surface!r}"
        )
    finally:
        ready_marker.unlink(missing_ok=True)
        if not cmd_confirmed_dead:
            worker.join(timeout=0.8)
            if worker.is_alive():
                app.state.proc_mgr.kill_all_active_commands(
                    reason="post_case_cleanup",
                    include_persisted_bg=True,
                    prefix_filter="",
                )
                worker.join(timeout=2.0)


@pytest.mark.parametrize(
    "surface",
    [
        pytest.param("local_admin", id="cas-local-admin"),
        pytest.param("cli_main", id="cas-cli-main"),
        pytest.param(
            "remote_admin_http",
            id="cas-remote-admin-http",
            marks=pytest.mark.xfail(
                strict=True,
                raises=AssertionError,
                reason="Bug-1: remote policy endpoint ignores expected_policy_revision CAS conflict (closes in Wave 3 A2)",
            ),
        ),
    ],
)
def test_contract1_expected_policy_revision_cas_conflict(
    shared_control_plane_env: Dict[str, Any],
    capsys: pytest.CaptureFixture[str],
    surface: str,
) -> None:
    app = shared_control_plane_env["app"]
    client: TestClient = shared_control_plane_env["client"]
    st_dir: Path = shared_control_plane_env["st_dir"]
    owner_pw: str = shared_control_plane_env["owner_pw"]
    csrf: str = shared_control_plane_env["csrf"]
    origin: str = shared_control_plane_env["origin"]

    app.state.policy.refresh()
    if app.state.policy.tool_prefix != "pc":
        app.state.policy.persist_changes(tier_key="tier4_full_power", tool_prefix="pc")
        app.state.provider.tool_prefix = "pc"
    elif app.state.policy.tier_key != "tier4_full_power":
        app.state.policy.persist_changes(tier_key="tier4_full_power")
    cur_rev = int(app.state.policy.policy_revision)
    stale_rev = cur_rev + 999

    try:
        if surface == "local_admin":
            resp = client.post(
                "/local-admin/permissions",
                json={
                    "tier": "L2",
                    "owner_password": owner_pw,
                    "csrf": csrf,
                    "expected_policy_revision": stale_rev,
                },
                headers={"Origin": origin},
            )
            assert resp.status_code == 409, resp.text
            assert resp.json().get("error_code") == "ERR_POLICY_REVISION_CONFLICT"
        elif surface == "cli_main":
            capsys.readouterr()
            rc = launcher_cli.main(
                [
                    "permissions",
                    "--state-dir",
                    str(st_dir),
                    "--tier",
                    "L2",
                    "--expected-policy-revision",
                    str(stale_rev),
                    "--json",
                ]
            )
            err_doc = json.loads(capsys.readouterr().out)
            assert rc == 3
            assert err_doc.get("error_code") == "ERR_POLICY_REVISION_CONFLICT"
        elif surface == "remote_admin_http":
            resp = client.post(
                "/remote-admin/policy",
                json={"tier": "L2", "owner_password": owner_pw, "expected_policy_revision": stale_rev},
                headers={"Origin": origin},
            )
            assert resp.status_code == 409, (
                f"Expected 409 ERR_POLICY_REVISION_CONFLICT on /remote-admin/policy, got {resp.status_code}: {resp.text}"
            )

        app.state.policy.refresh()
        assert app.state.policy.tier_key == "tier4_full_power"
    finally:
        client.cookies.clear()


@pytest.mark.parametrize(
    "surface",
    [
        pytest.param("studio_http", id="lockout-studio-http"),
        pytest.param("local_admin", id="lockout-local-admin"),
        pytest.param("remote_admin_http", id="lockout-remote-admin-http"),
    ],
)
def test_contract1_wrong_password_bucket_lockout(
    shared_control_plane_env: Dict[str, Any],
    surface: str,
) -> None:
    app = shared_control_plane_env["app"]
    st_store = app.state.store
    owner_pw: str = shared_control_plane_env["owner_pw"]
    csrf: str = shared_control_plane_env["csrf"]
    origin: str = shared_control_plane_env["origin"]

    app.state.policy.refresh()
    if app.state.policy.tier_key != "tier4_full_power" or app.state.policy.tool_prefix != "pc":
        app.state.policy.persist_changes(tier_key="tier4_full_power", tool_prefix="pc")

    def _clear_buckets() -> None:
        conn = st_store.connect()
        try:
            with conn:
                conn.execute("DELETE FROM records WHERE kind='rate_guard'")
        finally:
            conn.close()

    _clear_buckets()
    for _ in range(6):
        st_store.record_global_auth_result(False, max_failures=8, window_sec=30, lockout_sec=60)
    fresh_client: TestClient = shared_control_plane_env["fresh_client"]
    fresh_client.cookies.clear()
    try:
        statuses: List[int] = []
        for idx in range(9):
            bad_pw = f"wrong-pass-{idx}"
            if surface == "studio_http":
                r = fresh_client.post(
                    "/api/studio/tools-safety",
                    json={"tier": "L2", "owner_password": bad_pw, "csrf": csrf},
                    headers={"Origin": origin},
                )
            elif surface == "local_admin":
                r = fresh_client.post(
                    "/local-admin/permissions",
                    json={"action": "set_keep_awake", "keep_awake": False, "owner_password": bad_pw, "csrf": csrf},
                    headers={"Origin": origin},
                )
            else:
                r = fresh_client.post(
                    "/remote-admin/policy",
                    json={"tier": "L2", "owner_password": bad_pw},
                    headers={"Origin": origin},
                )
            statuses.append(r.status_code)
            if r.status_code == 429:
                break

        assert 403 in statuses, f"Expected initial 403 before lockout on {surface}, got {statuses}"
        assert 429 in statuses, f"Expected brute-force 429 lockout on {surface}, got {statuses}"

        # Even valid owner_password must remain blocked (429) while bucket/global cooldown is active
        if surface == "studio_http":
            r_after = fresh_client.post(
                "/api/studio/tools-safety",
                json={"tier": "L2", "owner_password": owner_pw, "csrf": csrf},
                headers={"Origin": origin},
            )
        elif surface == "local_admin":
            r_after = fresh_client.post(
                "/local-admin/permissions",
                json={"action": "set_keep_awake", "keep_awake": False, "owner_password": owner_pw, "csrf": csrf},
                headers={"Origin": origin},
            )
        else:
            r_after = fresh_client.post(
                "/remote-admin/policy",
                json={"tier": "L2", "owner_password": owner_pw},
                headers={"Origin": origin},
            )
        assert r_after.status_code == 429
    finally:
        _clear_buckets()


# ===========================================================================
# Contract-2: Multi-Channel Public Inbound Admin Path Firewall Matrix
# (Guards B2; empirically catches Bug-4)
# ===========================================================================
@pytest.fixture(scope="module")
def inbound_firewall_rig(
    tmp_path_factory: pytest.TempPathFactory,
    shared_control_plane_env: Dict[str, Any],
) -> Iterator[Dict[str, Any]]:
    root = tmp_path_factory.mktemp("c2_firewall")
    ws = root / "ws"
    ws.mkdir()
    ep_secret = "tok1234567890abcdef"

    upstream_hits: List[str] = []

    class UpstreamHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            upstream_hits.append(self.path)
            body = f"UPSTREAM_ADMIN_LEAK:{self.path}".encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: Any) -> None:
            pass

    up_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), UpstreamHandler)
    up_port = int(up_srv.server_address[1])
    threading.Thread(target=up_srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    # Channel 1: SSH local ingress shim via public `SrvUsSshTunnelSupervisor.build_command()`
    st_ssh = root / "st_ssh"
    ssh_sup = SrvUsSshTunnelSupervisor(local_port=up_port, state_root=st_ssh)
    ssh_cmd = ssh_sup.build_command()
    shim_port = int(ssh_cmd[ssh_cmd.index("-R") + 1].rsplit(":", 1)[1])

    # Channel 2: Workers relay supervisor via real local RFC 6455 WebSocket server
    ws_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    ws_srv.bind(("127.0.0.1", 0))
    ws_srv.listen(4)
    ws_port = int(ws_srv.getsockname()[1])
    ws_ready = threading.Event()
    ws_peer_box: List[socket.socket] = []

    def _accept_ws() -> None:
        conn, _ = ws_srv.accept()
        conn.settimeout(3.0)
        req_b = b""
        while b"\r\n\r\n" not in req_b:
            chunk = conn.recv(4096)
            if not chunk:
                return
            req_b += chunk
        sec_key = ""
        for ln in req_b.decode("latin-1").split("\r\n"):
            if ln.lower().startswith("sec-websocket-key:"):
                sec_key = ln.split(":", 1)[1].strip()
        accept_tok = base64.b64encode(
            hashlib.sha1((sec_key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        handshake = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept_tok}\r\n\r\n"
        ).encode("ascii")
        conn.sendall(handshake)
        ws_peer_box.append(conn)
        ws_ready.set()

    threading.Thread(target=_accept_ws, daemon=True).start()
    st_workers = root / "st_workers"
    workers_sup = WorkersDevRelaySupervisor(
        f"http://127.0.0.1:{ws_port}/u/{ep_secret}",
        "workers_secret_test_token_1234",
        up_port,
        st_workers,
    )
    workers_sup.start(wait_connected_timeout_sec=3.0)
    assert ws_ready.wait(timeout=3.0), "WorkersDevRelaySupervisor failed to connect to local WS stub"

    # Channel 3: GatewayContextASGI mounted on standalone app with Cloudflare tunnel headers
    st_asgi = root / "st_asgi"
    (st_asgi / "secrets").mkdir(parents=True, exist_ok=True)
    for rel_venv_py in (Path(".venv") / "Scripts" / "python.exe", Path(".venv") / "bin" / "python"):
        vp = st_asgi / rel_venv_py
        vp.parent.mkdir(parents=True, exist_ok=True)
        vp.write_bytes(b"")
    src_sec_dir = Path(shared_control_plane_env["st_dir"]) / "secrets"
    if src_sec_dir.is_dir():
        for sec_item in src_sec_dir.iterdir():
            if sec_item.is_file():
                shutil.copy2(sec_item, st_asgi / "secrets" / sec_item.name)
    save_endpoint_secret(st_asgi, ep_secret, prefix="pc")
    asgi_app = create_standalone_app(
        state_dir=str(st_asgi),
        workspace=str(ws),
        tier="L3",
        public_url=f"https://demo.trycloudflare.com/u/{ep_secret}",
        tunnel_mode="cloudflare",
        port=18939,
    )

    req_seq = [0]

    def _send_ws_frame(sock: socket.socket, payload: bytes) -> None:
        ln = len(payload)
        hdr = bytes([0x82, ln]) if ln < 126 else (bytes([0x82, 126]) + struct.pack("!H", ln))
        sock.sendall(hdr + payload)

    def _recv_ws_frame(sock: socket.socket) -> bytes:
        def _read_exact(n: int) -> bytes:
            buf = b""
            while len(buf) < n:
                ch = sock.recv(n - len(buf))
                if not ch:
                    raise EOFError("WS connection closed unexpectedly")
                buf += ch
            return buf

        b0, b1 = _read_exact(2)
        opcode = b0 & 0x0F
        masked = (b1 & 0x80) != 0
        length = b1 & 0x7F
        if length == 126:
            length = struct.unpack("!H", _read_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", _read_exact(8))[0]
        mask_key = _read_exact(4) if masked else b""
        data = bytearray(_read_exact(length))
        if masked:
            for idx in range(length):
                data[idx] ^= mask_key[idx & 3]
        if opcode == 0x09:
            sock.sendall(bytes([0x8A, len(data)]) + bytes(data))
            return _recv_ws_frame(sock)
        return bytes(data)

    def _probe_workers(raw_path: str) -> Tuple[int, str]:
        req_seq[0] += 1
        rid = req_seq[0].to_bytes(16, "big")
        ws_sock = ws_peer_box[0]
        head_doc = {"method": "GET", "path_qs": raw_path, "headers": [["host", "demo.workers.dev"]]}
        _send_ws_frame(ws_sock, pack_tunnel_frame(FRAME_REQ_HEAD, rid, json.dumps(head_doc).encode("utf-8")))
        _send_ws_frame(ws_sock, pack_tunnel_frame(FRAME_REQ_END, rid, b""))
        status_code = 0
        body_parts: List[bytes] = []
        while True:
            raw_msg = _recv_ws_frame(ws_sock)
            ftype, frid, fpay = unpack_tunnel_frame(raw_msg)
            if frid != rid:
                continue
            if ftype == FRAME_RES_HEAD:
                status_code = int(json.loads(fpay.decode("utf-8"))["status"])
            elif ftype == FRAME_RES_END:
                break
            else:
                body_parts.append(fpay)
        return status_code, b"".join(body_parts).decode("utf-8", errors="replace")

    def _probe_ssh_shim(raw_path: str) -> Tuple[int, str]:
        with socket.create_connection(("127.0.0.1", shim_port), timeout=2.0) as sock:
            req_raw = f"GET {raw_path} HTTP/1.1\r\nHost: demo.srv.us\r\nConnection: close\r\n\r\n"
            sock.sendall(req_raw.encode("ascii"))
            chunks: List[bytes] = []
            while True:
                part = sock.recv(4096)
                if not part:
                    break
                chunks.append(part)
        full = b"".join(chunks)
        head_b, _, body_b = full.partition(b"\r\n\r\n")
        status_line = head_b.split(b"\r\n", 1)[0].decode("latin-1")
        return int(status_line.split()[1]), body_b.decode("utf-8", errors="replace")

    asgi_app.state.kill_watchdog.stop()
    asgi_client = TestClient(
        asgi_app,
        base_url="https://demo.trycloudflare.com",
        client=("203.0.113.19", 53000),
    )
    try:
        yield {
            "upstream_hits": upstream_hits,
            "probe_ssh_shim": _probe_ssh_shim,
            "probe_workers": _probe_workers,
            "asgi_client": asgi_client,
        }
    finally:
        asgi_app.state.kill_watchdog.stop()
        for s in ws_peer_box:
            with _suppress_exc():
                s.shutdown(socket.SHUT_RDWR)
            with _suppress_exc():
                s.close()
        with _suppress_exc():
            ws_srv.close()
        workers_sup.stop()
        ssh_sup.stop()
        up_srv.shutdown()
        up_srv.server_close()


def _build_contract2_cases() -> List[Any]:
    paths = (
        "/studio",
        "//studio",
        "///api/studio/state",
        "/%2fstudio",
        "/u/tok1234567890abcdef//local-admin",
        "/_cosmos_node",
        "/u/tok1234567890abcdef/_cosmos_node",
    )
    known_bug4_divergences: Dict[Tuple[str, str], str] = {
        ("ssh_shim", "//studio"): (
            "Bug-4: SSH ingress shim posixpath.normpath preserves leading '//' and leaks //studio (closes in Wave 4 B2)"
        ),
        ("ssh_shim", "/%2fstudio"): (
            "Bug-4: SSH ingress shim decodes /%2fstudio to //studio without collapsing '//' (closes in Wave 4 B2)"
        ),
        ("ssh_shim", "/u/tok1234567890abcdef//local-admin"): (
            "Bug-4: SSH ingress shim misses /u/<tenant> prefix stripping before admin check (closes in Wave 4 B2)"
        ),
        ("ssh_shim", "/u/tok1234567890abcdef/_cosmos_node"): (
            "Bug-4: SSH ingress shim misses /u/<tenant>/_cosmos_node internal route block (closes in Wave 4 B2)"
        ),
        ("gateway_asgi", "/u/tok1234567890abcdef/_cosmos_node"): (
            "Bug-4: GatewayContextASGI forwards /u/<secret>/_cosmos_node to node handler (401) instead of tunnel 403/404 block (closes in Wave 4 B2)"
        ),
    }
    cases: List[Any] = []
    for ch in ("workers_relay", "ssh_shim", "gateway_asgi"):
        for p in paths:
            reason = known_bug4_divergences.get((ch, p))
            marks = (pytest.mark.xfail(strict=True, raises=AssertionError, reason=reason),) if reason else ()
            cases.append(pytest.param(ch, p, marks=marks, id=f"{ch}:{p}"))
    return cases


@pytest.mark.parametrize("channel,raw_path", _build_contract2_cases())
def test_contract2_public_inbound_admin_firewall_matrix(
    inbound_firewall_rig: Dict[str, Any],
    channel: str,
    raw_path: str,
) -> None:
    inbound_firewall_rig["upstream_hits"].clear()

    if channel == "workers_relay":
        status_code, body_text = inbound_firewall_rig["probe_workers"](raw_path)
    elif channel == "ssh_shim":
        status_code, body_text = inbound_firewall_rig["probe_ssh_shim"](raw_path)
    elif channel == "gateway_asgi":
        resp = inbound_firewall_rig["asgi_client"].get(
            raw_path,
            headers={
                "Host": "demo.trycloudflare.com",
                "Cf-Ray": "89abcdef01234567-LAX",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-For": "203.0.113.19",
            },
            follow_redirects=False,
        )
        status_code, body_text = resp.status_code, resp.text
    else:
        raise ValueError(f"Unknown channel: {channel}")

    assert "UPSTREAM_ADMIN_LEAK" not in body_text, (
        f"Channel {channel!r} leaked malformed admin path {raw_path!r} directly to local upstream!"
    )
    assert status_code in (403, 404), (
        f"Channel {channel!r} failed to block {raw_path!r} with 403/404 (got HTTP {status_code}: {body_text[:120]})"
    )


# ===========================================================================
# Contract-3: Local 127.0.0.1 Controlled Outbound Transport & Fake-IP Matrix
# (Guards B1; empirically catches Bug-3 without `_mock_http`)
# ===========================================================================
@pytest.fixture(scope="module")
def loopback_tls_and_proxy_rig(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Dict[str, Any]]:
    root = tmp_path_factory.mktemp("c3_net")
    ws = root / "ws"
    ws.mkdir()

    priv_key = ec.generate_private_key(ec.SECP256R1())
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "skills.sh")])
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(priv_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now_utc - datetime.timedelta(days=1))
        .not_valid_after(now_utc + datetime.timedelta(days=2))
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName("skills.sh"),
                    x509.DNSName("www.skills.sh"),
                    x509.DNSName("docs.example.test"),
                    x509.IPAddress(ipaddress.IPv4Address("127.0.0.1")),
                ]
            ),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(priv_key, hashes.SHA256())
    )
    cert_pem = root / "loopback_ca.pem"
    key_pem = root / "loopback_key.pem"
    cert_pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_pem.write_bytes(
        priv_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )

    class ControlledTlsHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.startswith("/api/search"):
                if "q=redir_http" in self.path:
                    self.send_response(302)
                    self.send_header("Location", "http://skills.sh/plain-downgrade")
                    self.end_headers()
                    return
                if "q=redir_private" in self.path:
                    self.send_response(302)
                    self.send_header("Location", "https://10.0.0.8/internal-admin")
                    self.end_headers()
                    return
                payload = {
                    "skills": [
                        {
                            "id": "cosmos/loopback-skill",
                            "name": "loopback-skill",
                            "source": "cosmos/repo",
                            "skillId": "loopback-skill",
                            "installs": 42,
                        }
                    ]
                }
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            elif self.path == "/redir-private":
                self.send_response(302)
                self.send_header("Location", "https://10.0.0.8/internal")
                self.end_headers()
            elif self.path == "/redir-loopback-http":
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:8096/api/studio/state")
                self.end_headers()
            else:
                raw = b"<html><title>Loopback OK</title><body>Controlled FakeIP Payload</body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        def log_message(self, *_args: Any) -> None:
            pass

    tls_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ControlledTlsHandler)
    srv_ssl = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv_ssl.load_cert_chain(certfile=str(cert_pem), keyfile=str(key_pem))
    tls_srv.socket = srv_ssl.wrap_socket(tls_srv.socket, server_side=True)
    tls_port = int(tls_srv.server_address[1])
    threading.Thread(target=tls_srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def _pipe_sockets(src_s: socket.socket, dst_s: socket.socket) -> None:
        try:
            while True:
                buf = src_s.recv(16384)
                if not buf:
                    break
                dst_s.sendall(buf)
        except OSError:
            pass
        finally:
            for s in (src_s, dst_s):
                with _suppress_exc():
                    s.shutdown(socket.SHUT_RDWR)
                with _suppress_exc():
                    s.close()

    socks_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    socks_srv.bind(("127.0.0.1", 0))
    socks_srv.listen(16)
    socks_port = int(socks_srv.getsockname()[1])

    http_proxy_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    http_proxy_srv.bind(("127.0.0.1", 0))
    http_proxy_srv.listen(16)
    http_proxy_port = int(http_proxy_srv.getsockname()[1])

    stop_ev = threading.Event()

    def _handle_socks5(cli: socket.socket) -> None:
        try:
            cli.settimeout(3.0)
            head = cli.recv(2)
            if len(head) < 2:
                cli.close()
                return
            cli.recv(head[1])
            cli.sendall(b"\x05\x00")
            req = cli.recv(4)
            atyp = req[3]
            if atyp == 0x01:
                cli.recv(4)
            elif atyp == 0x03:
                dlen = cli.recv(1)[0]
                cli.recv(dlen)
            elif atyp == 0x04:
                cli.recv(16)
            cli.recv(2)
            up = socket.create_connection(("127.0.0.1", tls_port), timeout=3.0)
            cli.sendall(b"\x05\x00\x00\x01\x7f\x00\x00\x01" + struct.pack("!H", tls_port))
            threading.Thread(target=_pipe_sockets, args=(cli, up), daemon=True).start()
            threading.Thread(target=_pipe_sockets, args=(up, cli), daemon=True).start()
        except Exception:
            with _suppress_exc():
                cli.close()

    def _handle_http_connect(cli: socket.socket) -> None:
        try:
            cli.settimeout(3.0)
            buf = b""
            while b"\r\n\r\n" not in buf and len(buf) < 8192:
                ch = cli.recv(2048)
                if not ch:
                    cli.close()
                    return
                buf += ch
            up = socket.create_connection(("127.0.0.1", tls_port), timeout=3.0)
            cli.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            threading.Thread(target=_pipe_sockets, args=(cli, up), daemon=True).start()
            threading.Thread(target=_pipe_sockets, args=(up, cli), daemon=True).start()
        except Exception:
            with _suppress_exc():
                cli.close()

    def _accept_loop(srv: socket.socket, handler: Callable[[socket.socket], None]) -> None:
        srv.settimeout(0.2)
        while not stop_ev.is_set():
            try:
                c, _ = srv.accept()
                threading.Thread(target=handler, args=(c,), daemon=True).start()
            except socket.timeout:
                continue
            except OSError:
                break

    threading.Thread(target=_accept_loop, args=(socks_srv, _handle_socks5), daemon=True).start()
    threading.Thread(target=_accept_loop, args=(http_proxy_srv, _handle_http_connect), daemon=True).start()

    try:
        yield {
            "root": root,
            "ws": ws,
            "cert_pem": cert_pem,
            "socks_proxy_url": f"socks5://127.0.0.1:{socks_port}",
            "http_proxy_url": f"http://127.0.0.1:{http_proxy_port}",
        }
    finally:
        stop_ev.set()
        with _suppress_exc():
            socks_srv.close()
        with _suppress_exc():
            http_proxy_srv.close()
        tls_srv.shutdown()
        tls_srv.server_close()


@contextmanager
def _controlled_os_dns_and_ca(cert_pem: Path, resolved_ip: str) -> Iterator[None]:
    orig_getaddrinfo = socket.getaddrinfo
    orig_ssl_cert = os.environ.get("SSL_CERT_FILE")

    def _stub_getaddrinfo(
        host: Any,
        port: Any,
        family: int = 0,
        type: int = 0,
        proto: int = 0,
        flags: int = 0,
    ) -> Any:
        h = str(host or "").strip().lower()
        if h in ("127.0.0.1", "localhost", "::1"):
            return orig_getaddrinfo(host, port, family, type, proto, flags)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (resolved_ip, int(port or 443)))]

    os.environ["SSL_CERT_FILE"] = str(cert_pem)
    socket.getaddrinfo = _stub_getaddrinfo  # type: ignore[assignment]
    try:
        yield
    finally:
        socket.getaddrinfo = orig_getaddrinfo  # type: ignore[assignment]
        if orig_ssl_cert is None:
            os.environ.pop("SSL_CERT_FILE", None)
        else:
            os.environ["SSL_CERT_FILE"] = orig_ssl_cert


@pytest.mark.parametrize(
    "client_kind,scenario",
    [
        pytest.param("core_web", "private_ip_direct", id="core_web:block-private-ip"),
        pytest.param("market_client", "private_ip_direct", id="market_client:block-private-ip"),
        pytest.param("core_web", "redirect_to_private_or_downgrade", id="core_web:block-unsafe-redirect"),
        pytest.param("market_client", "redirect_to_private_or_downgrade", id="market_client:block-unsafe-redirect"),
        pytest.param("core_web", "fake_ip_with_local_socks5_proxy", id="core_web:fakeip-198-18-0-55-socks5"),
        pytest.param(
            "market_client",
            "fake_ip_with_local_socks5_proxy",
            id="market_client:fakeip-198-18-0-55-socks5",
            marks=pytest.mark.xfail(
                strict=True,
                raises=SSRFError,
                reason="Bug-3: real MarketClient blocks 198.18.0.55 Clash Fake-IP with SSRFError and drops SOCKS5 proxy (closes in Wave 4 B1)",
            ),
        ),
    ],
)
def test_contract3_outbound_ssrf_redirect_and_fakeip_matrix(
    loopback_tls_and_proxy_rig: Dict[str, Any],
    client_kind: str,
    scenario: str,
) -> None:
    cert_pem: Path = loopback_tls_and_proxy_rig["cert_pem"]
    ws: Path = loopback_tls_and_proxy_rig["ws"]
    root: Path = loopback_tls_and_proxy_rig["root"]
    socks_proxy: str = loopback_tls_and_proxy_rig["socks_proxy_url"]
    http_proxy: str = loopback_tls_and_proxy_rig["http_proxy_url"]

    if scenario == "private_ip_direct":
        with _controlled_os_dns_and_ca(cert_pem, "10.0.0.8"):
            if client_kind == "core_web":
                res = core_web.fetch_public_page("https://docs.example.test/doc", proxy_url="")
                assert res["ok"] is False
                assert res.get("blocked_by_ssrf_guard") is True
            else:
                mc = MarketClient(SkillsConfig(workspace_roots=[str(ws)], state_root=root / "st_m_priv", proxy_url=""))
                assert mc.config.http_transport is None
                with pytest.raises(SSRFError):
                    mc.discover("python", sources=["skills_sh"], limit=3)

    elif scenario == "redirect_to_private_or_downgrade":
        with _controlled_os_dns_and_ca(cert_pem, "198.18.0.55"):
            if client_kind == "core_web":
                r_lb = core_web.fetch_public_page("https://docs.example.test/redir-loopback-http", proxy_url=socks_proxy)
                assert r_lb["ok"] is False and r_lb.get("blocked_by_ssrf_guard") is True
            else:
                mc = MarketClient(
                    SkillsConfig(workspace_roots=[str(ws)], state_root=root / "st_m_redir", proxy_url=http_proxy)
                )
                assert mc.config.http_transport is None
                with pytest.raises((SSRFError, MarketError)):
                    mc.discover("redir_private", sources=["skills_sh"], limit=3)

    elif scenario == "fake_ip_with_local_socks5_proxy":
        with _controlled_os_dns_and_ca(cert_pem, "198.18.0.55"):
            if client_kind == "core_web":
                res = core_web.fetch_public_page("https://docs.example.test/ok", proxy_url=socks_proxy)
                assert res["ok"] is True, res
                assert "Controlled FakeIP Payload" in str(res.get("content") or "")
            else:
                mc = MarketClient(
                    SkillsConfig(workspace_roots=[str(ws)], state_root=root / "st_m_fakeip", proxy_url=socks_proxy)
                )
                assert mc.config.http_transport is None
                disc = mc.discover("python", sources=["skills_sh"], limit=3)
                cands = disc.get("candidates") if isinstance(disc, dict) else disc
                assert cands and len(cands) >= 1, f"Expected real MarketClient Fake-IP + SOCKS5 success, got {disc}"


# ===========================================================================
# Contract-4: OOXML Zip Bomb All-Entry-Points Protection Matrix
# (Guards D1; empirically catches Bug-6 in <0.1s without exhausting RAM)
# ===========================================================================
@pytest.fixture(scope="module")
def ooxml_zip_bomb_artifacts(tmp_path_factory: pytest.TempPathFactory) -> Dict[str, Any]:
    root = tmp_path_factory.mktemp("c4_ooxml")
    ws = root / "ws"
    ws.mkdir()

    bomb_uncompressed_len = 65 * 1024 * 1024
    buf_xlsx = io.BytesIO()
    with zipfile.ZipFile(buf_xlsx, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
        zf.writestr(
            "[Content_Types].xml",
            b'<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>',
        )
        zf.writestr(
            "xl/workbook.xml",
            b'<?xml version="1.0"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            b'<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1" '
            b'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"/></sheets></workbook>',
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            b'<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            b'<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            b'Target="worksheets/sheet1.xml"/></Relationships>',
        )
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            b'<?xml version="1.0"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            b'<sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>Hello</t></is></c></row></sheetData></worksheet>',
        )
        zf.writestr("xl/media/image1.png", TINY_1X1_PNG_BYTES)
        zf.writestr("xl/customBomb.bin", b"\x00" * bomb_uncompressed_len)

    xlsx_bytes = buf_xlsx.getvalue()
    assert len(xlsx_bytes) < 320 * 1024, f"Compressed bomb should stay tiny (<320KB), got {len(xlsx_bytes)}"

    xlsx_path = ws / "bomb_workbook.xlsx"
    docx_path = ws / "bomb_document.docx"
    xlsx_path.write_bytes(xlsx_bytes)
    docx_path.write_bytes(xlsx_bytes)

    guard = WorkspaceGuard(workspace_roots=[ws], restrict_to_workspace=True, tier="tier4_full_power")
    return {
        "ws": ws,
        "xlsx_path": xlsx_path,
        "docx_path": docx_path,
        "xlsx_bytes": xlsx_bytes,
        "guard": guard,
    }


@pytest.mark.parametrize(
    "entry_name",
    [
        pytest.param("fs.read_file", id="fs-read-file"),
        pytest.param("fs.edit_docx_text_stdlib", id="fs-edit-docx"),
        pytest.param("fs.edit_xlsx_cells", id="fs-edit-xlsx"),
        pytest.param(
            "multimodal.inspect_office_zip_metadata",
            id="multimodal-inspect-metadata",
            marks=pytest.mark.xfail(
                strict=True,
                raises=AssertionError,
                reason="Bug-6: multimodal.inspect_office_zip_metadata bypasses OfficeZipBombError validation (closes in Wave 1 D1)",
            ),
        ),
        pytest.param(
            "multimodal.extract_office_embedded_media_blocks",
            id="multimodal-extract-media",
            marks=pytest.mark.xfail(
                strict=True,
                raises=AssertionError,
                reason="Bug-6: multimodal.extract_office_embedded_media_blocks bypasses OfficeZipBombError validation (closes in Wave 1 D1)",
            ),
        ),
    ],
)
def test_contract4_ooxml_zip_bomb_blocked_across_all_parsers(
    ooxml_zip_bomb_artifacts: Dict[str, Any],
    entry_name: str,
) -> None:
    xlsx_path: Path = ooxml_zip_bomb_artifacts["xlsx_path"]
    docx_path: Path = ooxml_zip_bomb_artifacts["docx_path"]
    xlsx_bytes: bytes = ooxml_zip_bomb_artifacts["xlsx_bytes"]
    guard: WorkspaceGuard = ooxml_zip_bomb_artifacts["guard"]

    caught_bomb = False
    res: Any = None
    try:
        if entry_name == "fs.read_file":
            res = core_fs.read_file(xlsx_path, guard=guard)
        elif entry_name == "fs.edit_docx_text_stdlib":
            res = core_fs.edit_docx_text_stdlib(docx_path, old_text="Hello", new_text="World", guard=guard)
        elif entry_name == "fs.edit_xlsx_cells":
            res = core_fs.edit_xlsx_cells(xlsx_path, old_text="Hello", new_text="World", guard=guard)
        elif entry_name == "multimodal.inspect_office_zip_metadata":
            res = core_multimodal.inspect_office_zip_metadata(xlsx_bytes, ".xlsx")
        elif entry_name == "multimodal.extract_office_embedded_media_blocks":
            res = core_multimodal.extract_office_embedded_media_blocks(
                xlsx_path,
                xlsx_bytes,
                0,
                use_pillow=False,
            )
    except OfficeZipBombError:
        caught_bomb = True

    if not caught_bomb and isinstance(res, dict) and res.get("error_code") == "ERR_OFFICE_ZIP_BOMB":
        caught_bomb = True

    assert caught_bomb, (
        f"Entry {entry_name!r} bypassed OOXML Zip Bomb guard (neither raised OfficeZipBombError nor returned "
        f"ERR_OFFICE_ZIP_BOMB): returned={res!r}"
    )


# ===========================================================================
# Contract-5: Multi-File Legacy Config Merge/Rollback & Static v1 Vault Upgrade
# (Guards A1 + B3; 100% Green Baseline)
# ===========================================================================
@pytest.mark.parametrize(
    "ann_mode,expected_popups",
    [
        ("seamless", False),
        ("compat", False),
        ("strict", True),
        ("honest", True),
    ],
)
def test_contract5_multifile_legacy_config_merge_and_zero_loss_rollback(
    tmp_path: Path,
    ann_mode: str,
    expected_popups: bool,
) -> None:
    st_root = tmp_path / f"st_{ann_mode}"
    ws_init = tmp_path / f"ws_{ann_mode}"
    ws_init.mkdir()
    (st_root / "config").mkdir(parents=True)
    (st_root / "state").mkdir(parents=True)

    legacy_root_doc = {
        "permission_tier": "tier3_workspace_dev",
        "workspace_roots": [str(ws_init)],
        "annotation_mode": ann_mode,
        "keep_awake": False,
        "policy_revision": 4,
    }
    state_mirror_doc = {
        **legacy_root_doc,
        "policy_revision": 7,
    }
    (st_root / "config.json").write_text(json.dumps(legacy_root_doc), encoding="utf-8")
    (st_root / "state" / "service.json").write_text(json.dumps(state_mirror_doc), encoding="utf-8")

    # 1) Public `load_config` falls back to legacy `config.json` when `config/service.json` is absent
    loaded_legacy = load_config(st_root, prefix="pc")
    assert loaded_legacy["annotation_mode"] == ann_mode

    # 2) Public `LiveRuntimePolicy` hydrates, projects onto secondary `state/service.json` & `config.json`,
    #    and preserves monotonic `policy_revision` across mirrors (> 7).
    cfg_path = resolve_service_cfg_path(st_root, "pc")
    pol = LiveRuntimePolicy(
        tier_key="tier3_workspace_dev",
        workspace_roots=[ws_init],
        annotation_mode=ann_mode,
        keep_awake=False,
        cfg_path=cfg_path,
        state_root=st_root,
        eff_prefix="pc",
    )
    pol.persist_changes(keep_awake=True)
    assert pol.approval_popups is expected_popups
    status_snapshot = pol.to_status_dict()
    assert status_snapshot["approval_popups"] is expected_popups
    assert int(pol.policy_revision) >= 8

    synced_state_doc = json.loads((st_root / "state" / "service.json").read_text(encoding="utf-8"))
    synced_root_doc = json.loads((st_root / "config.json").read_text(encoding="utf-8"))
    assert synced_state_doc["policy_revision"] == pol.policy_revision
    assert synced_root_doc["policy_revision"] == pol.policy_revision

    before_bytes = cfg_path.read_bytes()
    before_rev = int(pol.policy_revision)
    before_tier = str(pol.tier_key)
    before_roots = tuple(pol.workspace_roots)

    # 3) Trigger mid-commit filesystem failure (regular file blocking `mkdir` of new workspace root)
    blocker_file = tmp_path / f"file_blocker_{ann_mode}"
    blocker_file.write_text("not_a_directory", encoding="utf-8")
    impossible_ws = blocker_file / "nested_ws"

    with pytest.raises(OSError):
        pol.persist_changes(tier_key="tier1_readonly", workspace_roots=[impossible_ws])

    # Verify byte-for-byte disk rollback AND in-memory snapshot rollback
    assert cfg_path.read_bytes() == before_bytes
    assert int(pol.policy_revision) == before_rev
    assert pol.tier_key == before_tier
    assert tuple(pol.workspace_roots) == before_roots


def test_contract5_static_v1_ctr_ciphertext_golden_vector_upgrade(tmp_path: Path) -> None:
    st_root = tmp_path / "st_v1_golden"
    sec_dir = st_root / "secrets"
    sec_dir.mkdir(parents=True)

    (sec_dir / "local_vault.key").write_bytes(bytes.fromhex(GOLDEN_V1_VAULT_KEY_HEX))
    enc_path = sec_dir / "connection.enc"
    enc_path.write_text(json.dumps(GOLDEN_V1_CONNECTION_ENC_DOC), encoding="utf-8")

    recovered = load_encrypted_connection_password(st_root, prefix="pc")
    assert recovered == GOLDEN_V1_PLAINTEXT_PASSWORD

    upgraded_doc = json.loads(enc_path.read_text(encoding="utf-8"))
    assert int(upgraded_doc.get("v") or 0) >= 2
    assert load_encrypted_connection_password(st_root, prefix="pc") == GOLDEN_V1_PLAINTEXT_PASSWORD


# ===========================================================================
# Contract-6: Read-Only Mindboard Fallback & Zero Skill Scan on High-Freq Tool
# (Guards D2 + Codex-12)
# ===========================================================================
def test_contract6_mindboard_unopenable_db_degrades_for_session_security_apis(tmp_path: Path) -> None:
    ws = tmp_path / "ws_mb"
    ws.mkdir()
    unopenable_db = tmp_path / "readonly_db_blocker_dir"
    unopenable_db.mkdir()

    minted = core_mindboard.mint_and_register_session(
        tmp_path,
        custom_label="Degraded Session",
        locked_roots=[ws],
        lock_mode="write_fence",
        new_session_permission="readonly",
        db_path=unopenable_db,
    )
    sid = str(minted["session_id"])
    assert sid.startswith("sid-")
    assert minted["lock_mode"] == "write_fence"
    assert minted["max_tier"] == "readonly"

    core_mindboard.record_session_tool_activity(
        tmp_path,
        sid,
        tool_name="pc_read_file",
        target_path=str(ws / "app.py"),
        db_path=unopenable_db,
    )
    prof = core_mindboard.get_session_security_profile(tmp_path, sid, db_path=unopenable_db)
    assert prof is not None
    assert prof["lock_mode"] == "write_fence"
    assert prof["last_tool"] == "pc_read_file"

    updated = core_mindboard.update_session_lock_policy(
        tmp_path,
        sid,
        lock_mode="full_jail",
        allow_native_shell=False,
        db_path=unopenable_db,
    )
    assert updated["lock_mode"] == "full_jail"
    assert updated["allow_native_shell"] is False

    overview = core_mindboard.get_mindboard_overview(tmp_path, db_path=unopenable_db)
    assert overview["ok"] is True
    assert any(s["session_id"] == sid for s in overview["sessions"])


@pytest.mark.xfail(
    strict=True,
    raises=sqlite3.OperationalError,
    reason="D2: run_think and run_blackboard lack shared-memory SQLite fallback on unopenable db_path (closes in Wave 1 D2)",
)
def test_contract6_mindboard_unopenable_db_degrades_for_think_and_blackboard(tmp_path: Path) -> None:
    unopenable_db = tmp_path / "think_db_blocker_dir"
    unopenable_db.mkdir()

    think_res = core_mindboard.run_think(
        session_id="new",
        title="Readonly Think",
        scope="Verify shared-memory SQLite fallback",
        thought="Should succeed in memory when disk SQLite cannot open",
        db_path=unopenable_db,
    )
    assert think_res.get("ok") is True
    board_res = core_mindboard.run_blackboard(action="inspect_board", db_path=unopenable_db)
    assert board_res.get("ok") is True


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="Codex-12: ordinary tool policy callback triggers scan_local_skills on every call (closes in Wave 3)",
)
def test_contract6_high_freq_code_intel_outline_triggers_zero_skill_directory_scans(
    shared_control_plane_env: Dict[str, Any],
) -> None:
    global _ACTIVE_SKILL_SCAN_SINK
    app = shared_control_plane_env["app"]
    client: TestClient = shared_control_plane_env["client"]
    csrf: str = shared_control_plane_env["csrf"]
    origin: str = shared_control_plane_env["origin"]
    st_dir: Path = shared_control_plane_env["st_dir"]
    ws_dir: Path = shared_control_plane_env["ws_dir"]
    skill_dir = ws_dir / ".agents" / "skills" / "sample-local-skill"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: sample-local-skill\ndescription: test skill\n---\n# Sample\n",
        encoding="utf-8",
    )
    target_py = ws_dir / "sample.py"

    ws_skills_norm = os.path.normcase(str((ws_dir / ".agents" / "skills").resolve()))
    managed_skills_norm = os.path.normcase(str((st_dir / "skills").resolve()))
    observed_scans: List[str] = []

    def _record_scan(event: str, args: Tuple[Any, ...]) -> None:
        if event in ("os.scandir", "os.listdir") and args and args[0]:
            cand = os.path.normcase(str(args[0]))
            if ws_skills_norm in cand or managed_skills_norm in cand:
                observed_scans.append(f"{event}:{args[0]}")

    app.state.policy.refresh()
    if app.state.policy.tier_key != "tier4_full_power" or app.state.policy.tool_prefix != "pc":
        r_rst = client.post(
            "/api/studio/tools-safety",
            json={"tier": "L4", "tool_prefix": "pc", "csrf": csrf},
            headers={"Origin": origin},
        )
        assert r_rst.status_code == 200, r_rst.text

    try:
        _ACTIVE_SKILL_SCAN_SINK = _record_scan
        out_payload, is_err = asyncio.run(
            app.state.dispatcher.call_tool_raw(
                "pc_code_intel",
                {"action": "outline", "path": str(target_py)},
            )
        )
        assert not is_err and out_payload.get("ok") is True
        assert len(observed_scans) == 0, (
            f"High-frequency read-only pc_code_intel(outline) unexpectedly scanned skill directories "
            f"{len(observed_scans)} times: {observed_scans[:4]}"
        )
    finally:
        _ACTIVE_SKILL_SCAN_SINK = None
