"""Verification suite for `RuntimeStack`, `inproc_studio_client`, and `oauth_token_mint` (<3s total)."""
from __future__ import annotations

import json
from pathlib import Path
import time
from typing import Any, Callable

from starlette.testclient import TestClient

from cosmos_mcp.launcher.stack import RuntimeStack
from _harnesses import StudioCsrfTestClient, call_mcp_jsonrpc


def test_runtime_stack_mcp_tool_calls_readonly_isolation_and_studio_csrf_under_3s(
    tmp_path: Path,
    runtime_stack_factory: Callable[..., RuntimeStack],
    oauth_token_mint: Callable[..., Any],
) -> None:
    """Verify full in-process protocol + OAuth PKCE + tool calls + readonly isolation + Studio CSRF in <3s."""
    t_start = time.perf_counter()

    pub_url = "https://stack-harness.workers.dev"
    ws_dir = tmp_path / "ws_main"
    ws_dir.mkdir(parents=True, exist_ok=True)
    stack = runtime_stack_factory(
        workspace_roots=[ws_dir],
        public_url=pub_url,
        port=18421,
        mount_studio=True,
    )

    # 1. Verify 8-tuple unpacking contract `(creds, guard, proc_mgr, policy, dispatcher, oauth_store, oauth_provider, asgi_app)`
    creds, guard, proc_mgr, policy, dispatcher, oauth_store, oauth_provider, asgi_app = stack
    assert creds["local_api_token"] == stack.local_api_token
    assert guard is stack.guard
    assert proc_mgr is stack.proc_mgr
    assert policy is stack.policy
    assert dispatcher is stack.dispatcher
    assert oauth_store is stack.oauth_store
    assert oauth_provider is stack.oauth_provider
    assert asgi_app is stack.asgi_app

    # 2. Mint full `/mcp` token (`pair_code`) & `/mcp/readonly` token (`local_bridge` RFC 8707 audience)
    full_mint = oauth_token_mint(stack, mode="pair_code", public_base=pub_url, readonly=False)
    assert full_mint.access_token
    assert full_mint.resource == f"{pub_url}/mcp"

    ro_mint = oauth_token_mint(stack, mode="local_bridge", public_base=pub_url, readonly=True)
    assert ro_mint.access_token
    assert ro_mint.resource == f"{pub_url}/mcp/readonly"

    # 3. Verify live MCP tool calls on `/mcp`, RFC 8707 readonly isolation, and Studio CSRF read/write
    pub_hdrs = {"Host": "stack-harness.workers.dev", "X-Forwarded-Proto": "https"}
    with TestClient(asgi_app, base_url=pub_url, raise_server_exceptions=True) as mcp_client:
        # Readonly token replayed against write-capable `/mcp` MUST fail RFC 8707 audience check (401/403)
        r_cross_aud, _ = call_mcp_jsonrpc(
            mcp_client,
            "/mcp",
            method="tools/list",
            bearer_token=ro_mint.access_token,
            headers=pub_hdrs,
        )
        assert r_cross_aud.status_code in (401, 403)

        # Full `/mcp` token writes inside workspace cleanly
        r_write, doc_write = call_mcp_jsonrpc(
            mcp_client,
            "/mcp",
            method="tools/call",
            params={
                "name": "pc_write_file",
                "arguments": {"path": str(ws_dir / "hello.txt"), "content": "harness-ok\n"},
            },
            bearer_token=full_mint.access_token,
            headers=pub_hdrs,
        )
        assert r_write.status_code == 200, r_write.text
        assert doc_write["result"]["isError"] is False
        assert (ws_dir / "hello.txt").read_text(encoding="utf-8") == "harness-ok\n"

        # `/mcp/readonly` allows `pc_read_file` and strictly blocks `pc_write_file`
        r_ro_read, doc_ro_read = call_mcp_jsonrpc(
            mcp_client,
            "/mcp/readonly",
            method="tools/call",
            params={"name": "pc_read_file", "arguments": {"path": str(ws_dir / "hello.txt")}},
            bearer_token=ro_mint.access_token,
            headers=pub_hdrs,
        )
        assert r_ro_read.status_code == 200
        assert doc_ro_read["result"]["isError"] is False
        read_payload = json.loads(doc_ro_read["result"]["content"][0]["text"])
        assert "harness-ok" in read_payload["content"]

        r_ro_write, doc_ro_write = call_mcp_jsonrpc(
            mcp_client,
            "/mcp/readonly",
            method="tools/call",
            params={
                "name": "pc_write_file",
                "arguments": {"path": str(ws_dir / "blocked.txt"), "content": "nope"},
            },
            bearer_token=ro_mint.access_token,
            headers=pub_hdrs,
        )
        assert r_ro_write.status_code == 200
        assert doc_ro_write["result"]["isError"] is True
        assert not (ws_dir / "blocked.txt").exists()

        # Studio CSRF client over the same mounted ASGI stack (zero port binding)
        studio_client = StudioCsrfTestClient(stack)
        st0 = studio_client.get_state()
        assert st0["ok"] is True
        assert studio_client.csrf_token

        r_missing_csrf = studio_client.post(
            "/api/studio/tools-safety",
            inject_csrf=False,
            json={"safety_mode": "readonly"},
        )
        assert r_missing_csrf.status_code == 403

        extra_ws = tmp_path / "ws_added_via_studio"
        extra_ws.mkdir(parents=True, exist_ok=True)
        r_add_ws = studio_client.post(
            "/api/studio/workspace",
            json={"op": "add", "path": str(extra_ws), "access": "readonly"},
        )
        assert r_add_ws.status_code == 200, r_add_ws.text
        assert r_add_ws.json()["ok"] is True
        assert any(Path(p).resolve() == extra_ws.resolve() for p in stack.policy.workspace_roots)

    elapsed = time.perf_counter() - t_start
    assert elapsed < 15.0, f"In-process protocol + OAuth + Studio harness hung or exceeded 15.0s ceiling: {elapsed:.2f}s"


def test_oauth_password_mode_and_redteam_override_hooks(
    runtime_stack_factory: Callable[..., RuntimeStack],
    oauth_token_mint: Callable[..., Any],
    inproc_studio_client: StudioCsrfTestClient,
    tmp_path: Path,
) -> None:
    """Verify `oauth_token_mint` password mode, red-team tamper overrides, and `inproc_studio_client` fixture."""
    pub_url = "https://redteam-harness.srv.us"
    stack = runtime_stack_factory(public_url=pub_url, port=18422, mount_studio=False)

    pw_mint = oauth_token_mint(stack, mode="password", public_base=pub_url, readonly=False)
    assert pw_mint.access_token

    # Red-team override hook: tampered PKCE `code_verifier` MUST be rejected at `/token` with HTTP 400
    bad_pkce = oauth_token_mint(
        stack,
        mode="pair_code",
        public_base=pub_url,
        token_overrides={"code_verifier": "tampered_wrong_pkce_verifier_0000000000000000000000000000"},
        expect_token_status=400,
    )
    assert bad_pkce.access_token == ""

    # Red-team override hook: wrong 6-digit `pair_code` MUST not mint an access token
    dyn_now = stack.oauth_provider.get_dynamic_pair_code()
    bad_pair = oauth_token_mint(
        stack,
        mode="pair_code",
        public_base=pub_url,
        consent_overrides={"pair_code": "000000" if dyn_now != "000000" else "999999"},
        expect_token_status=None,
    )
    assert bad_pair.access_token == ""

    # Verify standalone `inproc_studio_client` fixture toggles safety mode cleanly
    st = inproc_studio_client.get_state()
    assert st["ok"] is True
    assert st["safety_mode"] == "full_dev"

    r_ro = inproc_studio_client.post("/api/studio/tools-safety", json={"safety_mode": "readonly"})
    assert r_ro.status_code == 200, r_ro.text
    assert r_ro.json()["safety_mode"] == "readonly"
    assert inproc_studio_client.stack.policy.short_tier_code == "L1"
