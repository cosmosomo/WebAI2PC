"""Lightweight in-process protocol, OAuth 2.1 PKCE, and Studio CSRF test harnesses (`_harnesses.py`).

Eliminates repetitive 60-line boilerplate across protocol/control-plane tests while keeping
explicit red-team override hooks for negative security assertions (tampered PKCE verifier,
forged RFC 8707 `resource`, wrong `pair_code`, or missing `X-Studio-Csrf`).
"""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re
import secrets
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple, Union
from urllib.parse import parse_qs, urlsplit

from starlette.testclient import TestClient

from cosmos_mcp.launcher.stack import RuntimeStack

BROWSER_HTML_ACCEPT = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
MCP_STREAM_ACCEPT = "application/json, text/event-stream"
DEFAULT_TEST_REDIRECT_URI = "https://oauth-redirect.googleusercontent.com/r/cosmos-harness"


def pkce_s256_pair(seed: str = "") -> Tuple[str, str]:
    """Return `(code_verifier, code_challenge)` conforming to RFC 7636 S256."""
    if seed:
        clean_seed = re.sub(r"[^A-Za-z0-9._~-]", "_", seed)[:24]
        verifier = f"cosmos_{clean_seed}_pkce_verifier_0123456789abcdefghijklmnopqrstuvwxyz"
    else:
        verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def parse_mcp_jsonrpc_response(resp: Any) -> Dict[str, Any]:
    """Decode either direct `application/json` or `text/event-stream` (`data: {...}`) MCP HTTP responses."""
    ctype = str(resp.headers.get("content-type") or "").lower()
    text = resp.text or ""
    if "text/event-stream" in ctype or text.lstrip().startswith(("event:", "data:")):
        last_json: Optional[Dict[str, Any]] = None
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if line.startswith("data:"):
                payload = line[5:].strip()
                if payload:
                    parsed = json.loads(payload)
                    if isinstance(parsed, dict):
                        last_json = parsed
        if last_json is not None:
            return last_json
    parsed_direct = resp.json()
    return parsed_direct if isinstance(parsed_direct, dict) else {"raw": parsed_direct}


def call_mcp_jsonrpc(
    client: TestClient,
    path: str = "/mcp",
    *,
    method: str = "tools/call",
    params: Optional[Mapping[str, Any]] = None,
    bearer_token: str = "",
    headers: Optional[Mapping[str, str]] = None,
    rpc_id: int = 1,
) -> Tuple[Any, Dict[str, Any]]:
    """Send a JSON-RPC 2.0 request to `/mcp` or `/mcp/readonly` and return `(http_response, rpc_doc)`."""
    req_headers: Dict[str, str] = {"Accept": MCP_STREAM_ACCEPT}
    if bearer_token:
        req_headers["Authorization"] = f"Bearer {bearer_token}"
    if headers:
        req_headers.update(headers)
    resp = client.post(
        path,
        headers=req_headers,
        json={
            "jsonrpc": "2.0",
            "id": rpc_id,
            "method": method,
            "params": dict(params or {}),
        },
    )
    if resp.status_code == 200 and (resp.text or "").strip():
        return resp, parse_mcp_jsonrpc_response(resp)
    try:
        err_doc = resp.json() if (resp.text or "").strip() else {}
    except Exception:
        err_doc = {"raw_text": resp.text}
    return resp, err_doc


class StudioCsrfTestClient:
    """Zero-port in-process `TestClient` wrapper for Cosmos Studio that auto-fetches & injects `X-Studio-Csrf`."""

    def __init__(
        self,
        stack: RuntimeStack,
        *,
        base_url: Optional[str] = None,
        client_addr: Tuple[str, int] = ("127.0.0.1", 51080),
        raise_server_exceptions: bool = True,
    ) -> None:
        self.stack = stack
        eff_base = base_url or f"http://127.0.0.1:{stack.port}"
        self._client = TestClient(
            stack.asgi_app,
            base_url=eff_base,
            client=client_addr,
            raise_server_exceptions=raise_server_exceptions,
        )
        self._csrf_token: str = ""
        self._entered = False

    def __enter__(self) -> "StudioCsrfTestClient":
        self._client.__enter__()
        self._entered = True
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._entered = False
        self._client.__exit__(exc_type, exc, tb)

    @property
    def raw_client(self) -> TestClient:
        return self._client

    @property
    def csrf_token(self) -> str:
        if not self._csrf_token:
            self.refresh_csrf()
        return self._csrf_token

    def refresh_csrf(self) -> str:
        resp = self._client.get("/api/studio/state")
        if resp.status_code != 200:
            raise RuntimeError(f"Failed to fetch `/api/studio/state` for CSRF token (status={resp.status_code}): {resp.text}")
        doc = resp.json()
        tok = str(doc.get("csrf_token") or "").strip()
        if not tok:
            raise RuntimeError(f"`/api/studio/state` did not return a `csrf_token`: {doc!r}")
        self._csrf_token = tok
        return tok

    def get_state(self) -> Dict[str, Any]:
        resp = self._client.get("/api/studio/state")
        assert resp.status_code == 200, resp.text
        doc = resp.json()
        if doc.get("csrf_token"):
            self._csrf_token = str(doc["csrf_token"])
        return doc

    def _with_csrf_headers(
        self,
        headers: Optional[Mapping[str, str]],
        *,
        inject_csrf: bool,
    ) -> Dict[str, str]:
        merged = dict(headers or {})
        has_explicit = any(k.lower() == "x-studio-csrf" for k in merged)
        if inject_csrf and not has_explicit:
            merged["X-Studio-Csrf"] = self.csrf_token
        return merged

    def get(self, url: str, **kwargs: Any) -> Any:
        resp = self._client.get(url, **kwargs)
        if url.rstrip("/") == "/api/studio/state" and resp.status_code == 200:
            try:
                tok = str(resp.json().get("csrf_token") or "").strip()
                if tok:
                    self._csrf_token = tok
            except Exception:
                pass
        return resp

    def post(self, url: str, *, inject_csrf: bool = True, headers: Optional[Mapping[str, str]] = None, **kwargs: Any) -> Any:
        eff_hdrs = self._with_csrf_headers(headers, inject_csrf=inject_csrf)
        resp = self._client.post(url, headers=eff_hdrs, **kwargs)
        if resp.status_code == 200:
            try:
                tok = str(resp.json().get("csrf_token") or "").strip()
                if tok:
                    self._csrf_token = tok
            except Exception:
                pass
        return resp

    def put(self, url: str, *, inject_csrf: bool = True, headers: Optional[Mapping[str, str]] = None, **kwargs: Any) -> Any:
        eff_hdrs = self._with_csrf_headers(headers, inject_csrf=inject_csrf)
        return self._client.put(url, headers=eff_hdrs, **kwargs)

    def patch(self, url: str, *, inject_csrf: bool = True, headers: Optional[Mapping[str, str]] = None, **kwargs: Any) -> Any:
        eff_hdrs = self._with_csrf_headers(headers, inject_csrf=inject_csrf)
        return self._client.patch(url, headers=eff_hdrs, **kwargs)

    def delete(self, url: str, *, inject_csrf: bool = True, headers: Optional[Mapping[str, str]] = None, **kwargs: Any) -> Any:
        eff_hdrs = self._with_csrf_headers(headers, inject_csrf=inject_csrf)
        return self._client.delete(url, headers=eff_hdrs, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)


@dataclass
class OAuthMintResult:
    """Structured result of `oauth_token_mint_flow` with dict-style compatibility."""

    access_token: str
    refresh_token: str
    token_status: int
    token_json: Dict[str, Any]
    client_id: str
    redirect_uri: str
    resource: str
    public_base: str
    ticket: str = ""
    csrf: str = ""
    code: str = ""
    code_verifier: str = ""
    code_challenge: str = ""
    state: str = ""
    step_responses: Dict[str, Any] = field(default_factory=dict)

    @property
    def bearer_headers(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self.access_token}"} if self.access_token else {}

    def __getitem__(self, key: str) -> Any:
        if hasattr(self, key):
            return getattr(self, key)
        return self.token_json[key]


def _extract_hidden_input(html_text: str, field_name: str) -> str:
    m = re.search(rf'name="{re.escape(field_name)}"\s+value="([^"]*)"', html_text)
    if m:
        return m.group(1)
    m_rev = re.search(rf'value="([^"]*)"\s+name="{re.escape(field_name)}"', html_text)
    if m_rev:
        return m_rev.group(1)
    raise AssertionError(f"Hidden input {field_name!r} not found in consent HTML: {html_text[:400]!r}")


def oauth_token_mint_flow(
    stack_or_app: Union[RuntimeStack, Any],
    *,
    client: Optional[TestClient] = None,
    mode: str = "pair_code",
    readonly: bool = False,
    public_base: str = "",
    resource: Optional[str] = None,
    redirect_uri: str = DEFAULT_TEST_REDIRECT_URI,
    client_name: str = "Gemini Web Connector",
    grant_scope: str = "default",
    session_ttl: str = "30d",
    state: Optional[str] = None,
    pkce_seed: str = "",
    pair_code: Optional[str] = None,
    password: Optional[str] = None,
    extra_headers: Optional[Mapping[str, str]] = None,
    register_overrides: Optional[Mapping[str, Any]] = None,
    authorize_overrides: Optional[Mapping[str, Any]] = None,
    consent_overrides: Optional[Mapping[str, Any]] = None,
    token_overrides: Optional[Mapping[str, Any]] = None,
    expect_token_status: Optional[int] = 200,
) -> OAuthMintResult:
    """Execute DCR `/register` -> `/authorize` -> `/consent` -> `/token` (PKCE S256 + RFC 8707).

    Supports `mode="pair_code"`, `mode="password"`, and `mode="local_bridge"` (loopback bridge
    approval), while allowing red-team tests to inject parameter overrides at any step.
    """
    if isinstance(stack_or_app, RuntimeStack):
        stack: Optional[RuntimeStack] = stack_or_app
        asgi_app = stack_or_app.asgi_app
        provider = stack_or_app.oauth_provider
        port = stack_or_app.port
        default_pub = stack_or_app.public_url
    else:
        stack = getattr(getattr(stack_or_app, "state", None), "runtime_stack", None)
        asgi_app = stack_or_app
        provider = stack.oauth_provider if stack is not None else None
        port = stack.port if stack is not None else 18396
        default_pub = stack.public_url if stack is not None else f"http://127.0.0.1:{port}"

    eff_base = (public_base or default_pub or f"http://127.0.0.1:{port}").strip().rstrip("/")
    is_https = eff_base.lower().startswith("https://")
    eff_resource = (
        resource
        if resource is not None
        else (f"{eff_base}/mcp/readonly" if readonly else f"{eff_base}/mcp")
    )
    eff_state = state if state is not None else f"st_{secrets.token_hex(6)}"
    verifier, challenge = pkce_s256_pair(pkce_seed)

    base_hdrs: Dict[str, str] = {}
    if is_https:
        base_hdrs["X-Forwarded-Proto"] = "https"
    if extra_headers:
        base_hdrs.update(extra_headers)

    owns_client = client is None
    browser_client = client or TestClient(
        asgi_app,
        base_url=eff_base,
        client=("127.0.0.1", 51090),
        raise_server_exceptions=True,
    )

    def _run_with_client(bc: TestClient) -> OAuthMintResult:
        steps: Dict[str, Any] = {}

        reg_payload: Dict[str, Any] = {
            "client_name": client_name,
            "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        }
        if register_overrides:
            reg_payload.update(register_overrides)
        r_reg = bc.post("/register", json=reg_payload, headers=base_hdrs)
        steps["register"] = r_reg
        assert r_reg.status_code in (200, 201), f"/register failed ({r_reg.status_code}): {r_reg.text}"
        client_id = str(r_reg.json()["client_id"])

        auth_params: Dict[str, Any] = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": eff_state,
            "resource": eff_resource,
        }
        if authorize_overrides:
            for k, v in authorize_overrides.items():
                if v is None:
                    auth_params.pop(k, None)
                else:
                    auth_params[k] = v

        r_auth = bc.get("/authorize", params=auth_params, headers=base_hdrs, follow_redirects=False)
        steps["authorize"] = r_auth
        if r_auth.status_code not in (302, 303):
            return OAuthMintResult(
                access_token="",
                refresh_token="",
                token_status=r_auth.status_code,
                token_json={"authorize_status": r_auth.status_code, "text": r_auth.text},
                client_id=client_id,
                redirect_uri=redirect_uri,
                resource=eff_resource,
                public_base=eff_base,
                code_verifier=verifier,
                code_challenge=challenge,
                state=eff_state,
                step_responses=steps,
            )

        consent_loc = r_auth.headers["location"]
        r_consent_get = bc.get(
            consent_loc,
            headers={**base_hdrs, "Accept": BROWSER_HTML_ACCEPT},
            follow_redirects=False,
        )
        steps["consent_get"] = r_consent_get
        assert r_consent_get.status_code == 200, f"GET /consent failed ({r_consent_get.status_code}): {r_consent_get.text}"
        ticket = _extract_hidden_input(r_consent_get.text, "ticket")
        csrf_val = _extract_hidden_input(r_consent_get.text, "csrf")

        norm_mode = mode.strip().lower()
        eff_grant_scope = "readonly" if (readonly and grant_scope == "default") else grant_scope
        consent_form: Dict[str, Any] = {
            "ticket": ticket,
            "csrf": csrf_val,
            "grant_scope": eff_grant_scope,
            "session_ttl": session_ttl,
        }
        if norm_mode in ("pair_code", "pair", "6digit"):
            consent_form["auth_mode"] = "pair_code"
            if pair_code is not None:
                consent_form["pair_code"] = pair_code
            elif provider is not None and callable(getattr(provider, "get_dynamic_pair_code", None)):
                consent_form["pair_code"] = provider.get_dynamic_pair_code()
            else:
                raise ValueError("`pair_code` mode requires `provider.get_dynamic_pair_code()` or explicit `pair_code=...`.")
        elif norm_mode in ("password", "pw"):
            consent_form["auth_mode"] = "password"
            if password is not None:
                consent_form["password"] = password
            elif stack is not None and stack.connection_password:
                consent_form["password"] = stack.connection_password
            else:
                raise ValueError("`password` mode requires a `RuntimeStack` with recoverable password or explicit `password=...`.")
        elif norm_mode in ("local_bridge", "loopback", "bridge"):
            consent_form["auth_mode"] = "local_bridge"
        else:
            consent_form["auth_mode"] = norm_mode

        if consent_overrides:
            for k, v in consent_overrides.items():
                if v is None:
                    consent_form.pop(k, None)
                else:
                    consent_form[k] = v

        consent_post_hdrs = {
            **base_hdrs,
            "Origin": eff_base,
            "Referer": f"{eff_base}/consent?ticket={ticket}",
            "Accept": BROWSER_HTML_ACCEPT,
        }
        r_consent_post = bc.post(
            f"/consent?ticket={ticket}",
            data=consent_form,
            headers=consent_post_hdrs,
            follow_redirects=False,
        )
        steps["consent_post"] = r_consent_post
        if r_consent_post.status_code not in (302, 303):
            return OAuthMintResult(
                access_token="",
                refresh_token="",
                token_status=r_consent_post.status_code,
                token_json={"consent_status": r_consent_post.status_code, "text": r_consent_post.text},
                client_id=client_id,
                redirect_uri=redirect_uri,
                resource=eff_resource,
                public_base=eff_base,
                ticket=ticket,
                csrf=csrf_val,
                code_verifier=verifier,
                code_challenge=challenge,
                state=eff_state,
                step_responses=steps,
            )

        post_loc = r_consent_post.headers["location"]
        if "/oauth/local-bridge" in post_loc:
            bridge_parsed = urlsplit(post_loc)
            bridge_qs = parse_qs(bridge_parsed.query)
            nonce = bridge_qs["nonce"][0]
            lb_client = TestClient(
                asgi_app,
                base_url=f"http://127.0.0.1:{port}",
                client=("127.0.0.1", 51091),
                raise_server_exceptions=True,
            )
            r_bridge = lb_client.get(
                "/oauth/local-bridge",
                params={"ticket": ticket, "nonce": nonce},
                headers={"Host": f"127.0.0.1:{port}", "Accept": BROWSER_HTML_ACCEPT},
                follow_redirects=False,
            )
            steps["local_bridge"] = r_bridge
            assert r_bridge.status_code in (302, 303), f"/oauth/local-bridge failed ({r_bridge.status_code}): {r_bridge.text}"
            complete_loc = r_bridge.headers["location"]
            complete_qs = parse_qs(urlsplit(complete_loc).query)
            proof = complete_qs["proof"][0]
            r_complete = bc.get(
                "/consent/complete",
                params={"ticket": ticket, "proof": proof},
                headers={**base_hdrs, "Accept": BROWSER_HTML_ACCEPT},
                follow_redirects=False,
            )
            steps["consent_complete"] = r_complete
            assert r_complete.status_code in (302, 303), f"/consent/complete failed ({r_complete.status_code}): {r_complete.text}"
            cb_loc = r_complete.headers["location"]
        else:
            cb_loc = post_loc

        cb_qs = parse_qs(urlsplit(cb_loc).query)
        auth_code = (cb_qs.get("code") or [""])[0]

        tok_data: Dict[str, Any] = {
            "grant_type": "authorization_code",
            "code": auth_code,
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
            "resource": eff_resource,
        }
        if token_overrides:
            for k, v in token_overrides.items():
                if v is None:
                    tok_data.pop(k, None)
                else:
                    tok_data[k] = v

        r_tok = bc.post("/token", data=tok_data, headers=base_hdrs)
        steps["token"] = r_tok
        try:
            tok_json = r_tok.json() if (r_tok.text or "").strip() else {}
        except Exception:
            tok_json = {"raw_text": r_tok.text}

        if expect_token_status is not None:
            assert r_tok.status_code == expect_token_status, (
                f"Expected /token HTTP {expect_token_status}, got {r_tok.status_code}: {r_tok.text}"
            )

        return OAuthMintResult(
            access_token=str(tok_json.get("access_token") or ""),
            refresh_token=str(tok_json.get("refresh_token") or ""),
            token_status=r_tok.status_code,
            token_json=tok_json if isinstance(tok_json, dict) else {"raw": tok_json},
            client_id=client_id,
            redirect_uri=redirect_uri,
            resource=eff_resource,
            public_base=eff_base,
            ticket=ticket,
            csrf=csrf_val,
            code=auth_code,
            code_verifier=verifier,
            code_challenge=challenge,
            state=eff_state,
            step_responses=steps,
        )

    _ = owns_client
    return _run_with_client(browser_client)


__all__ = [
    "BROWSER_HTML_ACCEPT",
    "DEFAULT_TEST_REDIRECT_URI",
    "MCP_STREAM_ACCEPT",
    "OAuthMintResult",
    "StudioCsrfTestClient",
    "call_mcp_jsonrpc",
    "oauth_token_mint_flow",
    "parse_mcp_jsonrpc_response",
    "pkce_s256_pair",
]
