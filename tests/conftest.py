"""Synchronization, deterministic resource teardown, and lightweight protocol/Studio fixtures."""
from __future__ import annotations

import contextlib
from pathlib import Path
import sys
import threading
from typing import Any, Callable, Iterator, List, Optional, Sequence, Union

import pytest

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from cosmos_mcp.core.config import KillSignalWatchdog, _POLICY_SLEEP_INHIBITOR
from cosmos_mcp.core.guard import DEFAULT_GUARD
from cosmos_mcp.core.net_power import SleepInhibitor
from cosmos_mcp.launcher.stack import RuntimeStack
from _harnesses import OAuthMintResult, StudioCsrfTestClient, oauth_token_mint_flow
from _studio_driver import SharedBrowserEngine

_INITIAL_CONFTEST_GUARD_STATE = dict(DEFAULT_GUARD.__dict__)


def pytest_configure(config: pytest.Config) -> None:
    """Ensure `browser` and `subproc` markers are registered even before `pyproject.toml` merges."""
    config.addinivalue_line(
        "markers",
        "browser: tests requiring a real headless Chromium/Edge instance and ephemeral HTTP server",
    )
    config.addinivalue_line(
        "markers",
        "subproc: tests spawning external OS subprocesses",
    )


@pytest.fixture(autouse=True)
def _cleanup_background_daemons_and_inhibitors(monkeypatch):
    """Ensure per-test `DEFAULT_GUARD`, `SleepInhibitor`, and `KillSignalWatchdog` never leak across tests."""
    saved_guard = dict(_INITIAL_CONFTEST_GUARD_STATE)
    DEFAULT_GUARD.__dict__.clear()
    DEFAULT_GUARD.__dict__.update(dict(saved_guard))
    active_inhibitors = []
    active_watchdogs = []
    orig_enable = SleepInhibitor.enable
    orig_start = KillSignalWatchdog.start

    def _tracked_enable(self, *args, **kwargs):
        active_inhibitors.append(self)
        return orig_enable(self, *args, **kwargs)

    def _tracked_start(self, *args, **kwargs):
        active_watchdogs.append(self)
        return orig_start(self, *args, **kwargs)

    monkeypatch.setattr(SleepInhibitor, "enable", _tracked_enable)
    monkeypatch.setattr(KillSignalWatchdog, "start", _tracked_start)
    try:
        yield
    finally:
        for wd in active_watchdogs:
            with contextlib.suppress(Exception):
                wd.stop()
        for inh in active_inhibitors:
            with contextlib.suppress(Exception):
                inh.disable()
        with contextlib.suppress(Exception):
            _POLICY_SLEEP_INHIBITOR.disable()
        DEFAULT_GUARD.__dict__.clear()
        DEFAULT_GUARD.__dict__.update(dict(saved_guard))


@pytest.fixture
def wait_tunnel_probes(monkeypatch):
    """Join real probe workers before reading their atomically replaced files."""
    original_thread = threading.Thread
    workers = []

    class TrackedThread(original_thread):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            if self.name.startswith("cosmos-tunnel-probe-"):
                workers.append(self)

    def wait():
        for worker in workers:
            worker.join(timeout=5.0)
            assert not worker.is_alive(), f"Tunnel probe did not finish: {worker.name}"

    monkeypatch.setattr(threading, "Thread", TrackedThread)
    yield wait
    wait()


@pytest.fixture
def runtime_stack_factory(tmp_path: Path) -> Iterator[Callable[..., RuntimeStack]]:
    """Build isolated `RuntimeStack` instances under `tmp_path` with deterministic teardown."""
    created_stacks: List[RuntimeStack] = []
    seq = 0

    def _make_stack(
        *,
        state_root: Optional[Union[str, Path]] = None,
        workspace_roots: Optional[Union[str, Path, Sequence[Union[str, Path]]]] = None,
        public_url: str = "",
        port: int = 18396,
        tunnel_mode: str = "",
        tool_prefix: str = "pc",
        mount_studio: bool = False,
        **kwargs: Any,
    ) -> RuntimeStack:
        nonlocal seq
        seq += 1
        eff_state = Path(state_root) if state_root is not None else (tmp_path / f"stack_state_{seq}")
        eff_ws = workspace_roots if workspace_roots is not None else [tmp_path / f"stack_ws_{seq}"]
        stack = RuntimeStack.build(
            eff_state,
            eff_ws,
            public_url=public_url,
            port=port,
            tunnel_mode=tunnel_mode,
            tool_prefix=tool_prefix,
            mount_studio=mount_studio,
            **kwargs,
        )
        created_stacks.append(stack)
        return stack

    try:
        yield _make_stack
    finally:
        for st in reversed(created_stacks):
            with contextlib.suppress(Exception):
                st.close()


@pytest.fixture
def inproc_studio_client(runtime_stack_factory: Callable[..., RuntimeStack]) -> Iterator[StudioCsrfTestClient]:
    """Zero-port in-process Studio `TestClient` with automatic `X-Studio-Csrf` acquisition & injection."""
    stack = runtime_stack_factory(mount_studio=True, port=18496)
    with StudioCsrfTestClient(stack) as client:
        yield client


@pytest.fixture
def oauth_token_mint() -> Callable[..., OAuthMintResult]:
    """Full DCR `/register` + `/authorize` + `/consent` + `/token` PKCE S256 & RFC 8707 token minter."""
    return oauth_token_mint_flow


@pytest.fixture(scope="module")
def shared_browser_engine(tmp_path_factory: pytest.TempPathFactory) -> Iterator[SharedBrowserEngine]:
    """Module-scoped shared headless Chromium engine isolating per-test `BrowserContext` pages."""
    prof_dir = tmp_path_factory.mktemp("shared_chromium_engine")
    engine = SharedBrowserEngine(profile_dir=prof_dir)
    try:
        yield engine
    finally:
        engine.close()
