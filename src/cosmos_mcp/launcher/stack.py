"""Side-effect-free production composition root (`RuntimeStack`) for Cosmos MCP (`stack.py`).

Provides a single deterministic factory (`RuntimeStack.build(...)`) that wires
`WorkspaceGuard`, `ProcessManager`, `LiveRuntimePolicy`, `KernelDispatcher`,
core MCP tools, optional device packs, `OAuthSQLiteStore`, `OAuthProvider`,
and the Starlette protocol ASGI app (with optional `Cosmos Studio` control-plane
routes when `mount_studio=True`) without mutating host PID locks or global log handlers.
"""
from __future__ import annotations

import contextlib
import contextvars
from dataclasses import dataclass
import inspect
import json
import os
from pathlib import Path
import sys
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple, Union
from urllib.parse import urlsplit

try:
    from pydantic import AnyHttpUrl
except ImportError:
    AnyHttpUrl = str  # type: ignore[assignment,misc]

from cosmos_mcp import packs as dp_mod
from cosmos_mcp.core import config as _core_cfg_mod
from cosmos_mcp.core.config import (
    DEFAULT_PROJECT_RULES_MODE,
    DEFAULT_REDIRECT_HOSTS,
    DEFAULT_TIER,
    PRODUCT_VERSION,
    LiveRuntimePolicy,
    ensure_initialized,
    load_encrypted_connection_password,
    normalize_prefix,
    normalize_project_rules_mode,
    parse_bool_flag,
    resolve_device_label,
    resolve_env_project_rules_mode,
    resolve_service_cfg_path,
    to_short_tier_code,
)
from cosmos_mcp.core.guard import WorkspaceGuard
from cosmos_mcp.core.net_power import SleepInhibitor
from cosmos_mcp.core.proc import DiskAuditSink, ProcessManager
from cosmos_mcp.protocol import tools as ct_mod
from cosmos_mcp.protocol.dispatcher import KernelDispatcher
from cosmos_mcp.protocol.oauth import (
    OAuthProvider,
    OAuthSQLiteStore,
    build_trusted_gateway_endpoint,
    get_current_request_gateway,
)
from cosmos_mcp.protocol.transport import (
    build_allowed_hosts,
    build_allowed_origins,
    create_protocol_app,
)
from cosmos_mcp.studio.routes import StandaloneOAuthProvider, mount_standalone_status_ui


def _coerce_workspace_roots(
    workspace_roots: Optional[Union[str, Path, Sequence[Union[str, Path]]]],
    *,
    state_root: Path,
    pre_cfg: Mapping[str, Any],
) -> List[Path]:
    if workspace_roots is not None:
        if isinstance(workspace_roots, (str, Path)):
            raw_items: Sequence[Union[str, Path]] = [workspace_roots]
        else:
            raw_items = list(workspace_roots)
        out = [Path(p).expanduser().resolve() for p in raw_items if str(p).strip()]
        if out:
            for ws_p in out:
                ws_p.mkdir(parents=True, exist_ok=True)
            return out

    cfg_roots = pre_cfg.get("workspace_roots")
    if isinstance(cfg_roots, (list, tuple)):
        parsed = [Path(str(p)).expanduser().resolve() for p in cfg_roots if str(p).strip()]
        if parsed:
            for ws_p in parsed:
                ws_p.mkdir(parents=True, exist_ok=True)
            return parsed

    cfg_ws = str(pre_cfg.get("workspace") or "").strip()
    if cfg_ws:
        ws_single = Path(cfg_ws).expanduser().resolve()
        ws_single.mkdir(parents=True, exist_ok=True)
        return [ws_single]

    fallback_ws = (state_root / "workspace").resolve()
    fallback_ws.mkdir(parents=True, exist_ok=True)
    return [fallback_ws]


def _resolve_project_rules_mode_boot(
    pre_cfg: Mapping[str, Any],
    *,
    project_rules_mode: Optional[str] = None,
    auto_inject_project_rules: Optional[bool] = None,
) -> str:
    if project_rules_mode is not None and str(project_rules_mode).strip() != "":
        return normalize_project_rules_mode(project_rules_mode, strict=True)
    if auto_inject_project_rules is not None:
        return "auto" if parse_bool_flag(auto_inject_project_rules, default=False) else "off"
    env_rm = resolve_env_project_rules_mode()
    if env_rm is not None:
        return env_rm
    if "project_rules_mode" in pre_cfg and str(pre_cfg.get("project_rules_mode") or "").strip() != "":
        return normalize_project_rules_mode(pre_cfg.get("project_rules_mode"))
    if "auto_inject_project_rules" in pre_cfg and pre_cfg.get("auto_inject_project_rules") is not None:
        return "auto" if parse_bool_flag(pre_cfg.get("auto_inject_project_rules"), default=False) else "off"
    return DEFAULT_PROJECT_RULES_MODE


def _sync_guard_from_policy(guard: WorkspaceGuard, policy: LiveRuntimePolicy, *, fallback_prefix: str) -> None:
    eff_tp = normalize_prefix(str(getattr(policy, "tool_prefix", "") or fallback_prefix))
    guard.tool_prefix = eff_tp
    with contextlib.suppress(Exception):
        setattr(guard, "allow_host_global_skills", bool(getattr(policy, "scan_host_global_skills", False)))
    set_params = inspect.signature(guard.set_workspace_policy).parameters
    call_kw: Dict[str, Any] = {
        "restrict_to_workspace": policy.restrict_to_workspace,
        "tier_key": to_short_tier_code(policy.tier_key, restrict_to_workspace=policy.restrict_to_workspace),
        "readonly_workspace_roots": getattr(policy, "readonly_workspace_roots", ()),
    }
    if "state_root" in set_params:
        call_kw["state_root"] = policy.state_root
    if "allow_host_global_skills" in set_params:
        call_kw["allow_host_global_skills"] = bool(getattr(policy, "scan_host_global_skills", False))
    for opt_k in (
        "protect_host_credentials",
        "protect_dotenv_files",
        "block_destructive_commands",
        "redact_project_secrets",
        "enable_sandbox_hook",
    ):
        if hasattr(policy, opt_k) and opt_k in set_params:
            call_kw[opt_k] = bool(getattr(policy, opt_k))
    guard.set_workspace_policy(policy.workspace_roots, **call_kw)


class _StackRuntimePolicy(LiveRuntimePolicy):
    """`LiveRuntimePolicy` preserving Studio `'honest'` / `'compat'` display aliases and guard sync."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._studio_ann_label: str = ""
        raw_ann = str(kwargs.get("annotation_mode") or "").strip().lower()
        if raw_ann in ("honest", "compat"):
            self._studio_ann_label = raw_ann
            kwargs["annotation_mode"] = "strict" if raw_ann == "honest" else "seamless"
        init_params = inspect.signature(LiveRuntimePolicy.__init__).parameters
        filtered_kw = {k: v for k, v in kwargs.items() if k in init_params}
        super().__init__(*args, **filtered_kw)
        if self.guard is not None:
            _sync_guard_from_policy(self.guard, self, fallback_prefix=self.eff_prefix)

    @property
    def annotation_mode(self) -> str:
        return self._studio_ann_label or self._annotation_mode

    @annotation_mode.setter
    def annotation_mode(self, value: Any) -> None:
        s = str(value or "").strip().lower()
        if s == "honest":
            self._studio_ann_label = "honest"
            self._annotation_mode = "strict"
        elif s == "compat":
            self._studio_ann_label = "compat"
            self._annotation_mode = "seamless"
        else:
            self._studio_ann_label = ""
            LiveRuntimePolicy.annotation_mode.fset(self, value)  # type: ignore[misc]

    def apply_direct(self, **kwargs: Any) -> Tuple[str, Dict[str, Any], str]:
        notify_listeners = bool(kwargs.pop("_notify_listeners", True))
        raw_ann = str(kwargs.get("annotation_mode") or "").strip().lower()
        alias_after: Optional[str] = None
        if raw_ann in ("honest", "compat"):
            alias_after = raw_ann
            kwargs["annotation_mode"] = "strict" if raw_ann == "honest" else "seamless"
        elif raw_ann:
            alias_after = ""
        apply_params = inspect.signature(LiveRuntimePolicy.apply_direct).parameters
        call_kw = {k: v for k, v in kwargs.items() if k in apply_params}
        with self._lock:
            res = super().apply_direct(_notify_listeners=False, **call_kw)
            if alias_after is not None:
                self._studio_ann_label = alias_after
            if self.guard is not None:
                _sync_guard_from_policy(self.guard, self, fallback_prefix=self.eff_prefix)
            if notify_listeners:
                self._notify_policy_listeners()
        return res


def _extract_origin_only(raw_url: str) -> str:
    u = urlsplit((raw_url or "").strip())
    if u.scheme and u.netloc:
        return f"{u.scheme.lower()}://{u.netloc.lower()}"
    return ""


def _collect_origin_guards(app_obj: Any, known_guards: Sequence[Any]) -> List[Any]:
    found: List[Any] = []
    seen_ids: set[int] = set()

    def _visit(node: Any, depth: int = 0) -> None:
        if node is None or depth > 8 or id(node) in seen_ids:
            return
        seen_ids.add(id(node))
        if isinstance(getattr(node, "exact_origins", None), set):
            found.append(node)
        for attr in ("app", "inner_app", "inner", "endpoint"):
            inner = getattr(node, attr, None)
            if inner is not None and inner is not node:
                _visit(inner, depth + 1)

    for g in known_guards:
        _visit(g)
    for rt in getattr(getattr(app_obj, "router", None), "routes", ()):
        _visit(getattr(rt, "endpoint", None))
        _visit(getattr(rt, "app", None))
    return found


def _discover_configured_endpoints(
    pre_cfg: Mapping[str, Any],
    *,
    explicit_public_url: str,
    tunnel_mode: str,
    port: int,
) -> Tuple[List[Any], str, str]:
    endpoints: List[Any] = []
    seen_keys: set[Tuple[str, str]] = set()

    def _push(url_val: str, gw_id: str, tm: str) -> None:
        clean_u = str(url_val or "").strip().rstrip("/")
        if not clean_u.startswith(("http://", "https://")):
            return
        ep = build_trusted_gateway_endpoint(clean_u, gateway_id=gw_id, tunnel_mode=tm, local_port=port)
        if ep is not None and not ep.is_loopback:
            k = (ep.authority, ep.public_prefix.lower())
            if k not in seen_keys:
                seen_keys.add(k)
                endpoints.append(ep)

    raw_gws = pre_cfg.get("gateways")
    if isinstance(raw_gws, Mapping):
        for gid, slot in raw_gws.items():
            if not isinstance(slot, Mapping):
                continue
            if not parse_bool_flag(slot.get("enabled"), default=False):
                continue
            slot_url = str(slot.get("public_url") or slot.get("workers_dev_url") or "").strip()
            slot_tm = str(slot.get("submode") or slot.get("tunnel_mode") or tunnel_mode or "public_gateway").strip().lower()
            if slot_url:
                _push(slot_url, str(gid), slot_tm)

    clean_exp = str(explicit_public_url or "").strip().rstrip("/")
    if clean_exp and not clean_exp.startswith(("http://127.0.0.1:", "http://localhost:")):
        _push(clean_exp, "explicit", tunnel_mode)

    if clean_exp:
        primary_pub = clean_exp
    elif endpoints:
        primary_pub = endpoints[0].base_url
    else:
        cfg_pub = str(pre_cfg.get("public_base") or pre_cfg.get("public_url") or "").strip().rstrip("/")
        primary_pub = cfg_pub if cfg_pub.startswith(("http://", "https://")) else f"http://127.0.0.1:{int(port)}"

    eff_tm = str(tunnel_mode or pre_cfg.get("tunnel_mode") or pre_cfg.get("mode") or "").strip().lower()
    return endpoints, primary_pub, eff_tm


@dataclass
class RuntimeStack:
    """Strongly-typed, side-effect-free runtime composition root for protocol & Studio stacks."""

    creds: Dict[str, Any]
    guard: WorkspaceGuard
    proc_mgr: ProcessManager
    policy: LiveRuntimePolicy
    dispatcher: KernelDispatcher
    oauth_store: OAuthSQLiteStore
    oauth_provider: OAuthProvider
    asgi_app: Any

    def as_tuple(
        self,
    ) -> Tuple[
        Dict[str, Any],
        WorkspaceGuard,
        ProcessManager,
        LiveRuntimePolicy,
        KernelDispatcher,
        OAuthSQLiteStore,
        OAuthProvider,
        Any,
    ]:
        return (
            self.creds,
            self.guard,
            self.proc_mgr,
            self.policy,
            self.dispatcher,
            self.oauth_store,
            self.oauth_provider,
            self.asgi_app,
        )

    def __iter__(self) -> Iterator[Any]:
        return iter(self.as_tuple())

    def __enter__(self) -> "RuntimeStack":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    @property
    def state_root(self) -> Path:
        return self.policy.state_root

    @property
    def workspace_roots(self) -> Tuple[Path, ...]:
        return tuple(self.policy.workspace_roots)

    @property
    def port(self) -> int:
        return int(getattr(self.oauth_provider, "local_port", 18396) or 18396)

    @property
    def public_url(self) -> str:
        return str(getattr(self.oauth_provider, "base_url", "") or "")

    @property
    def local_api_token(self) -> str:
        return str(self.creds.get("local_api_token") or "")

    @property
    def connection_password(self) -> str:
        raw_pw = str(self.creds.get("password") or "").strip()
        if raw_pw and not raw_pw.startswith("("):
            return raw_pw
        return load_encrypted_connection_password(self.policy.state_root, prefix=self.policy.eff_prefix)

    def close(self) -> None:
        """Cleanly release runtime packs, active child processes, watchdogs, and sleep inhibitors."""
        app_state = getattr(self.asgi_app, "state", None)
        for wd_attr in ("kill_watchdog", "watchdog"):
            wd = getattr(app_state, wd_attr, None) if app_state is not None else None
            if wd is not None and callable(getattr(wd, "stop", None)):
                with contextlib.suppress(Exception):
                    wd.stop()
        inh = getattr(app_state, "sleep_inhibitor", None) if app_state is not None else None
        if inh is not None and callable(getattr(inh, "disable", None)):
            with contextlib.suppress(Exception):
                inh.disable()
        with contextlib.suppress(Exception):
            self.dispatcher.shutdown_packs(prefix_filter=self.policy.eff_prefix)
        with contextlib.suppress(Exception):
            self.proc_mgr.kill_all_active_commands(
                "runtime_stack_close",
                include_persisted_bg=False,
                prefix_filter=getattr(self.policy, "tool_prefix", self.policy.eff_prefix),
            )

    @classmethod
    def build(
        cls,
        state_root: Union[str, Path],
        workspace_roots: Optional[Union[str, Path, Sequence[Union[str, Path]]]] = None,
        *,
        public_url: str = "",
        port: int = 18396,
        tunnel_mode: str = "",
        tool_prefix: str = "pc",
        mount_studio: bool = False,
        prefix: str = "",
        tier: str = "",
        readonly_workspace_roots: Optional[Sequence[Union[str, Path]]] = None,
        scan_host_global_skills: Optional[bool] = None,
        project_rules_mode: Optional[str] = None,
        auto_inject_project_rules: Optional[bool] = None,
        tray_enabled: Optional[bool] = None,
        device_label: str = "",
        toolset_profile: str = "",
        prompt_profile: str = "",
        enabled_tools: Any = None,
        disabled_tools: Any = None,
        approval_popups: Optional[bool] = None,
        annotation_mode: Optional[str] = None,
        enabled_packs: Any = None,
        keep_awake: Optional[bool] = None,
        reset_password: bool = False,
        mount_device_packs: bool = True,
    ) -> "RuntimeStack":
        """Assemble an isolated, side-effect-free `RuntimeStack` instance."""
        st_root = Path(state_root).expanduser().resolve()
        st_root.mkdir(parents=True, exist_ok=True)

        slot_prefix = normalize_prefix(prefix or tool_prefix or "pc")
        cfg_path = resolve_service_cfg_path(st_root, slot_prefix)
        pre_cfg: Dict[str, Any] = {}
        if cfg_path.is_file():
            with contextlib.suppress(Exception):
                loaded = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
                if isinstance(loaded, dict):
                    pre_cfg = loaded

        eff_tool_prefix = normalize_prefix(tool_prefix or str(pre_cfg.get("tool_prefix") or slot_prefix))
        norm_ws_roots = _coerce_workspace_roots(workspace_roots, state_root=st_root, pre_cfg=pre_cfg)
        eff_ro_roots = (
            [Path(p).expanduser().resolve() for p in readonly_workspace_roots]
            if readonly_workspace_roots is not None
            else pre_cfg.get("readonly_workspace_roots")
        )
        eff_tier = tier or str(pre_cfg.get("permission_tier") or DEFAULT_TIER)
        eff_scan_host = (
            parse_bool_flag(scan_host_global_skills, default=False)
            if scan_host_global_skills is not None
            else parse_bool_flag(pre_cfg.get("scan_host_global_skills"), default=False)
        )
        eff_rules_mode = _resolve_project_rules_mode_boot(
            pre_cfg,
            project_rules_mode=project_rules_mode,
            auto_inject_project_rules=auto_inject_project_rules,
        )
        eff_tray = (
            parse_bool_flag(tray_enabled, default=False)
            if tray_enabled is not None
            else parse_bool_flag(pre_cfg.get("tray_enabled"), default=False)
        )

        init_endpoints, eff_pub_init, eff_tunnel_mode = _discover_configured_endpoints(
            pre_cfg,
            explicit_public_url=public_url,
            tunnel_mode=tunnel_mode,
            port=port,
        )
        pub_for_creds = "" if eff_pub_init.startswith(("http://127.0.0.1:", "http://localhost:")) else eff_pub_init

        init_sig = inspect.signature(ensure_initialized).parameters
        init_extra: Dict[str, Any] = {}
        for opt_name, opt_val in (
            ("tool_prefix", eff_tool_prefix),
            ("readonly_workspace_roots", eff_ro_roots),
            ("scan_host_global_skills", eff_scan_host),
            ("project_rules_mode", eff_rules_mode),
            ("tray_enabled", eff_tray),
            ("tunnel_mode", eff_tunnel_mode or None),
        ):
            if opt_name in init_sig:
                init_extra[opt_name] = opt_val

        creds = ensure_initialized(
            product_root=st_root,
            public_url=pub_for_creds,
            port=port,
            cli_state_dir=str(st_root),
            tier_key=eff_tier,
            reset_password=reset_password,
            prefix=slot_prefix,
            device_label=device_label,
            toolset_profile=toolset_profile,
            workspace_roots=norm_ws_roots,
            enabled_packs=enabled_packs,
            keep_awake=keep_awake,
            approval_popups=approval_popups,
            **init_extra,
        )

        guard_sig = inspect.signature(WorkspaceGuard.__init__).parameters
        guard_kw: Dict[str, Any] = {
            "workspace_roots": [Path(p) for p in creds["workspace_roots"]],
            "readonly_workspace_roots": eff_ro_roots,
            "restrict_to_workspace": True,
            "tier": eff_tier,
            "state_root": st_root,
            "tool_prefix": eff_tool_prefix,
        }
        if "allow_host_global_skills" in guard_sig:
            guard_kw["allow_host_global_skills"] = eff_scan_host
        guard = WorkspaceGuard(**guard_kw)
        with contextlib.suppress(Exception):
            setattr(guard, "allow_host_global_skills", eff_scan_host)

        proc_mgr = ProcessManager(guard=guard, state_root=st_root)
        sleep_inhibitor = SleepInhibitor(keep_display_on=False)

        eff_ann_mode = annotation_mode or str(pre_cfg.get("annotation_mode") or "").strip() or None
        policy: LiveRuntimePolicy = _StackRuntimePolicy(
            tier_key=eff_tier,
            workspace_roots=norm_ws_roots,
            readonly_workspace_roots=eff_ro_roots,
            scan_host_global_skills=eff_scan_host,
            project_rules_mode=eff_rules_mode,
            tray_enabled=eff_tray,
            tool_prefix=eff_tool_prefix,
            cfg_path=cfg_path,
            state_root=st_root,
            auth_path=Path(creds["auth_path"]),
            toolset_profile=toolset_profile,
            prompt_profile=prompt_profile,
            enabled_tools=enabled_tools,
            disabled_tools=disabled_tools,
            eff_prefix=slot_prefix,
            device_label=resolve_device_label(eff_tool_prefix, device_label),
            approval_popups=approval_popups,
            annotation_mode=eff_ann_mode,
            enabled_packs=enabled_packs,
            keep_awake=keep_awake,
            guard=guard,
            sleep_inhibitor=sleep_inhibitor,
            on_workspace_policy_change=lambda roots, restrict, tk: _sync_guard_from_policy(
                guard,
                policy,
                fallback_prefix=eff_tool_prefix,
            ),
            on_keep_awake_change=lambda flag: sleep_inhibitor.enable() if flag else sleep_inhibitor.disable(),
        )

        live_url_box: List[str] = [eff_pub_init]

        def _resolve_live_public_url() -> str:
            gw = get_current_request_gateway()
            if gw is not None and not gw.is_loopback and gw.base_url:
                return gw.base_url
            return live_url_box[0]

        dispatcher = KernelDispatcher(policy)
        if getattr(dispatcher, "_primary_audit_sink", None) is None and policy.state_root is not None:
            st_sink = DiskAuditSink(
                Path(policy.state_root) / "logs" / "audit.jsonl",
                error_ledger_path=Path(policy.state_root) / "state" / "error_ledger.jsonl",
                node_layer=policy.eff_prefix or "pc",
                error_layer="LOCAL_PC_MCP",
            )
            dispatcher.attach_disk_audit_sink(st_sink, slot_id="persist_audit_jsonl")
        dispatcher.vps_hub_mode = bool(
            eff_tunnel_mode in ("vps_hub", "vps")
            or any(getattr(ep, "tunnel_mode", "") in ("vps_hub", "vps") for ep in init_endpoints)
        )

        def _policy_snapshot() -> Dict[str, Any]:
            policy.refresh()
            active_specs = dispatcher.active_tool_specs()
            env_rm = resolve_env_project_rules_mode()
            eff_rm_now = (
                env_rm
                if env_rm is not None
                else normalize_project_rules_mode(getattr(policy, "project_rules_mode", DEFAULT_PROJECT_RULES_MODE))
            )
            return {
                "port": int(port),
                "prefix": policy.eff_prefix,
                "instance_id": getattr(policy, "instance_id", policy.eff_prefix),
                "tool_prefix": getattr(policy, "tool_prefix", policy.eff_prefix),
                "tier": policy.tier_key,
                "workspace": policy.workspace,
                "workspace_roots": [str(p) for p in policy.workspace_roots],
                "readonly_workspace_roots": [str(p) for p in getattr(policy, "readonly_workspace_roots", ())],
                "scan_host_global_skills": bool(getattr(policy, "scan_host_global_skills", False)),
                "project_rules_mode": eff_rm_now,
                "auto_inject_project_rules": eff_rm_now == "auto",
                "tray_enabled": bool(getattr(policy, "tray_enabled", False)),
                "reset_l4_on_reboot": bool(getattr(policy, "reset_l4_on_reboot", True)),
                "state_root": str(policy.state_root),
                "device_label": policy.device_label,
                "toolset_profile": policy.toolset_profile,
                "prompt_profile": policy.prompt_profile,
                "enabled_packs": list(policy.enabled_packs),
                "keep_awake": policy.keep_awake,
                "allow_loopback_dev": bool(getattr(policy, "allow_loopback_dev", True)),
                "protect_dotenv_files": bool(getattr(policy, "protect_dotenv_files", False)),
                "protect_host_credentials": bool(getattr(policy, "protect_host_credentials", True)),
                "block_destructive_commands": bool(getattr(policy, "block_destructive_commands", True)),
                "enable_sandbox_hook": bool(getattr(policy, "enable_sandbox_hook", False)),
                "python_path": str(getattr(policy, "python_path", "") or ""),
                "annotation_mode": str(
                    getattr(policy, "annotation_mode", "") or ("honest" if policy.approval_popups else "compat")
                ),
                "active_tool_count": len(active_specs),
                "exposed_tools": [sp.base_name for sp in active_specs],
                "version": PRODUCT_VERSION,
                **dispatcher.runtime_truth_fields(),
            }

        core_specs, core_hooks = ct_mod.build_core_tools(
            guard=guard,
            proc_mgr=proc_mgr,
            policy_getter=_policy_snapshot,
        )
        dispatcher.register_tools(core_specs)
        for hk in core_hooks:
            dispatcher.add_execution_hook(hk)

        if mount_device_packs:
            def _is_remote_mcp_session() -> bool:
                with contextlib.suppress(Exception):
                    from cosmos_mcp.protocol import transport as _tr_mod

                    ctx_var = getattr(_tr_mod, "_REQUEST_TRANSPORT_CTX", None)
                    if ctx_var is not None and ctx_var in contextvars.copy_context():
                        return bool(getattr(ctx_var.get(), "is_remote", False))
                return False

            packs_raw = dp_mod.build_default_device_packs(
                guard=guard,
                proc_manager=proc_mgr,
                policy=policy,
                state_root=policy.state_root,
                prefix=policy.eff_prefix,
                mcp_port=port,
                mcp_public_url=_resolve_live_public_url,
            )
            pack_plugins = list(packs_raw.values()) if isinstance(packs_raw, dict) else list(packs_raw)
            seen_pack_ids: set[str] = set()
            for pk in pack_plugins:
                pid_key = str(getattr(pk, "pack_id", id(pk)))
                if sys.platform != "win32" and (
                    pid_key.lower() in ("cua", "desktop") or pk.__class__.__name__ == "CuaWindowPackPlugin"
                ):
                    continue
                if getattr(pk, "pack_id", "") == "browser" or pk.__class__.__name__ == "BrowserPackPlugin":
                    pk.is_remote_session_fn = _is_remote_mcp_session  # type: ignore[attr-defined]
                if pid_key not in seen_pack_ids:
                    seen_pack_ids.add(pid_key)
                    dispatcher.register_pack(pk)

        oauth_db = f"oauth_{slot_prefix}.sqlite3" if slot_prefix != "pc" else "oauth.sqlite3"
        oauth_store = OAuthSQLiteStore(st_root / "state" / oauth_db)
        allowed_res = {
            eff_pub_init,
            f"{eff_pub_init}/mcp",
            f"{eff_pub_init}/mcp/readonly",
            f"http://127.0.0.1:{port}",
            f"http://127.0.0.1:{port}/mcp",
            f"http://127.0.0.1:{port}/mcp/readonly",
        }
        for ep_item in init_endpoints:
            allowed_res.update({ep_item.base_url, ep_item.resource.rstrip("/"), ep_item.readonly_resource.rstrip("/")})

        provider_cls = StandaloneOAuthProvider if mount_studio else OAuthProvider
        provider_sig = inspect.signature(provider_cls.__init__).parameters
        provider_kw: Dict[str, Any] = {
            "store": oauth_store,
            "base_url": eff_pub_init,
            "password_hash": str(creds["password_hash"]),
            "salt": str(creds["salt"]),
            "redirect_hosts": pre_cfg.get("redirect_hosts") or DEFAULT_REDIRECT_HOSTS,
            "allowed_resources": allowed_res,
            "tier_label": policy.dynamic_tier_label(),
            "issuer": str(AnyHttpUrl(eff_pub_init)).rstrip("/"),
            "tier_key": policy.tier_key,
            "toolset_profile": policy.toolset_profile,
            "exposed_tools": [dispatcher.prefixed_name(sp.base_name) for sp in dispatcher.active_tool_specs()],
            "tool_prefix": getattr(policy, "tool_prefix", slot_prefix),
            "tunnel_mode": eff_tunnel_mode,
            "local_port": port,
        }
        if "state_root" in provider_sig:
            provider_kw["state_root"] = st_root
        oauth_provider: OAuthProvider = provider_cls(**provider_kw)
        if init_endpoints:
            oauth_provider.sync_trusted_gateways(
                init_endpoints,
                primary_base=eff_pub_init,
                primary_tunnel_mode=eff_tunnel_mode,
            )

        asgi_app = create_protocol_app(
            dispatcher,
            policy=policy,
            store=oauth_store,
            provider=oauth_provider,
            proc_mgr=proc_mgr,
            public_url=eff_pub_init,
            port=port,
            local_api_token=str(creds["local_api_token"]),
            tunnel_mode=eff_tunnel_mode,
        )
        asgi_app.state.dispatcher = dispatcher
        asgi_app.state.policy = policy
        asgi_app.state.sleep_inhibitor = sleep_inhibitor

        if mount_studio:
            _, origin_guards, issuer_middlewares = mount_standalone_status_ui(
                asgi_app,
                policy=policy,
                dispatcher=dispatcher,
                store=oauth_store,
                provider=oauth_provider,
                port=port,
                get_public_url=_resolve_live_public_url,
                set_public_url=lambda u: live_url_box.__setitem__(0, u),
                local_api_token=str(creds["local_api_token"]),
            )
            asgi_app.state.origin_guards = origin_guards

            def _sync_studio_origins_and_gateways(_pol: Optional[LiveRuntimePolicy] = None) -> None:
                cur_tp = getattr(policy, "tool_prefix", policy.eff_prefix)
                if hasattr(oauth_provider, "tool_prefix") and oauth_provider.tool_prefix != cur_tp:
                    oauth_provider.tool_prefix = cur_tp
                doc_now: Dict[str, Any] = {}
                if cfg_path.is_file():
                    with contextlib.suppress(Exception):
                        raw_doc = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
                        if isinstance(raw_doc, dict):
                            doc_now = raw_doc
                eps_now, pub_now, tm_now = _discover_configured_endpoints(
                    doc_now,
                    explicit_public_url=live_url_box[0],
                    tunnel_mode=eff_tunnel_mode,
                    port=port,
                )
                live_url_box[0] = pub_now
                oauth_provider.sync_trusted_gateways(
                    eps_now,
                    primary_base=pub_now,
                    primary_tunnel_mode=tm_now or "local",
                    replace_allowed_resources=True,
                )
                bb = getattr(asgi_app.state, "bearer_backend", None)
                if bb is not None and hasattr(bb, "allowed_resources"):
                    bb.allowed_resources.clear()
                    bb.allowed_resources.update(oauth_provider.allowed_resources)
                for imw in issuer_middlewares:
                    if hasattr(imw, "issuer"):
                        imw.issuer = oauth_provider.issuer
                active_urls = [pub_now, *[ep.base_url for ep in eps_now]]
                clean_actives = [u for u in active_urls if u] or [f"http://127.0.0.1:{port}"]
                all_guards = _collect_origin_guards(asgi_app, origin_guards)
                raw_origins = build_allowed_origins(port, *clean_actives)
                norm_origins: List[str] = []
                for item in (*raw_origins, *clean_actives):
                    cand = item.lower() if str(item).endswith(":*") else (_extract_origin_only(str(item)) or str(item).lower())
                    if cand and cand not in norm_origins:
                        norm_origins.append(cand)
                for og in all_guards:
                    og.allowed_origins = norm_origins
                bundle = getattr(asgi_app.state, "transport_bundle", None)
                if bundle is not None:
                    for mgr in (bundle.main_session_manager, bundle.readonly_session_manager):
                        sec = getattr(mgr, "security_settings", None) or getattr(mgr, "_security_settings", None)
                        if sec is not None:
                            sec.allowed_hosts[:] = build_allowed_hosts(port, *clean_actives)
                            sec.allowed_origins[:] = norm_origins

            _sync_studio_origins_and_gateways(policy)
            policy.add_policy_listener(_sync_studio_origins_and_gateways)

        stack = cls(
            creds=creds,
            guard=guard,
            proc_mgr=proc_mgr,
            policy=policy,
            dispatcher=dispatcher,
            oauth_store=oauth_store,
            oauth_provider=oauth_provider,
            asgi_app=asgi_app,
        )
        asgi_app.state.runtime_stack = stack
        return stack


__all__ = ["RuntimeStack"]
