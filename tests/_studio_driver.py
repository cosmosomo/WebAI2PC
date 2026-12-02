"""Thin, layout-decoupled Studio test server & UI capability driver (`flexible-testing`).

Consolidates duplicated ephemeral server lifecycle (`LiveStudioServer`), module-reusable
headless browser engine (`SharedBrowserEngine`), and cross-test headless Chromium/Edge
navigation/actions (`StudioPageDriver`) with state-based polling instead of fixed sleeps,
while keeping one-off local assertions inside individual tests.
"""
from __future__ import annotations

import base64
import contextlib
import ctypes
import json
from pathlib import Path
import re
import secrets
import shutil
import socket
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Union
import urllib.request

import httpx
import uvicorn

if sys.platform == "win32":
    ctypes.windll.kernel32.SetErrorMode(0x8003)

from cosmos_mcp.launcher.app import create_standalone_app
from cosmos_mcp.packs.browser import (
    StdlibWebSocketClient,
    _HeadlessCdpPage,
    find_system_chromium_binary,
)

_STUDIO_RUNTIME_PROBE_FN = """() => {
    if (window.__studioProbesInstalled) return true;
    window.__studioProbesInstalled = true;
    window.__jsErrors = window.__jsErrors || [];
    window.__consoleErrors = window.__consoleErrors || [];
    window.__copiedHistory = window.__copiedHistory || [];
    window.addEventListener('error', (e) => {
        window.__jsErrors.push(String((e && (e.message || e.error)) || e));
    });
    window.addEventListener('unhandledrejection', (e) => {
        window.__jsErrors.push(String((e && e.reason) || e));
    });
    const origConsoleErr = console.error.bind(console);
    console.error = (...args) => {
        window.__consoleErrors.push(args.map(a => String(a)).join(' '));
        return origConsoleErr(...args);
    };
    try {
        const clipShim = {
            writeText: async (txt) => {
                window.__copiedHistory.push(String(txt));
            },
            readText: async () => '',
        };
        Object.defineProperty(navigator, 'clipboard', {
            configurable: true,
            writable: true,
            value: clipShim,
        });
    } catch (_) {}
    return true;
}"""
_STUDIO_RUNTIME_PROBE_BOOT_SCRIPT = f"({_STUDIO_RUNTIME_PROBE_FN})();"


def find_free_port() -> int:
    """Return an available ephemeral TCP port on `127.0.0.1`."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class LiveStudioServer:
    """Run `create_standalone_app` on an ephemeral `127.0.0.1` port in a background thread."""

    def __init__(
        self,
        state_dir: Path,
        workspace_dir: Path,
        *,
        tunnel_mode: Optional[str] = None,
        thread_prefix: str = "studio-test",
    ) -> None:
        self.state_dir = state_dir
        self.workspace_dir = workspace_dir
        self.port = find_free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        app_kwargs: Dict[str, Any] = {
            "state_dir": str(state_dir),
            "host": "127.0.0.1",
            "port": self.port,
            "workspace": str(workspace_dir),
        }
        if tunnel_mode is not None:
            app_kwargs["tunnel_mode"] = tunnel_mode
        self.app = create_standalone_app(**app_kwargs)
        cfg = uvicorn.Config(
            self.app,
            host="127.0.0.1",
            port=self.port,
            log_level="error",
            access_log=False,
        )
        self.server = uvicorn.Server(cfg)
        self.server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        self._thread = threading.Thread(
            target=self.server.run,
            name=f"{thread_prefix}-{self.port}",
            daemon=True,
        )

    def __enter__(self) -> "LiveStudioServer":
        self._thread.start()
        deadline = time.monotonic() + 12.0
        with httpx.Client(trust_env=False, timeout=2.5) as client:
            while time.monotonic() < deadline:
                try:
                    resp = client.get(f"{self.base_url}/healthz")
                    if resp.status_code == 200:
                        return self
                except Exception:
                    pass
                time.sleep(0.06)
        raise RuntimeError(f"Timed out waiting for temporary Studio server at {self.base_url}.")

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.server.should_exit = True
        self._thread.join(timeout=5.0)
        if hasattr(self.app.state, "watchdog"):
            self.app.state.watchdog.stop()
        if hasattr(self.app.state, "kill_watchdog"):
            self.app.state.kill_watchdog.stop()
        if hasattr(self.app.state, "sleep_inhibitor"):
            self.app.state.sleep_inhibitor.disable()
        if hasattr(self.app.state, "dispatcher"):
            self.app.state.dispatcher.shutdown_packs(prefix_filter="pc")
        if hasattr(self.app.state, "close_srv_log") and callable(self.app.state.close_srv_log):
            self.app.state.close_srv_log()


class _SharedBrowserPageSession:
    """Isolated CDP `BrowserContext` + page session multiplexed over a `SharedBrowserEngine`."""

    def __init__(
        self,
        engine: "SharedBrowserEngine",
        *,
        browser_context_id: str,
        target_id: str,
        ws_url: str,
    ) -> None:
        self._engine = engine
        self.browser_context_id = browser_context_id
        self.target_id = target_id
        self._ws: Optional[StdlibWebSocketClient] = StdlibWebSocketClient(
            ws_url,
            timeout=15.0,
            origin=None,
            auto_connect=True,
        )
        self._rpc_seq = 1
        self._event_buffer: List[Dict[str, Any]] = []
        self._closed = False

        self._cdp_call("Page.enable")
        self._cdp_call("Runtime.enable")
        with contextlib.suppress(Exception):
            self._cdp_call("Page.setLifecycleEventsEnabled", {"enabled": True})
        with contextlib.suppress(Exception):
            self._cdp_call("Network.enable")
        with contextlib.suppress(Exception):
            self._cdp_call(
                "Emulation.setDeviceMetricsOverride",
                {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False},
            )

    def _cdp_call(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: float = 15.0,
        *,
        record_events: bool = True,
    ) -> Dict[str, Any]:
        if self._ws is None or self._ws.sock is None:
            raise ConnectionError("Isolated CDP page WebSocket is closed")
        eff_timeout = max(0.5, float(timeout))
        self._ws.sock.settimeout(eff_timeout)
        cid = self._rpc_seq
        self._rpc_seq += 1
        self._ws.send_json({"id": cid, "method": method, "params": params or {}})
        deadline = time.monotonic() + eff_timeout
        while time.monotonic() < deadline:
            rem = max(0.05, deadline - time.monotonic())
            self._ws.sock.settimeout(rem)
            doc = self._ws.recv_json()
            if doc is None:
                self._closed = True
                raise ConnectionError("Isolated CDP page WebSocket closed by browser")
            if doc.get("id") == cid:
                if "error" in doc:
                    raise RuntimeError(f"CDP {method} error: {doc['error']}")
                res = doc.get("result")
                return res if isinstance(res, dict) else {}
            if "method" in doc and record_events:
                self._event_buffer.append(doc)
                if len(self._event_buffer) > 512:
                    del self._event_buffer[:256]
        raise TimeoutError(f"CDP {method} timed out after {timeout}s")

    def _pump_events(self, wait_sec: float = 0.04) -> List[Dict[str, Any]]:
        drained = list(self._event_buffer)
        self._event_buffer.clear()
        if self._ws is None or self._ws.sock is None:
            return drained
        end_t = time.monotonic() + max(0.005, float(wait_sec))
        while time.monotonic() < end_t:
            rem = max(0.005, end_t - time.monotonic())
            self._ws.sock.settimeout(rem)
            try:
                doc = self._ws.recv_json()
            except (socket.timeout, TimeoutError):
                break
            if doc is None:
                self._closed = True
                break
            if "method" in doc:
                drained.append(doc)
        return drained

    def goto(self, target_url: str, wait_until: str = "domcontentloaded", timeout: int = 15000) -> Any:
        t_sec = max(2.0, float(timeout) / 1000.0)
        ft_pre = self._cdp_call("Page.getFrameTree", timeout=min(4.0, t_sec), record_events=False)
        root_pre = ((ft_pre.get("frameTree") or {}).get("frame")) or {}
        pre_loader_id = str(root_pre.get("loaderId") or "")
        pre_marker = f"prev_{secrets.token_hex(6)}"
        with contextlib.suppress(Exception):
            self.evaluate(f"() => {{ window.__cosmos_prev_marker = {json.dumps(pre_marker)}; return true; }}")

        self._event_buffer.clear()
        nav_res = self._cdp_call("Page.navigate", {"url": target_url}, timeout=t_sec, record_events=True)
        if nav_res.get("errorText"):
            raise RuntimeError(f"Navigation failed: {nav_res['errorText']}")

        nav_loader_id = str(nav_res.get("loaderId") or "")
        is_cross_doc = bool(nav_loader_id and nav_loader_id != pre_loader_id)
        saw_load = False
        deadline = time.monotonic() + t_sec
        soft_cutoff = time.monotonic() + (t_sec * 0.80)

        while time.monotonic() < deadline:
            for ev in self._pump_events(wait_sec=0.04):
                if ev.get("method") == "Page.loadEventFired":
                    saw_load = True
            with contextlib.suppress(Exception):
                ft_now = self._cdp_call("Page.getFrameTree", timeout=2.0, record_events=True)
                fr_now = ((ft_now.get("frameTree") or {}).get("frame")) or {}
                cur_ldr = str(fr_now.get("loaderId") or "")
                if is_cross_doc and (not cur_ldr or cur_ldr == pre_loader_id):
                    continue
                st_doc = self.evaluate(
                    "() => ({rs: String(document.readyState || ''), prev: String(window.__cosmos_prev_marker || ''), href: String(location.href || '')})"
                )
                if isinstance(st_doc, dict):
                    if is_cross_doc and st_doc.get("prev") == pre_marker:
                        continue
                    href_s = str(st_doc.get("href") or "")
                    rs = str(st_doc.get("rs") or "")
                    if href_s and href_s != "about:blank":
                        if rs == "complete":
                            break
                        if wait_until == "domcontentloaded" and rs == "interactive" and (
                            saw_load or time.monotonic() >= soft_cutoff
                        ):
                            break
        return None

    def evaluate(self, expression: str, *args: Any, timeout_ms: int = 15000) -> Any:
        s = (expression or "").strip()
        is_fn = bool(
            re.match(r"^(?:async\s+)?(?:function\b|\([^)]*\)\s*=>|[A-Za-z_$][A-Za-z0-9_$]*\s*=>)", s)
        )
        if args:
            arg_json = ", ".join(json.dumps(a, ensure_ascii=False) for a in args)
            js_expr = f"({s})({arg_json})"
        elif is_fn:
            js_expr = f"({s})()"
        else:
            js_expr = s
        res = self._cdp_call(
            "Runtime.evaluate",
            {"expression": js_expr, "returnByValue": True, "awaitPromise": True, "userGesture": True},
            timeout=max(2.0, float(timeout_ms) / 1000.0),
        )
        if "exceptionDetails" in res:
            exc_d = res["exceptionDetails"]
            desc = ((exc_d.get("exception") or {}).get("description")) or exc_d.get("text") or "JS evaluation error"
            raise RuntimeError(str(desc))
        robj = res.get("result") or {}
        return robj.get("value")

    def screenshot(self, full_page: bool = False, type: str = "png", timeout: int = 15000) -> bytes:
        _ = type
        params: Dict[str, Any] = {"format": "png"}
        if full_page:
            params["captureBeyondViewport"] = True
        res = self._cdp_call("Page.captureScreenshot", params, timeout=max(3.0, float(timeout) / 1000.0))
        return base64.b64decode(res.get("data") or "")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._ws is not None:
            with contextlib.suppress(Exception):
                self._ws.close()
            self._ws = None
        self._engine._dispose_isolated_session(self.target_id, self.browser_context_id)


class SharedBrowserEngine:
    """Module-reusable headless Chromium engine multiplexing isolated `BrowserContext` pages per test."""

    def __init__(self, profile_dir: Optional[Path] = None, browser_exe: Optional[str] = None) -> None:
        exe = browser_exe or find_system_chromium_binary()
        if not exe:
            raise RuntimeError("No local Chromium/Edge/Chrome binary found for headless Studio UI tests.")
        self._owns_temp_dir = profile_dir is None
        eff_prof = Path(tempfile.mkdtemp(prefix="cosmos-shared-cdp-")) if profile_dir is None else Path(profile_dir)
        eff_prof.mkdir(parents=True, exist_ok=True)
        self.profile_dir = eff_prof
        self.browser_exe = exe
        self._lock = threading.Lock()
        self._rpc_seq = 1
        self._closed = False
        self._root_cdp = _HeadlessCdpPage(
            eff_prof,
            exe,
            proxy_settings={"server": "", "bypass_semicolon": ""},
            url_validator=None,
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{self._root_cdp.cdp_port}/json/version", timeout=3.0) as v_resp:
            v_doc = json.loads(v_resp.read().decode("utf-8", errors="replace"))
        b_ws_url = str(v_doc.get("webSocketDebuggerUrl") or "")
        if not b_ws_url:
            self._root_cdp.close()
            raise RuntimeError("Headless Chromium `/json/version` did not expose a browser `webSocketDebuggerUrl`.")
        self._browser_ws: Optional[StdlibWebSocketClient] = StdlibWebSocketClient(
            b_ws_url,
            timeout=10.0,
            origin=None,
            auto_connect=True,
        )
        self._active_contexts: Dict[str, str] = {}

    def __enter__(self) -> "SharedBrowserEngine":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    @property
    def cdp_port(self) -> int:
        return int(self._root_cdp.cdp_port)

    @property
    def pid(self) -> int:
        return int(self._root_cdp.pid)

    def _browser_call(self, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 5.0) -> Dict[str, Any]:
        with self._lock:
            if self._browser_ws is None or self._browser_ws.sock is None:
                raise ConnectionError("SharedBrowserEngine WebSocket is closed")
            self._browser_ws.sock.settimeout(max(0.5, float(timeout)))
            cid = self._rpc_seq
            self._rpc_seq += 1
            self._browser_ws.send_json({"id": cid, "method": method, "params": params or {}})
            deadline = time.monotonic() + max(0.5, float(timeout))
            while time.monotonic() < deadline:
                rem = max(0.05, deadline - time.monotonic())
                self._browser_ws.sock.settimeout(rem)
                doc = self._browser_ws.recv_json()
                if doc is None:
                    raise ConnectionError("SharedBrowserEngine WebSocket closed by browser")
                if doc.get("id") == cid:
                    if "error" in doc:
                        raise RuntimeError(f"Browser CDP {method} error: {doc['error']}")
                    res = doc.get("result")
                    return res if isinstance(res, dict) else {}
            raise TimeoutError(f"Browser CDP {method} timed out after {timeout}s")

    def create_isolated_page(self) -> _SharedBrowserPageSession:
        ctx_res = self._browser_call("Target.createBrowserContext", {"disposeOnDetach": True})
        ctx_id = str(ctx_res["browserContextId"])
        tgt_res = self._browser_call(
            "Target.createTarget",
            {"url": "about:blank", "browserContextId": ctx_id},
        )
        tid = str(tgt_res["targetId"])

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        ws_page_url = ""
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            with contextlib.suppress(Exception):
                with opener.open(f"http://127.0.0.1:{self.cdp_port}/json/list", timeout=1.5) as resp:
                    targets = json.loads(resp.read().decode("utf-8", errors="replace"))
                    if isinstance(targets, list):
                        for item in targets:
                            if isinstance(item, dict) and str(item.get("id") or "") == tid:
                                ws_page_url = str(item.get("webSocketDebuggerUrl") or "")
                                if ws_page_url:
                                    break
            if ws_page_url:
                break
            time.sleep(0.03)

        if not ws_page_url:
            self._dispose_isolated_session(tid, ctx_id)
            raise RuntimeError(f"Timed out resolving page WebSocket URL for target {tid} in shared Chromium.")

        self._active_contexts[tid] = ctx_id
        return _SharedBrowserPageSession(
            self,
            browser_context_id=ctx_id,
            target_id=tid,
            ws_url=ws_page_url,
        )

    def _dispose_isolated_session(self, target_id: str, browser_context_id: str) -> None:
        self._active_contexts.pop(target_id, None)
        if self._closed:
            return
        with contextlib.suppress(Exception):
            self._browser_call("Target.closeTarget", {"targetId": target_id}, timeout=2.5)
        with contextlib.suppress(Exception):
            self._browser_call("Target.disposeBrowserContext", {"browserContextId": browser_context_id}, timeout=2.5)

    def new_driver(self, base_url: Optional[str] = None) -> "StudioPageDriver":
        return StudioPageDriver(base_url, shared_engine=self)

    def close(self) -> None:
        if self._closed:
            return
        for tid, ctx_id in list(self._active_contexts.items()):
            self._dispose_isolated_session(tid, ctx_id)
        self._closed = True
        if self._browser_ws is not None:
            with contextlib.suppress(Exception):
                self._browser_ws.close()
            self._browser_ws = None
        with contextlib.suppress(Exception):
            self._root_cdp.close()
        if self._owns_temp_dir:
            shutil.rmtree(self.profile_dir, ignore_errors=True)


class StudioPageDriver:
    """Thin headless CDP capability driver for Cosmos Studio UI tests.

    Supports three 100% compatible instantiation styles:
    1. `with StudioPageDriver(tmp_path / "cdp_prof") as drv:` (isolated process per profile_dir)
    2. `with StudioPageDriver(srv.base_url) as drv:` (auto temp profile_dir + initial `goto(srv.base_url)`)
    3. `with StudioPageDriver(srv.base_url, shared_engine=shared_browser_engine) as drv:` (isolated
       `BrowserContext` inside a module-scoped shared Chromium process, zero cold-start overhead).

    All waits use condition polling (`wait_until`) rather than fixed `wait_for_timeout`
    sleeps, and clipboard calls are intercepted in-page (including pre-document via
    `Page.addScriptToEvaluateOnNewDocument`) so the host OS clipboard is never modified.
    """

    def __init__(
        self,
        profile_dir: Optional[Union[Path, str]] = None,
        browser_exe: Optional[str] = None,
        *,
        shared_engine: Optional[SharedBrowserEngine] = None,
        base_url: Optional[str] = None,
    ) -> None:
        initial_url = (base_url or "").strip()
        resolved_prof_arg: Optional[Path] = None
        if isinstance(profile_dir, str) and profile_dir.strip().lower().startswith(("http://", "https://")):
            if not initial_url:
                initial_url = profile_dir.strip()
        elif profile_dir is not None:
            resolved_prof_arg = Path(profile_dir)

        self.base_url: str = initial_url.rstrip("/") if initial_url else ""
        self._shared_engine = shared_engine
        self._owns_temp_profile = False

        if shared_engine is not None:
            self.profile_dir = resolved_prof_arg or shared_engine.profile_dir
            self.browser_exe = shared_engine.browser_exe
            self.cdp: Any = shared_engine.create_isolated_page()
        else:
            exe = browser_exe or find_system_chromium_binary()
            if not exe:
                raise RuntimeError("No local Chromium/Edge/Chrome binary found for headless Studio UI tests.")
            if resolved_prof_arg is None:
                resolved_prof_arg = Path(tempfile.mkdtemp(prefix="cosmos-studio-cdp-"))
                self._owns_temp_profile = True
            resolved_prof_arg.mkdir(parents=True, exist_ok=True)
            self.profile_dir = resolved_prof_arg
            self.browser_exe = exe
            self.cdp = _HeadlessCdpPage(
                resolved_prof_arg,
                exe,
                proxy_settings={"server": "", "bypass_semicolon": ""},
                url_validator=None,
            )

        with contextlib.suppress(Exception):
            self.cdp._cdp_call(
                "Page.addScriptToEvaluateOnNewDocument",
                {"source": _STUDIO_RUNTIME_PROBE_BOOT_SCRIPT},
            )

        if initial_url:
            self.goto(initial_url)

    def __enter__(self) -> "StudioPageDriver":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.cdp.close()
        if self._owns_temp_profile and self._shared_engine is None:
            shutil.rmtree(self.profile_dir, ignore_errors=True)

    def set_viewport(
        self,
        width: int,
        height: int,
        *,
        mobile: bool = False,
        device_scale_factor: int = 1,
    ) -> None:
        self.cdp._cdp_call(
            "Emulation.setDeviceMetricsOverride",
            {
                "width": width,
                "height": height,
                "deviceScaleFactor": device_scale_factor,
                "mobile": mobile,
            },
        )
        # On `about:blank` without a viewport meta tag, mobile emulation defaults innerWidth to 980px
        # until a responsive document is loaded; only wait for innerWidth match when applicable.
        self.wait_until(
            """(args) => {
                if (args.mobile && (location.href === 'about:blank' || !document.querySelector('meta[name="viewport"]'))) {
                    return true;
                }
                return Math.abs(window.innerWidth - args.w) <= 2;
            }""",
            arg={"w": width, "mobile": mobile},
            timeout_sec=3.0,
            description=f"viewport width == {width}",
        )

    def evaluate(self, js_expr: str, *args: Any) -> Any:
        return self.cdp.evaluate(js_expr, *args)

    def screenshot(self, *, full_page: bool = False) -> bytes:
        return self.cdp.screenshot(full_page=full_page)

    def wait_until(
        self,
        js_predicate: str,
        *,
        arg: Any = None,
        timeout_sec: float = 6.0,
        interval_sec: float = 0.05,
        description: str = "condition",
    ) -> Any:
        """Poll `js_predicate` until it returns a truthy value or raise TimeoutError."""
        deadline = time.monotonic() + timeout_sec
        last_val: Any = None
        while time.monotonic() < deadline:
            if arg is None:
                last_val = self.cdp.evaluate(js_predicate)
            else:
                last_val = self.cdp.evaluate(js_predicate, arg)
            if last_val:
                return last_val
            time.sleep(interval_sec)
        raise TimeoutError(f"StudioPageDriver.wait_until timed out ({timeout_sec}s) waiting for: {description} (last={last_val!r})")

    def install_runtime_probes(self) -> None:
        """Attach in-page JS error, console.error, and non-destructive clipboard probes."""
        self.cdp.evaluate(_STUDIO_RUNTIME_PROBE_FN)

    def goto(self, url: str, *, wait_studio_ready: bool = True, default_lang: Optional[str] = "zh") -> None:
        target_url = f"{self.base_url}{url}" if (url.startswith("/") and self.base_url) else url
        if not self.base_url and target_url.startswith(("http://", "https://")):
            m_origin = re.match(r"^(https?://[^/?#]+)", target_url)
            if m_origin:
                self.base_url = m_origin.group(1)
        self.cdp.goto(target_url)
        self.wait_until(
            """() => document.readyState === 'complete' &&
                Array.from(document.querySelectorAll('link[rel="stylesheet"]')).every(l => Boolean(l.sheet))""",
            timeout_sec=8.0,
            description="document.readyState === 'complete' and stylesheets loaded",
        )
        self.install_runtime_probes()
        if wait_studio_ready:
            self.wait_until(
                """() => {
                    const badge = document.getElementById('service-status-badge');
                    const boot = document.getElementById('studio-boot-data');
                    const tutBadge = document.getElementById('tut-status-badge');
                    const hasBody = Boolean(document.body && document.body.innerText.trim().length > 0);
                    return hasBody && Boolean((badge && boot) || tutBadge);
                }""",
                timeout_sec=8.0,
                description="Studio or Tutorials initial DOM hydration",
            )
            if default_lang in ("zh", "en"):
                self.cdp.evaluate(
                    """(lang) => {
                        if (window.WebAI2PCI18n && typeof window.WebAI2PCI18n.setLang === 'function') {
                            if (window.WebAI2PCI18n.getLang() !== lang) {
                                window.WebAI2PCI18n.setLang(lang);
                            }
                        }
                    }""",
                    default_lang,
                )

    def trigger_poll(self) -> None:
        self.cdp.evaluate("() => { window.dispatchEvent(new Event('focus')); }")

    def get_runtime_diagnostics(self) -> Dict[str, Any]:
        return self.cdp.evaluate(
            """() => ({
                jsErrors: (window.__jsErrors || []).slice(),
                consoleErrors: (window.__consoleErrors || []).slice(),
                copiedHistory: (window.__copiedHistory || []).slice(),
            })"""
        )

    # ------------------------------------------------------------------
    # Cross-test Reusable Business Actions
    # ------------------------------------------------------------------

    def open_settings(self, category: str = "gateways") -> None:
        self.cdp.evaluate(
            """(cat) => {
                const sv = document.getElementById('settings-view');
                if (!sv || !sv.classList.contains('active')) {
                    const openBtn = document.getElementById('open-settings-btn');
                    if (openBtn) openBtn.click();
                    else if (window.__cosmosStudioNav) window.__cosmosStudioNav.openSettings(cat);
                }
                const navBtn = document.querySelector(`.settings-nav-btn[data-settings-cat="${cat}"]`);
                if (navBtn) navBtn.click();
            }""",
            category,
        )
        self.wait_until(
            """(cat) => {
                const sv = document.getElementById('settings-view');
                const pane = document.getElementById('settings-pane-' + cat);
                return Boolean(sv && sv.classList.contains('active') && pane && pane.classList.contains('active'));
            }""",
            arg=category,
            timeout_sec=5.0,
            description=f"settings pane '{category}' active",
        )

    def close_settings(self) -> None:
        self.cdp.evaluate(
            """() => {
                const sv = document.getElementById('settings-view');
                if (sv && sv.classList.contains('active')) {
                    const closeBtn = document.getElementById('close-settings-btn');
                    if (closeBtn) closeBtn.click();
                    else if (window.__cosmosStudioNav) window.__cosmosStudioNav.closeSettings();
                }
            }"""
        )
        self.wait_until(
            """() => {
                const wb = document.getElementById('workbench-view');
                return Boolean(wb && wb.classList.contains('active'));
            }""",
            timeout_sec=5.0,
            description="workbench view active",
        )

    def unlock_session(self, password: str) -> None:
        self.cdp.evaluate(
            """(pw) => {
                const inp = document.getElementById('session-pw-input');
                const form = document.getElementById('session-unlock-form');
                if (inp) inp.value = pw;
                if (form) form.dispatchEvent(new Event('submit', { cancelable: true }));
            }""",
            password,
        )
        self.wait_until(
            "() => Boolean(document.getElementById('session-unlock-bar')?.classList.contains('unlocked'))",
            timeout_sec=6.0,
            description="session unlocked",
        )

    def toggle_gateway(self, gw_id: str, *, enabled: Optional[bool] = None) -> Dict[str, Any]:
        self.open_settings("gateways")
        current = self.cdp.evaluate(
            """(gid) => {
                const sw = document.querySelector(`[data-gw-switch="${gid}"]`);
                return sw ? { checked: Boolean(sw.checked), disabled: Boolean(sw.disabled) } : null;
            }""",
            gw_id,
        )
        if current is None:
            raise RuntimeError(f"Gateway switch not found for gateway_id={gw_id!r}")
        target = (not current["checked"]) if enabled is None else bool(enabled)
        if current["checked"] != target:
            self.cdp.evaluate(
                """(gid) => {
                    const sw = document.querySelector(`[data-gw-switch="${gid}"]`);
                    if (sw) sw.click();
                }""",
                gw_id,
            )
            self.wait_until(
                """(args) => {
                    const sw = document.querySelector(`[data-gw-switch="${args.gid}"]`);
                    const pill = document.getElementById('gw-pill-' + args.gid);
                    if (!sw || sw.disabled) return false;
                    if (Boolean(sw.checked) !== args.target) return false;
                    if (!args.target) return pill && pill.textContent.trim() === '未开启';
                    return Boolean(pill && pill.textContent.trim() !== '未开启');
                }""",
                arg={"gid": gw_id, "target": target},
                timeout_sec=6.0,
                description=f"gateway '{gw_id}' toggled to {target}",
            )
        return self.cdp.evaluate(
            """(gid) => {
                const sw = document.querySelector(`[data-gw-switch="${gid}"]`);
                const pill = document.getElementById('gw-pill-' + gid);
                return {
                    checked: Boolean(sw && sw.checked),
                    pillText: pill ? pill.textContent.trim() : '',
                };
            }""",
            gw_id,
        )

    def add_workspace(self, path: str | Path, *, readonly: bool = False) -> Dict[str, Any]:
        self.close_settings()
        path_str = str(path)
        name_token = Path(path_str).name
        self.cdp.evaluate(
            """(args) => {
                const chk = document.getElementById('chk-add-ws-readonly');
                if (chk) chk.checked = Boolean(args.readonly);
                const inp = document.getElementById('manual-ws-input');
                if (inp) inp.value = args.path;
                const btn = document.getElementById('add-manual-ws-btn');
                if (btn) btn.click();
            }""",
            {"path": path_str, "readonly": readonly},
        )
        return self.wait_until(
            """(nameTok) => {
                const listEl = document.getElementById('workspace-roots-list');
                if (!listEl) return false;
                const rows = Array.from(listEl.querySelectorAll('.ws-row'));
                const matched = rows.find(r => (r.textContent || '').includes(nameTok));
                if (!matched) return false;
                const tag = matched.querySelector('.ws-path .tag');
                const chk = document.getElementById('chk-add-ws-readonly');
                return {
                    ok: true,
                    badgeText: tag ? tag.textContent.trim() : '',
                    readonlyChkReset: chk ? !chk.checked : true,
                    permSelectCount: document.querySelectorAll('.ws-perm-select').length,
                };
            }""",
            arg=name_token,
            timeout_sec=6.0,
            description=f"workspace '{name_token}' added to list",
        )

    def set_safety_mode(self, mode: str) -> Dict[str, Any]:
        self.close_settings()
        self.cdp.evaluate(
            """(m) => {
                const btn = document.querySelector(`[data-target-safety="${m}"]`);
                if (btn) btn.click();
            }""",
            mode,
        )
        return self.wait_until(
            """(m) => {
                const card = document.querySelector(`#safety-mode-cards .safety-card[data-safety="${m}"]`);
                if (!card || !card.classList.contains('active')) return false;
                const badge = document.getElementById('service-status-badge');
                const dot = document.getElementById('service-status-dot');
                const txt = document.getElementById('service-status-text');
                const banner = document.getElementById('workspace-fullpower-banner');
                return {
                    mode: m,
                    badgeClass: badge ? badge.className : '',
                    dotClass: dot ? dot.className : '',
                    statusText: txt ? txt.textContent.trim() : '',
                    fullpowerBannerVisible: banner ? getComputedStyle(banner).display !== 'none' : false,
                };
            }""",
            arg=mode,
            timeout_sec=6.0,
            description=f"safety mode '{mode}' active",
        )

    def select_host_scene(self, scene: str) -> None:
        self.close_settings()
        self.cdp.evaluate(
            """(sc) => {
                const btn = document.querySelector(`.host-seg-btn[data-host-scene="${sc}"]`);
                if (btn) btn.click();
            }""",
            scene,
        )
        self.wait_until(
            """(sc) => {
                const panel = document.getElementById('host-panel-' + sc);
                return Boolean(panel && panel.classList.contains('active'));
            }""",
            arg=scene,
            timeout_sec=4.0,
            description=f"host scene '{scene}' active",
        )

    def set_appearance(self, *, style_pack: Optional[str] = None, theme: Optional[str] = None) -> Dict[str, str]:
        self.cdp.evaluate(
            """(args) => {
                if (args.style_pack) {
                    const btn = document.querySelector(`[data-w2p-style="${args.style_pack}"]`);
                    if (btn) btn.click();
                    else if (window.WebAI2PCBrand && typeof window.WebAI2PCBrand.setStylePack === 'function') {
                        window.WebAI2PCBrand.setStylePack(args.style_pack);
                    } else {
                        document.documentElement.setAttribute('data-style-pack', args.style_pack);
                    }
                }
                if (args.theme) {
                    const btn = document.querySelector(`[data-w2p-theme="${args.theme}"]`);
                    if (btn) btn.click();
                    else if (window.WebAI2PCBrand && typeof window.WebAI2PCBrand.setTheme === 'function') {
                        window.WebAI2PCBrand.setTheme(args.theme);
                    } else {
                        document.documentElement.setAttribute('data-theme', args.theme);
                    }
                }
            }""",
            {"style_pack": style_pack, "theme": theme},
        )
        return self.wait_until(
            """(args) => {
                const curPack = document.documentElement.getAttribute('data-style-pack') || '';
                const curTheme = document.documentElement.getAttribute('data-theme') || '';
                if (args.style_pack && curPack !== args.style_pack) return false;
                if (args.theme && curTheme !== args.theme) return false;
                return { style_pack: curPack, theme: curTheme };
            }""",
            arg={"style_pack": style_pack, "theme": theme},
            timeout_sec=3.0,
            description=f"appearance pack={style_pack} theme={theme}",
        )
