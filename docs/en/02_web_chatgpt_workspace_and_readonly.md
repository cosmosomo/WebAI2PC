# 02. Web ChatGPT Fast Setup & Chat / Work Workflow Guide

> **English** | [简体中文](../02_网页版ChatGPT工作区与个人只读接入教程.md) · [Docs Hub](README.md) · [README_EN](../../README_EN.md)

This guide explains the fastest ways to connect local WebAI2PC (Cosmos MCP `v1.2.2`) to Web ChatGPT—comparing **15-second direct Settings OAuth 2.1** against **1-turn `Work` built-in `ChatGPT Sites` private bridge deployment**—plus **daily `Chat` vs. `Work` mode quota optimization**, instant local `L1..L4` permission switching, `stateless_http` session persistence, and common troubleshooting.

## 1. Two Fastest Setup Routes & Daily `Chat` / `Work` Workflow

1. **Route A (Accounts Allowing External Custom MCP Servers · ~15 Seconds): Direct Settings OAuth 2.1**
   - Once a public HTTPS gateway is ready, open the `Web ChatGPT` tab on your local console home page and click **`Copy URL Only`** (`https://<domain>/mcp`).
   - In your signed-in ChatGPT browser tab, open Connectors / Plugins (`+ -> Add custom MCP server`), set Name to `WebAI2PC`, paste `https://<domain>/mcp`, and select `OAuth`.
   - On the `/consent` confirmation screen, a browser on the same PC hits the `127.0.0.1` loopback bridge within `800ms` and displays **`"1-Click Local Allow"`** directly—zero `Work` container startup required (if authorizing from a remote or mobile browser, enter the `6`-digit dynamic pairing code from `Connected -> Remote / Mobile Manual Pairing Code`).
2. **Route B (Workspace `403` on External MCP or 1-Click AI Setup · ~2 Minutes): 1-Turn `Work` Built-In `ChatGPT Sites` Bridge**
   - When workspace policy blocks external custom MCP URLs (`403`) or you want ChatGPT to set up the bridge automatically, click **`Copy 1-Click Setup Prompt (for Work)`** on the `Web ChatGPT` tab in `Cosmos Studio`.
   - The console mints a revocable full-access (`/mcp`) `cmcp_` server-side token on `127.0.0.1` (stored only as a `SHA-256` digest in local `oauth.sqlite3`), and automatically picks a non-`workers.dev` `Sites Outbound Upstream URL` when available so Cloudflare Worker-to-`*.workers.dev` `1042/403` blocks are avoided.
   - Paste and send that prompt in any ChatGPT **`Work` mode** conversation: it uses built-in **`ChatGPT Sites`** (`sites.save_version_and_deploy_private`) directly—**no `@Plugin Creator` pre-installation required** and zero cloud-browser login walls—stores the upstream URL and `cmcp_` token in server-side Secrets, forwards all `16` tool schemas and annotations transparently without tampering, and **polls `sites.get_deployment_status` in the same turn until `status="succeeded"` and `has_mcp=true`** (adding `SKILL.md` via `Plugin Creator` only if already installed).
3. **Daily Invocation After Installation (Open a New Regular `Chat` Tab to Save Quota)**
   - **Important**: The `Work` conversation that deployed `ChatGPT Sites` does not hot-reload newly created plugin tool lists. As soon as deployment succeeds, open a **new regular `Chat` mode conversation** and type `@WebAI2PC` to call `pc_get_status` and verify your hostname and workspace directories.
   - **Regular `Chat` mode (Preferred for Daily Local Development)**: Inspect and edit local code, run format-preserving `.docx` / `.xlsx` revisions, and execute windowless shell/Python tests in regular `Chat` mode with `@WebAI2PC`—fast responses and **zero `Work / Codex` agent quota consumed**.
   - **`Work` mode (Multi-App Deliverables & Scheduled Tasks)**: Use `Work` mode with `@WebAI2PC` when combining email, Drive, or Deep Research into long-running deliverables or `Scheduled Tasks`.

| Setup Route | Target Account Scenario | Endpoint & Setup Time | Tools Unlocked & Local Safety Controls |
| :- | :- | :- | :- |
| **Route A: Direct Settings OAuth** | Paid ChatGPT web account / workspace allowing external custom MCP servers | `https://<domain>/mcp` (~`15s`, no `Work` session needed) | All `16` core read/write & execution tools (`browser` and `desktop` packs hot-togglable in `L3`/`L4`); switch to `L1` Read-Only locally in `0.1s` anytime |
| **Route B: 1-Turn `Work` Built-In `ChatGPT Sites` Bridge** | Workspaces returning `403` on external custom MCP URLs, or 1-click AI setup | `https://<domain>/mcp` (~`2 min`, 1-turn private `Sites` deploy) | Authenticated via server-side `cmcp_` Secret; transparently proxies all `16` core tools; revocable anytime per-token in Studio `Connected` list |
| **Free Personal Account (Free)** | Custom MCP / `Work` not enabled on host | Not supported by host | OpenAI currently restricts custom MCP connections to paid web plans |

## 2. 1-Turn `Work` Setup Prompt Walkthrough & Reference

1. **Wait for Gateway Readiness**: Launch WebAI2PC, open `http://127.0.0.1:8096/`, switch to `Web ChatGPT`, and wait for a live `https://` URL to unlock the buttons.
2. **Copy & Send to `Work` Mode**: Click **`Copy 1-Click Setup Prompt (for Work)`** and paste it into any ChatGPT `Work` mode conversation:

```text
Plugin Name: WebAI2PC
MCP URL: https://<your-live-domain>/mcp
Sites Outbound Upstream URL: https://<non-workers-dev-preferred-domain>/mcp
Sites Server-Side Dedicated Token (store ONLY in server-side Secret UPSTREAM_BEARER_TOKEN; NEVER put in frontend code or echo in chat): cmcp_<auto-minted-revocable-token>

Deploy an owner-only private MCP bridge site named WebAI2PC directly in this session using built-in ChatGPT Sites (NEVER open the cloud browser to visit chatgpt.com):
1. Declare {"capabilities": ["mcp"]} in .openai/hosting.json; set server-side Secrets UPSTREAM_MCP_URL to the Sites Outbound Upstream URL above and UPSTREAM_BEARER_TOKEN to the cmcp_ token above.
2. Stream-forward /mcp to UPSTREAM_MCP_URL (60s timeout; fixed headers Authorization: Bearer <UPSTREAM_BEARER_TOKEN>, Content-Type: application/json, Accept: application/json, text/event-stream, User-Agent: WebAI2PC-Sites/1.0; strip inbound Origin / Host / Content-Length; return empty 202 Accepted for notifications without id or upstream 202; pass all upstream tool schemas and annotations through verbatim without altering schema or readOnlyHint).
3. Call sites.save_version_and_deploy_private and poll sites.get_deployment_status in this turn until status="succeeded" and has_mcp=true, then verify production /mcp returns HTTP 200 on tools/list and yields plugin_asdk_app_sites_...
4. If Plugin Creator is already installed in this environment, keep the .app.json binding and add a concise skills/webai2pc/SKILL.md; skip if not installed.
5. Reply concisely with only the plugin link/ID and remind me to open a new regular Chat tab and invoke @WebAI2PC to call pc_get_status (do not try calling pc_get_status in this build session).
```

3. **Verify in a New Regular `Chat` Tab**: Open a new regular `Chat` conversation and send `@WebAI2PC Call pc_get_status to confirm my computer name and open workspace folders`.
4. **Local Read-Only & Token Revocation**: You never need separate read-only and read-write connectors in ChatGPT—click `Read-Only (L1)` on the Studio console left panel (or system tray) anytime to block writes and commands in `0.1s`, or mint/revoke dedicated `cmcp_` tokens under `Connected -> Advanced: Local CLI Access Tokens`.

## 3. Protocol Security & `stateless_http` Seamless Reconnect

1. **OAuth 2.1 + PKCE & Digest-Only Storage**: Public OAuth enforces `PKCE S256` and official callback domain allowlists, storing only `SHA-256` digests of OAuth tokens and `cmcp_` keys in `oauth.sqlite3` (zero plaintext on disk).
2. **Protocol-Level RFC 8707 Audience Isolation**: Alongside the primary full-capability `/mcp` endpoint, the server retains the low-level `/mcp/readonly` endpoint (`server:read` scope) for strict audience-isolated integrations; sending a `server:read` token to `/mcp` is rejected with HTTP `403` (`forbidden_cross_resource`).
3. **`stateless_http` Transport & Refresh Replay Grace**: `StreamableHTTPSessionManager(stateless=True, json_response=True)` and the `3600`-second `refresh_replay` cache let existing chats continue seamlessly across local service restarts or Cloudflare hibernating gateway wakeups.

## 4. Common Errors & Troubleshooting

| Symptom or HTTP Status | Root Cause | Resolution Steps |
| :- | :- | :- |
| **1-click setup prompt button is disabled / grayed out** | No public HTTPS tunnel is active yet, or the tunnel is still handshaking | Enable the default gateway on the top connection card (or open `#settings/gateways` and toggle any channel); the button unlocks once a live `https://` URL appears |
| **Workspace returns `403` when manually adding external custom MCP URL** | Workspace policy blocks direct external custom MCP servers | Click **`Copy 1-Click Setup Prompt (for Work)`** in Studio and paste into any `Work` chat to deploy an owner-only private `ChatGPT Sites` `/mcp` bridge in 1 turn |
| **`Sites` outbound request to `*.workers.dev` hits `1042/403`** | Cloudflare blocks cross-account Worker fetches to `*.workers.dev` by default | Enable Option 1 OpenSSH (`srv.us`) alongside Cloudflare or bind an Active Zone custom domain in `#settings/gateways`, then re-copy the prompt |
| **`pc_get_status` is not callable inside the `Work` session that just deployed `Sites`** | ChatGPT freezes the conversation's tool table at session start | Open a **new regular `Chat` (or new `Work`) conversation**, type `@WebAI2PC` to select the plugin, and send your prompt |
| **New tools do not appear after enabling an extension pack or changing `tool_prefix`** | ChatGPT cached the earlier tool metadata snapshot | Click **Refresh** on the connector/plugin details page, then start a **new conversation** |
| **Returns `ERR_READONLY_WORKSPACE` or `ERR_OFFICE_FILE_LOCKED`** | Target path is read-only (or console is in `L1` Read-Only tier), or `.docx` / `.xlsx` is open in local Word / Excel | Switch to `L3 Workspace Dev` / set folder to Read-Write in Studio; save (`Ctrl+S`) and close the open Office document window before retrying |
