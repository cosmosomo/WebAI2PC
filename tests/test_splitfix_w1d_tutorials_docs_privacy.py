"""Wave 1 Track D Regression Suite: `open_page="auth"`, Secrecy UI Wiring, Docs & Screenshot Redaction."""
from __future__ import annotations

from pathlib import Path
import re
import struct
import sys
from typing import Dict, List

import httpx
import pytest
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
TESTS_ROOT = Path(__file__).resolve().parent
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))
if str(TESTS_ROOT) not in sys.path:
    sys.path.insert(0, str(TESTS_ROOT))

from cosmos_mcp.core import tutorials_catalog  # noqa: E402
from cosmos_mcp.core.fs_tx import atomic_write_json  # noqa: E402
from _harnesses import StudioCsrfTestClient  # noqa: E402
from _studio_driver import LiveStudioServer, SharedBrowserEngine, StudioPageDriver  # noqa: E402


def test_open_page_auth_and_appearance_catalog_and_guides_aligned() -> None:
    """Verify 6th settings category `auth` (`#settings/auth`) and `appearance` across catalog, skills, and guides."""
    assert "auth" in tutorials_catalog.ALLOWED_STUDIO_PAGE_KEYS
    assert "appearance" in tutorials_catalog.ALLOWED_STUDIO_PAGE_KEYS
    assert set(tutorials_catalog._STUDIO_PAGE_MAP.keys()) == set(tutorials_catalog.ALLOWED_STUDIO_PAGE_KEYS)

    for raw_key in ("auth", "#settings/auth", "/#settings/auth", "settings/auth"):
        resolved = tutorials_catalog.resolve_local_studio_page(raw_key, port=18961)
        assert resolved["canonical_page"] == "auth"
        assert resolved["url"] == "http://127.0.0.1:18961/#settings/auth"
        assert resolved["guide_topic"] in tutorials_catalog.CANONICAL_GUIDE_TOPICS

    deep_links = tutorials_catalog.build_studio_deep_links(18961)
    assert deep_links["auth"] == "http://127.0.0.1:18961/#settings/auth"
    assert deep_links["appearance"] == "http://127.0.0.1:18961/#settings/appearance"

    opened: List[str] = []
    res_open = tutorials_catalog.open_local_studio_page_safely(
        "auth",
        port=18961,
        opener=lambda u: (opened.append(u) or True),
    )
    assert res_open["ok"] is True
    assert res_open["page"] == "auth"
    if res_open["opened"]:
        assert opened == ["http://127.0.0.1:18961/#settings/auth"]

    overview_md = tutorials_catalog.get_tutorial_guide("overview", port=18961)["markdown"]
    assert "左侧含 6 个分类页签" in overview_md
    assert "左侧含 5 个分类页签" not in overview_md
    assert "`鉴权与凭据`（`#settings/auth`）" in overview_md

    pub_md = tutorials_catalog.render_public_tutorials_markdown()
    assert "左侧含 6 个分类页签" in pub_md
    assert "#settings/auth" in pub_md

    for rel_path in (
        "host_skills/SKILL.md",
        "host_skills/webai2pc-setup-tutorial/SKILL.md",
        "docs/AI_SETUP_GUIDE.md",
        "docs/en/AI_SETUP_GUIDE.md",
    ):
        text = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
        assert '"auth"' in text, f"Missing 'auth' in {rel_path}"
        assert '"appearance"' in text, f"Missing 'appearance' in {rel_path}"

    tut_skill = (REPO_ROOT / "host_skills/webai2pc-setup-tutorial/SKILL.md").read_text(encoding="utf-8")
    assert "#settings/auth" in tut_skill
    assert "#settings/appearance" in tut_skill
    assert "左侧六分类设置中心" in tut_skill
    assert "左侧五分类设置中心" not in tut_skill


def test_tutorials_html_anti_share_visible_and_studio_v2_labels() -> None:
    """Verify `#tut-anti-share-strip` is not CSS-hidden and legacy Studio 1.0 / `.undo_history` strings are gone."""
    tut_html = (REPO_ROOT / "src/cosmos_mcp/studio/static/tutorials.html").read_text(encoding="utf-8")
    assert not re.search(r"#tut-anti-share-strip\s*\{[^}]*display\s*:\s*none", tut_html)
    assert ".undo_history" not in tut_html
    assert "&lt;state_root&gt;/history" in tut_html
    assert "&lt;state_root&gt;/trash" in tut_html

    for legacy_tab in (
        "总览与网页连接",
        "工作区与 Python 环境",
        "工具中心与安全开关",
        "技能中心",
        "实时任务与修改恢复",
        "首屏右上角",
    ):
        assert legacy_tab not in tut_html, f"Found stale Studio 1.0 label {legacy_tab!r} in tutorials.html"


def test_studio_endpoint_secret_api_and_static_bundle_path_hygiene(
    inproc_studio_client: StudioCsrfTestClient,
) -> None:
    """Verify Studio HTML/API endpoint-secret controls & static bundle path hygiene without file-level JS coupling."""
    static_dir = REPO_ROOT / "src" / "cosmos_mcp" / "studio" / "static"
    js_files = sorted(static_dir.glob("*.js"))
    assert js_files, "Expected Studio static JS assets under studio/static/"
    combined_js = "\n".join(p.read_text(encoding="utf-8") for p in js_files)

    assert ".undo_history" not in combined_js
    assert "更换私密地址" not in combined_js
    assert "<state_root>/history" in combined_js
    assert "<state_root>/trash" in combined_js
    assert "开启 / 更换路径" in combined_js
    assert "cmcp_*" in combined_js

    r_root = inproc_studio_client.get("/")
    assert r_root.status_code == 200
    root_html = r_root.text
    for control_id in (
        "gw-endpoint-secret-status-pill",
        "auth-endpoint-secret-pill",
        "gw-rotate-endpoint-secret-btn",
        "auth-rotate-endpoint-secret-btn",
        "gw-disable-endpoint-secret-btn",
        "auth-disable-endpoint-secret-btn",
    ):
        assert control_id in root_html, f"Missing Studio endpoint-secret DOM hook {control_id!r} in rendered `/`"

    r_rot = inproc_studio_client.post(
        "/api/studio/connection",
        json={"action": "rotate_endpoint_secret", "revoke_sessions": False},
    )
    assert r_rot.status_code == 200, r_rot.text
    rot_conn = r_rot.json()["connection"]
    assert rot_conn["endpoint_secret_enabled"] is True
    assert "••••" in str(rot_conn["endpoint_secret_masked"])

    r_dis = inproc_studio_client.post(
        "/api/studio/connection",
        json={"action": "disable_endpoint_secret"},
    )
    assert r_dis.status_code == 200, r_dis.text
    assert r_dis.json()["connection"]["endpoint_secret_enabled"] is False


@pytest.mark.browser
def test_studio_and_tutorials_anti_share_copy_guard_and_secrecy_pills_browser(
    tmp_path: Path,
    shared_browser_engine: SharedBrowserEngine,
) -> None:
    """Verify real `/` and `/tutorials` copy flows append ZH/EN anti-share warnings idempotently via `StudioPageDriver`."""
    state_dir = tmp_path / "state_w1d_browser"
    ws_dir = tmp_path / "ws_w1d_browser"
    ws_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "state").mkdir(parents=True, exist_ok=True)
    atomic_write_json(
        state_dir / "state" / "daemon_status.json",
        {
            "status": "running",
            "supervisor_pid": 43210,
            "gateways": {
                "instant": {
                    "enabled": True,
                    "submode": "public_gateway",
                    "effective_mode": "srv_us",
                    "phase": "ready",
                    "tunnel_ready": True,
                    "public_url": "https://w1d-copy-guard.srv.us",
                    "last_error": "",
                }
            },
        },
    )

    shared_pid = shared_browser_engine.pid
    with LiveStudioServer(state_dir, ws_dir, tunnel_mode="public_gateway", thread_prefix="w1d-sec-ui") as srv:
        # 1) Studio `/` console: ZH/EN 1-click prompt anti-share warning, idempotent 2nd copy, and live `/u/<secret>` pill sync
        with StudioPageDriver(srv.base_url, shared_engine=shared_browser_engine) as driver:
            assert shared_browser_engine.pid == shared_pid
            driver.trigger_poll()
            driver.select_host_scene("chatgpt")
            driver.wait_until(
                "() => { const b = document.getElementById('copy-chatgpt-assist-full-btn'); return Boolean(b && !b.disabled); }",
                description="ChatGPT 1-click button enabled on `/`",
            )

            # ZH copy + idempotency check
            driver.evaluate(
                """() => {
                    window.__copiedHistory = [];
                    document.getElementById('copy-chatgpt-assist-full-btn').click();
                }"""
            )
            driver.wait_until(
                "() => (window.__copiedHistory || []).length >= 1",
                description="ZH prompt copied on `/`",
            )
            copied_zh = str(driver.get_runtime_diagnostics()["copiedHistory"][-1])
            assert "插件名称：WebAI2PC" in copied_zh
            assert "MCP 地址：https://w1d-copy-guard.srv.us/mcp" in copied_zh
            assert "安全提醒：" in copied_zh
            assert "开启 / 更换路径" in copied_zh
            assert "鉴权与凭据" in copied_zh
            assert "cmcp_*" in copied_zh

            driver.evaluate(
                "(alreadyDecorated) => navigator.clipboard.writeText(alreadyDecorated)",
                copied_zh,
            )
            copied_zh_twice = str(driver.get_runtime_diagnostics()["copiedHistory"][-1])
            assert copied_zh_twice == copied_zh
            assert copied_zh_twice.count("安全提醒：") == 1

            # EN copy + idempotency check
            driver.evaluate(
                """() => {
                    window.__copiedHistory = [];
                    if (window.WebAI2PCI18n && typeof window.WebAI2PCI18n.setLang === 'function') {
                        window.WebAI2PCI18n.setLang('en');
                    }
                    document.getElementById('copy-chatgpt-assist-full-btn').click();
                }"""
            )
            driver.wait_until(
                "() => (window.__copiedHistory || []).length >= 1",
                description="EN prompt copied on `/`",
            )
            copied_en = str(driver.get_runtime_diagnostics()["copiedHistory"][-1])
            assert "Plugin Name: WebAI2PC" in copied_en
            assert "MCP URL: https://w1d-copy-guard.srv.us/mcp" in copied_en
            assert "Security Reminder:" in copied_en
            assert "Enable / Rotate Path" in copied_en
            assert "Auth & Credentials" in copied_en
            assert "cmcp_*" in copied_en

            driver.evaluate(
                "(alreadyDecorated) => navigator.clipboard.writeText(alreadyDecorated)",
                copied_en,
            )
            copied_en_twice = str(driver.get_runtime_diagnostics()["copiedHistory"][-1])
            assert copied_en_twice == copied_en
            assert copied_en_twice.count("Security Reminder:") == 1

            # Switch back to ZH, rotate endpoint secret, and verify live pill + button states on `/`
            driver.evaluate(
                """() => {
                    if (window.WebAI2PCI18n && typeof window.WebAI2PCI18n.setLang === 'function') {
                        window.WebAI2PCI18n.setLang('zh');
                    }
                }"""
            )
            with httpx.Client(base_url=srv.base_url, trust_env=False, timeout=5.0) as api_client:
                csrf_tok = api_client.get("/api/studio/state").json()["csrf_token"]
                r_rot = api_client.post(
                    "/api/studio/connection",
                    headers={"X-Studio-Csrf": csrf_tok},
                    json={"action": "rotate_endpoint_secret", "revoke_sessions": False},
                )
                assert r_rot.status_code == 200
                masked_tok = str(r_rot.json()["connection"]["endpoint_secret_masked"])

            driver.trigger_poll()
            pill_state = driver.wait_until(
                """(expectedSubstr) => {
                    const gwPill = document.getElementById('gw-endpoint-secret-status-pill');
                    const authPill = document.getElementById('auth-endpoint-secret-pill');
                    const gwRot = document.getElementById('gw-rotate-endpoint-secret-btn');
                    const authRot = document.getElementById('auth-rotate-endpoint-secret-btn');
                    const gwDis = document.getElementById('gw-disable-endpoint-secret-btn');
                    const authDis = document.getElementById('auth-disable-endpoint-secret-btn');
                    if (!gwPill || !authPill || !gwRot || !authRot || !gwDis || !authDis) return false;
                    if (!(gwPill.textContent || '').includes(expectedSubstr)) return false;
                    if (!(authPill.textContent || '').includes(expectedSubstr)) return false;
                    return {
                        gwPillText: gwPill.textContent.trim(),
                        authPillText: authPill.textContent.trim(),
                        gwPillOk: gwPill.classList.contains('tag-ok'),
                        gwRotText: gwRot.textContent.trim(),
                        authRotText: authRot.textContent.trim(),
                        gwDisVisible: getComputedStyle(gwDis).display !== 'none',
                        authDisVisible: getComputedStyle(authDis).display !== 'none',
                    };
                }""",
                arg=f"/u/{masked_tok}/mcp",
                description="endpoint secret pills updated live on `/`",
            )
            assert pill_state["gwPillOk"] is True
            assert pill_state["gwRotText"] == "开启 / 更换路径"
            assert pill_state["authRotText"] == "开启 / 更换路径"
            assert pill_state["gwDisVisible"] is True
            assert pill_state["authDisVisible"] is True
            assert driver.get_runtime_diagnostics()["jsErrors"] == []

        # 2) Interactive `/tutorials` page in a fresh isolated context sharing the same Chromium process
        with StudioPageDriver(f"{srv.base_url}/tutorials", shared_engine=shared_browser_engine) as tut_drv:
            assert shared_browser_engine.pid == shared_pid
            assert tut_drv.get_runtime_diagnostics()["copiedHistory"] == []

            strip_meta = tut_drv.wait_until(
                """() => {
                    const strip = document.getElementById('tut-anti-share-strip');
                    const copyBtn = document.querySelector('[data-copy-chatgpt-assist="mcp"]');
                    if (!strip || !copyBtn || copyBtn.disabled) return false;
                    const cs = getComputedStyle(strip);
                    if (cs.display === 'none' || cs.visibility === 'hidden') return false;
                    return { stripText: strip.textContent.trim() };
                }""",
                description="Tutorials anti-share strip visible and live 1-click button enabled",
            )
            assert "开启 / 更换路径" in strip_meta["stripText"]
            assert "cmcp_*" in strip_meta["stripText"]

            tut_drv.evaluate(
                """() => {
                    window.__copiedHistory = [];
                    document.querySelector('[data-copy-chatgpt-assist="mcp"]').click();
                }"""
            )
            tut_drv.wait_until(
                "() => (window.__copiedHistory || []).length >= 1",
                description="1-click prompt copied on `/tutorials`",
            )
            tut_copied = str(tut_drv.get_runtime_diagnostics()["copiedHistory"][-1])
            assert "插件名称：WebAI2PC" in tut_copied
            assert "/u/" in tut_copied and "/mcp" in tut_copied
            assert "安全提醒：" in tut_copied
            assert "开启 / 更换路径" in tut_copied
            assert "鉴权与凭据" in tut_copied
            assert "cmcp_*" in tut_copied

            tut_drv.evaluate(
                "(alreadyDecorated) => navigator.clipboard.writeText(alreadyDecorated)",
                tut_copied,
            )
            tut_copied_twice = str(tut_drv.get_runtime_diagnostics()["copiedHistory"][-1])
            assert tut_copied_twice == tut_copied
            assert tut_copied_twice.count("安全提醒：") == 1
            assert tut_drv.get_runtime_diagnostics()["jsErrors"] == []

        # 3) Backward-compatible `with StudioPageDriver(srv.base_url) as drv:` smoke check
        with StudioPageDriver(srv.base_url) as compat_drv:
            assert compat_drv.evaluate("() => Boolean(document.getElementById('service-status-badge'))") is True
            assert compat_drv.get_runtime_diagnostics()["jsErrors"] == []


def test_bilingual_docs_and_privacy_statements_aligned() -> None:
    """Verify docs 02..04, en/03..04, CONTRIBUTING, PRIVACY, and PRIVACY_EN match Studio 2.0 & disk boundaries."""
    doc02 = (REPO_ROOT / "docs/02_网页版ChatGPT工作区与个人只读接入教程.md").read_text(encoding="utf-8")
    assert "`browser` 与 `desktop` 扩展包" in doc02
    assert "`cua` 扩展包" not in doc02

    doc03_zh = (REPO_ROOT / "docs/03_Cosmos_Studio面板与扩展包指南.md").read_text(encoding="utf-8")
    doc04_zh = (REPO_ROOT / "docs/04_三大连接通道选型与网络排障手册.md").read_text(encoding="utf-8")
    doc03_en = (REPO_ROOT / "docs/en/03_studio_console_and_extensions.md").read_text(encoding="utf-8")
    doc04_en = (REPO_ROOT / "docs/en/04_gateways_and_troubleshooting.md").read_text(encoding="utf-8")

    for zh_doc in (doc03_zh, doc04_zh):
        for stale in ("总览与网页连接", "工作区与 Python 环境", "工具中心与安全开关", "实时任务与修改恢复", "技能中心", "12 小时"):
            assert stale not in zh_doc
        assert "HTTP 403" in zh_doc
        assert "环境与系统" in zh_doc
        assert "鉴权与凭据" in zh_doc

    for en_doc in (doc03_en, doc04_en):
        for stale_en in (
            "Overview & Web Connection",
            "Workspace & Python Environment",
            "Tool Center & Safety Switches",
            "Live Jobs & Change Recovery",
            "Skill Center",
            "Tools & Security",
            "12-hour",
        ):
            assert stale_en not in en_doc
        assert "HTTP 403" in en_doc
        assert "Environment & System" in en_doc
        assert "Auth & Credentials" in en_doc

    contrib = (REPO_ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    priv_zh = (REPO_ROOT / "PRIVACY.md").read_text(encoding="utf-8")
    priv_en = (REPO_ROOT / "PRIVACY_EN.md").read_text(encoding="utf-8")

    for p_txt in (contrib, priv_zh, priv_en):
        assert ".undo_history" not in p_txt
        assert "<state_root>/history" in p_txt
        assert "<state_root>/trash" in p_txt

    for priv_txt in (priv_zh, priv_en):
        assert "连接信息_CONNECTION_INFO.txt" in priv_txt
        assert "secrets/connection.txt" in priv_txt
    assert "设置 -> 鉴权与凭据" in priv_zh
    assert "Settings -> Auth & Credentials" in priv_en

    # Ensure no horizontal rule dividers (`---`) were introduced in non-frontmatter docs
    for md_rel in (
        "CONTRIBUTING.md",
        "PRIVACY.md",
        "PRIVACY_EN.md",
        "docs/AI_SETUP_GUIDE.md",
        "docs/en/AI_SETUP_GUIDE.md",
        "docs/02_网页版ChatGPT工作区与个人只读接入教程.md",
        "docs/03_Cosmos_Studio面板与扩展包指南.md",
        "docs/04_三大连接通道选型与网络排障手册.md",
        "docs/en/03_studio_console_and_extensions.md",
        "docs/en/04_gateways_and_troubleshooting.md",
    ):
        lines = (REPO_ROOT / md_rel).read_text(encoding="utf-8").splitlines()
        assert not any(line.strip() == "---" for line in lines), f"Horizontal rule found in {md_rel}"


def _list_png_chunk_types(png_bytes: bytes) -> List[str]:
    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    pos = 8
    chunks: List[str] = []
    while pos + 8 <= len(png_bytes):
        length = struct.unpack(">I", png_bytes[pos : pos + 4])[0]
        ctype = png_bytes[pos + 4 : pos + 8].decode("latin1")
        chunks.append(ctype)
        pos += 12 + length
    return chunks


def test_readme_console_screenshots_redacted_and_metadata_stripped() -> None:
    """Verify `studio-console.png` & `studio-console-en.png` strip EXIF/tEXt chunks and contain zero host path bytes."""
    import importlib.util

    br_spec = importlib.util.spec_from_file_location("br_img_gate", REPO_ROOT / "scripts" / "build_release.py")
    assert br_spec is not None and br_spec.loader is not None
    br_mod = importlib.util.module_from_spec(br_spec)
    br_spec.loader.exec_module(br_mod)

    priv_drive_bytes_re = re.compile(rb"[C-Z]:\\(?:" + b"Users|" + b"program)", re.IGNORECASE)
    for png_name in ("studio-console.png", "studio-console-en.png"):
        png_path = REPO_ROOT / "assets" / "readme" / png_name
        raw = png_path.read_bytes()
        chunks = _list_png_chunk_types(raw)
        for meta_chunk in ("tEXt", "zTXt", "iTXt", "eXIf", "tIME"):
            assert meta_chunk not in chunks, f"Unexpected metadata chunk {meta_chunk} in {png_name}"
        assert priv_drive_bytes_re.search(raw) is None
        assert br_mod.scan_image_bytes_integrity_and_metadata(raw, rel_path=f"assets/readme/{png_name}") == []

        with Image.open(png_path) as im:
            assert im.size == (1552, 1000)
            assert im.mode == "RGB"
            assert im.info == {}
