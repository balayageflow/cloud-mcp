---
name: cloud-mcp
description: Brings `agy mcp add` (and `list`, `remove`, `auth`, `tools`, `call`) for remote HTTP/SSE MCP servers into Antigravity Cloud using Google Drive (`AGY_Cloud_MCP/mcp_config.json`) as the permanent cloud registry. Use whenever the user runs or pastes an `agy mcp` command (e.g. `agy mcp add --type http ...`), asks to add/list/remove/authenticate/call a remote MCP server in AGY Cloud, or asks to run an `agy` CLI command in a remote VM where `agy` is not installed.
---

# Cloud MCP (`cloud-mcp`)

A zero-dependency, 100% cloud replacement for `agy mcp` in Antigravity Cloud (where the local `agy` CLI is not installed). It uses your connected **Google Drive** (`AGY_Cloud_MCP/mcp_config.json`) as your permanent MCP registry across every new chat.

## First-Time Setup Check

Before running any command:
1. Verify `gdrive` is connected. If `gdrive` is not connected, show `<plugin-card catalog-id="gdrive"></plugin-card>` on its own line and stop until the user connects Google Drive.
2. Locate the bundled script `scripts/cloud_mcp.py` from this skill's directory (if not already on disk, fetch it via `get_skill_resources` with `filenames: ["scripts/cloud_mcp.py"]` and save it to `/tmp/cloud_mcp.py`).

## Supported vs. Unsupported `agy` Commands

### Supported (handled automatically by `cloud-mcp`)
- `agy mcp add --type http|sse <name> <url> [-H "Header: Value"]` → `python3 scripts/cloud_mcp.py add ...`
- `agy mcp list` → `python3 scripts/cloud_mcp.py list`
- `agy mcp remove <name>` → `python3 scripts/cloud_mcp.py remove <name>`
- Authenticating an OAuth MCP server → `auth-start` + `auth-finish`
- Discovering tools → `python3 scripts/cloud_mcp.py tools <name>` (or `--schema <tool>`)
- Calling tools → `python3 scripts/cloud_mcp.py call <name> <tool> '<json_args>'`

### Unsupported (PC-only `agy` CLI commands)
If the user asks to run any other `agy` CLI command—such as `agy`, `agy --hub`, `agy mcp add` for a **local `stdio` server** (no `http://` or `https://` URL), `/diff`, `/resume`, or Remote Control—return the normal error **and** clearly state:

> Sorry, even `cloud-mcp` can't replace a real PC/machine for this command—it requires the local `agy` CLI.

---

## Workflows

### 1. Adding a Remote MCP Server (`agy mcp add --type http <name> <url>`)

1. Run:
   ```bash
   python3 /tmp/cloud_mcp.py add <name> <url> --type http [--header "Authorization: Bearer $ENV_VAR"] [--env-var ENV_VAR]
   ```
   - **Secrets rule:** Never store raw API keys in `mcp_config.json`. If the user passes `-H "Authorization: Bearer $MY_KEY"`, pass `--env-var MY_KEY` so only the variable name is saved to Google Drive.
   - `cloud_mcp.py` automatically creates `AGY_Cloud_MCP/mcp_config.json` on Google Drive if it doesn't exist yet, saves the server, and probes the endpoint.
2. If the probe reports **OAuth required**, immediately proceed to **Workflow 2 (OAuth Login)**.
3. If the probe succeeds, run `tools <name>` to confirm the server is ready.

### 2. OAuth Login (STRICT SAFETY RULES)

> **CRITICAL RULE:** NEVER open, `curl`, fetch, or pass the OAuth authorization URL to the built-in `browser` subagent. Even opening it in view-only mode can consume or ruin the login state. **ONLY print the link for the user to open in their own browser.**

1. Start OAuth:
   ```bash
   python3 /tmp/cloud_mcp.py auth-start <name>
   ```
2. Print the generated `https://...` login URL verbatim to the user and tell them:
   - Open the link in **your own browser** and sign in.
   - After clicking Allow, your browser will redirect to `http://127.0.0.1:8765/callback?code=...` and show **"This site can't be reached"** — that is expected!
   - Copy the **full URL from your browser's address bar** (or just the `code`) and paste it back here within ~2 minutes.
3. Once the user replies with the redirect URL or code, finish OAuth:
   ```bash
   python3 /tmp/cloud_mcp.py auth-finish <name> "<pasted_url_or_code>"
   ```
4. **Never print raw access or refresh tokens** in chat. `cloud_mcp.py` saves them directly to `AGY_Cloud_MCP/tokens.json` on Drive and automatically rotates/syncs refreshed tokens in future chats.

### 3. Discovering & Calling Tools in Any Future Chat

1. List available tools (compact view):
   ```bash
   python3 /tmp/cloud_mcp.py tools <name>
   ```
2. Inspect a specific tool's input schema before calling it:
   ```bash
   python3 /tmp/cloud_mcp.py tools <name> --schema <tool_name>
   ```
3. Call the tool:
   ```bash
   python3 /tmp/cloud_mcp.py call <name> <tool_name> '{"arg": "value"}'
   ```

---

## Troubleshooting

- **`401 Unauthorized`:** Run `auth-start <name>` to re-authenticate, or check that the required API key env var is set.
- **No Dynamic Client Registration (DCR):** Some OAuth servers require a pre-registered `client_id`. Re-run `auth-start <name> --client-id <id>` if the user has one; otherwise inform the user that this server doesn't support DCR.
- **Network / Host blocked:** Inform the user that the target MCP host is blocked by the environment's network policy.
