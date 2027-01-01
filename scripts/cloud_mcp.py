#!/usr/bin/env python3
"""
cloud_mcp.py — Zero-dependency MCP Streamable HTTP/SSE + OAuth 2.1 PKCE client
backed by Google Drive (via `gdrive` CLI) for 100% cloud AI agents.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

DRIVE_FOLDER_NAME = "AGY_Cloud_MCP"
CONFIG_FILENAME = "mcp_config.json"
TOKENS_FILENAME = "tokens.json"
DEFAULT_REDIRECT_URI = "http://127.0.0.1:8765/callback"
CACHE_DIR = Path("/tmp/cloud_mcp_cache")
MCP_PROTOCOL_VERSION = "2025-03-26"


# ---------------------------------------------------------------------------
# Google Drive Storage Helpers (modern `gdrive readonly` / `gdrive mutate`)
# ---------------------------------------------------------------------------

def _run_gdrive(args: list[str]) -> str:
    cmd = ["gdrive", *args]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(f"gdrive command failed ({' '.join(cmd)}): {err}")
    return proc.stdout.strip()


def _parse_json_output(raw: str) -> Any:
    if not raw:
        return []
    return json.loads(raw)


def _find_drive_item(name: str, parent_id: str | None = None, is_folder: bool = False) -> str | None:
    mime_filter = (
        "mimeType = 'application/vnd.google-apps.folder'"
        if is_folder
        else "mimeType != 'application/vnd.google-apps.folder'"
    )
    q_parts = [f"name = '{name}'", mime_filter, "trashed = false"]
    if parent_id:
        q_parts.append(f"'{parent_id}' in parents")
    query = " and ".join(q_parts)
    out = _run_gdrive(["readonly", "search", "--query", query, "--json"])
    data = _parse_json_output(out)
    items = data if isinstance(data, list) else data.get("files", data.get("items", []))
    if items and isinstance(items, list):
        return items[0].get("id")
    return None


def ensure_drive_folder() -> str:
    folder_id = _find_drive_item(DRIVE_FOLDER_NAME, is_folder=True)
    if folder_id:
        return folder_id
    out = _run_gdrive(["mutate", "mkdir", DRIVE_FOLDER_NAME, "--json"])
    data = _parse_json_output(out)
    folder_id = data.get("id") if isinstance(data, dict) else None
    if not folder_id:
        folder_id = _find_drive_item(DRIVE_FOLDER_NAME, is_folder=True)
    if not folder_id:
        raise RuntimeError(f"Failed to create or locate Drive folder '{DRIVE_FOLDER_NAME}'.")
    return folder_id


def drive_load_json(filename: str) -> dict[str, Any]:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    local_path = CACHE_DIR / filename
    folder_id = ensure_drive_folder()
    file_id = _find_drive_item(filename, parent_id=folder_id, is_folder=False)
    if not file_id:
        return {}
    _run_gdrive(["readonly", "download", file_id, "--output", str(local_path)])
    if not local_path.exists():
        return {}
    try:
        return json.loads(local_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def drive_save_json(filename: str, payload: dict[str, Any]) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    local_path = CACHE_DIR / filename
    local_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    folder_id = ensure_drive_folder()
    file_id = _find_drive_item(filename, parent_id=folder_id, is_folder=False)
    if file_id:
        _run_gdrive(["mutate", "update", file_id, str(local_path)])
    else:
        _run_gdrive(["mutate", "upload", str(local_path), "--parent", folder_id])


# ---------------------------------------------------------------------------
# HTTP / MCP JSON-RPC Helpers
# ---------------------------------------------------------------------------

def _http_request(
    url: str,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: int = 30,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, resp_headers, resp.read()
    except urllib.error.HTTPError as e:
        resp_headers = {k.lower(): v for k, v in e.headers.items()} if e.headers else {}
        return e.code, resp_headers, e.read()
    except urllib.error.URLError as e:
        raise RuntimeError(f"Network error reaching {url}: {e.reason}") from e


def _parse_mcp_response(content_type: str, raw: bytes) -> dict[str, Any]:
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return {}
    if "text/event-stream" in content_type.lower() or text.startswith("event:") or text.startswith("data:"):
        last_json: dict[str, Any] = {}
        for line in text.splitlines():
            if line.startswith("data:"):
                chunk = line[5:].strip()
                if chunk and chunk != "[DONE]":
                    try:
                        parsed = json.loads(chunk)
                        if isinstance(parsed, dict):
                            last_json = parsed
                    except json.JSONDecodeError:
                        pass
        return last_json
    return json.loads(text)


def _resolve_auth_headers(name: str, server: dict[str, Any]) -> dict[str, str]:
    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    for k, v in server.get("headers", {}).items():
        headers[k] = v

    env_var = server.get("env_var")
    if env_var:
        val = os.environ.get(env_var)
        if not val:
            raise RuntimeError(f"Environment variable '${env_var}' is not set for server '{name}'.")
        headers.setdefault("Authorization", f"Bearer {val}")
        return headers

    tokens = drive_load_json(TOKENS_FILENAME)
    tok = tokens.get(name)
    if tok:
        expires_at = tok.get("expires_at", 0)
        if expires_at and time.time() >= (expires_at - 60):
            tok = _refresh_oauth_token(name, tok, tokens)
        access_token = tok.get("access_token")
        if access_token:
            headers["Authorization"] = f"Bearer {access_token}"
    return headers


def _refresh_oauth_token(
    name: str, tok: dict[str, Any], all_tokens: dict[str, Any]
) -> dict[str, Any]:
    refresh_token = tok.get("refresh_token")
    token_endpoint = tok.get("token_endpoint")
    client_id = tok.get("client_id")
    if not (refresh_token and token_endpoint and client_id):
        raise RuntimeError(
            f"Access token for '{name}' expired and cannot be refreshed. Run: auth-start {name}"
        )
    form = urllib.parse.urlencode(
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        }
    ).encode("utf-8")
    status, _, raw = _http_request(
        token_endpoint,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        body=form,
    )
    if status != 200:
        raise RuntimeError(
            f"Token refresh failed for '{name}' (HTTP {status}). Please re-authenticate: auth-start {name}"
        )
    data = json.loads(raw.decode("utf-8"))
    tok["access_token"] = data["access_token"]
    if data.get("refresh_token"):
        tok["refresh_token"] = data["refresh_token"]
    if data.get("expires_in"):
        tok["expires_at"] = int(time.time()) + int(data["expires_in"])
    all_tokens[name] = tok
    # Immediately sync rotated refresh_token back to Google Drive!
    drive_save_json(TOKENS_FILENAME, all_tokens)
    return tok


def _mcp_session_call(
    name: str, server: dict[str, Any], method: str, params: dict[str, Any] | None = None
) -> dict[str, Any]:
    url = server["url"]
    headers = _resolve_auth_headers(name, server)

    init_payload = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "cloud-mcp", "version": "1.0.0"},
            },
        }
    ).encode("utf-8")
    status, resp_headers, raw = _http_request(url, method="POST", headers=headers, body=init_payload)
    if status == 401:
        raise RuntimeError(f"401 Unauthorized for '{name}'. Run: auth-start {name}")
    if status >= 400:
        raise RuntimeError(f"MCP initialize failed (HTTP {status}): {raw.decode('utf-8', errors='replace')[:300]}")

    session_id = resp_headers.get("mcp-session-id")
    if session_id:
        headers["Mcp-Session-Id"] = session_id

    # Send notifications/initialized (best-effort)
    notif = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode("utf-8")
    _http_request(url, method="POST", headers=headers, body=notif)

    req_payload = json.dumps(
        {"jsonrpc": "2.0", "id": 2, "method": method, "params": params or {}}
    ).encode("utf-8")
    status, resp_headers, raw = _http_request(url, method="POST", headers=headers, body=req_payload)
    if status == 401:
        raise RuntimeError(f"401 Unauthorized for '{name}'. Run: auth-start {name}")
    if status >= 400:
        raise RuntimeError(f"MCP {method} failed (HTTP {status}): {raw.decode('utf-8', errors='replace')[:300]}")
    return _parse_mcp_response(resp_headers.get("content-type", ""), raw)


# ---------------------------------------------------------------------------
# OAuth 2.1 Discovery + DCR + PKCE
# ---------------------------------------------------------------------------

def _discover_oauth(mcp_url: str) -> dict[str, Any]:
    parsed = urllib.parse.urlparse(mcp_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"

    # Step 1: Probe MCP endpoint for 401 WWW-Authenticate resource_metadata
    status, resp_headers, _ = _http_request(mcp_url, method="POST", headers={"Content-Type": "application/json"}, body=b"{}")
    resource_meta_url: str | None = None
    if status == 401:
        www_auth = resp_headers.get("www-authenticate", "")
        m = re.search(r'resource_metadata="([^"]+)"', www_auth)
        if m:
            resource_meta_url = m.group(1)

    auth_server_issuer: str | None = None
    scopes: list[str] = []

    # Step 2: Fetch protected resource metadata
    for candidate in filter(None, [resource_meta_url, f"{origin}/.well-known/oauth-protected-resource"]):
        st, _, raw = _http_request(candidate, method="GET", headers={"Accept": "application/json"})
        if st == 200:
            try:
                rm = json.loads(raw.decode("utf-8"))
                servers = rm.get("authorization_servers", [])
                if servers:
                    auth_server_issuer = servers[0].rstrip("/")
                if rm.get("scopes_supported"):
                    scopes = rm["scopes_supported"]
                break
            except json.JSONDecodeError:
                pass

    # Step 3: Fetch authorization server metadata
    base = auth_server_issuer or origin
    for well_known in [
        f"{base}/.well-known/oauth-authorization-server",
        f"{base}/.well-known/openid-configuration",
    ]:
        st, _, raw = _http_request(well_known, method="GET", headers={"Accept": "application/json"})
        if st == 200:
            meta = json.loads(raw.decode("utf-8"))
            if scopes and "scopes_supported" not in meta:
                meta["scopes_supported"] = scopes
            return meta

    raise RuntimeError(f"Could not discover OAuth metadata for {mcp_url}.")


def _pkce_pair() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


# ---------------------------------------------------------------------------
# CLI Commands
# ---------------------------------------------------------------------------

def cmd_add(args: argparse.Namespace) -> None:
    if not (args.url.startswith("http://") or args.url.startswith("https://")):
        print(
            "Error: Local stdio MCP servers are not supported in AGY Cloud.\n"
            "Sorry, even cloud-mcp can't replace a real PC/machine for this command—it requires the local agy CLI.",
            file=sys.stderr,
        )
        sys.exit(1)

    headers: dict[str, str] = {}
    env_var = args.env_var
    for h in args.header or []:
        if ":" not in h:
            raise ValueError(f"Invalid header format (expected 'Key: Value'): {h}")
        k, v = h.split(":", 1)
        k, v = k.strip(), v.strip()
        # Detect $VAR placeholder so raw secrets are never written to Drive
        m = re.search(r"\$([A-Za-z_][A-Za-z0-9_]*)", v)
        if m and k.lower() == "authorization" and not env_var:
            env_var = m.group(1)
        else:
            headers[k] = v

    config = drive_load_json(CONFIG_FILENAME)
    servers = config.setdefault("mcpServers", {})
    servers[args.name] = {
        "url": args.url,
        "type": args.type,
        "headers": headers,
        "env_var": env_var,
        "client_id": args.client_id,
    }
    drive_save_json(CONFIG_FILENAME, config)
    print(f"Saved MCP server '{args.name}' ({args.url}) to Google Drive ({DRIVE_FOLDER_NAME}/{CONFIG_FILENAME}).")

    # Quick probe
    status, _, _ = _http_request(args.url, method="POST", headers={"Content-Type": "application/json"}, body=b"{}")
    if status == 401 and not env_var:
        print(f"Auth required (HTTP 401). Next step: run `auth-start {args.name}`.")
    else:
        print(f"Server '{args.name}' is ready. Run `tools {args.name}` to list its tools.")


def cmd_list(_args: argparse.Namespace) -> None:
    config = drive_load_json(CONFIG_FILENAME)
    servers = config.get("mcpServers", {})
    if not servers:
        print(f"No MCP servers configured in {DRIVE_FOLDER_NAME}/{CONFIG_FILENAME}.")
        return
    for name, info in servers.items():
        auth = f"env:${info['env_var']}" if info.get("env_var") else "oauth/none"
        print(f"- {name}: {info['url']} ({info.get('type', 'http')}, {auth})")


def cmd_remove(args: argparse.Namespace) -> None:
    config = drive_load_json(CONFIG_FILENAME)
    servers = config.get("mcpServers", {})
    if args.name not in servers:
        print(f"Server '{args.name}' not found.")
        return
    del servers[args.name]
    drive_save_json(CONFIG_FILENAME, config)

    tokens = drive_load_json(TOKENS_FILENAME)
    if args.name in tokens:
        del tokens[args.name]
        drive_save_json(TOKENS_FILENAME, tokens)
    print(f"Removed MCP server '{args.name}' from Google Drive.")


def cmd_auth_start(args: argparse.Namespace) -> None:
    config = drive_load_json(CONFIG_FILENAME)
    server = config.get("mcpServers", {}).get(args.name)
    if not server:
        raise RuntimeError(f"Server '{args.name}' not found. Add it first with `add`.")

    meta = _discover_oauth(server["url"])
    auth_endpoint = meta.get("authorization_endpoint")
    token_endpoint = meta.get("token_endpoint")
    reg_endpoint = meta.get("registration_endpoint")
    if not (auth_endpoint and token_endpoint):
        raise RuntimeError("OAuth metadata is missing authorization_endpoint or token_endpoint.")

    client_id = args.client_id or server.get("client_id")
    redirect_uri = args.redirect_uri or DEFAULT_REDIRECT_URI

    if not client_id:
        if not reg_endpoint:
            raise RuntimeError(
                "This MCP server does not support Dynamic Client Registration (DCR). "
                "Re-run with `--client-id <your_client_id>` if you have one."
            )
        reg_body = json.dumps(
            {
                "client_name": "cloud-mcp",
                "redirect_uris": [redirect_uri],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
            }
        ).encode("utf-8")
        st, _, raw = _http_request(
            reg_endpoint,
            method="POST",
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            body=reg_body,
        )
        if st not in (200, 201):
            raise RuntimeError(f"Dynamic Client Registration failed (HTTP {st}): {raw.decode('utf-8', errors='replace')[:300]}")
        reg_data = json.loads(raw.decode("utf-8"))
        client_id = reg_data["client_id"]

    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(24)

    pending_path = Path(f"/tmp/cloud_mcp_pending_{args.name}.json")
    pending_path.write_text(
        json.dumps(
            {
                "client_id": client_id,
                "code_verifier": verifier,
                "state": state,
                "token_endpoint": token_endpoint,
                "redirect_uri": redirect_uri,
            }
        ),
        encoding="utf-8",
    )

    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
    }
    if meta.get("scopes_supported"):
        params["scope"] = " ".join(meta["scopes_supported"])

    auth_url = f"{auth_endpoint}?{urllib.parse.urlencode(params)}"
    print("OPEN THIS URL IN YOUR OWN BROWSER (DO NOT OPEN IN VM BROWSER):")
    print(auth_url)


def cmd_auth_finish(args: argparse.Namespace) -> None:
    pending_path = Path(f"/tmp/cloud_mcp_pending_{args.name}.json")
    if not pending_path.exists():
        raise RuntimeError(f"No pending OAuth session for '{args.name}'. Run `auth-start {args.name}` first.")

    pending = json.loads(pending_path.read_text(encoding="utf-8"))
    raw_input = args.redirect_url_or_code.strip()

    if raw_input.startswith("http://") or raw_input.startswith("https://") or "code=" in raw_input:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(raw_input).query)
        code = (qs.get("code") or [None])[0]
        returned_state = (qs.get("state") or [None])[0]
        if returned_state and returned_state != pending["state"]:
            raise RuntimeError("OAuth state mismatch! Please restart with `auth-start`.")
    else:
        code = raw_input

    if not code:
        raise RuntimeError("Could not find authorization `code` in your input.")

    form = urllib.parse.urlencode(
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": pending["redirect_uri"],
            "client_id": pending["client_id"],
            "code_verifier": pending["code_verifier"],
        }
    ).encode("utf-8")

    st, _, raw = _http_request(
        pending["token_endpoint"],
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        body=form,
    )
    if st != 200:
        raise RuntimeError(f"Token exchange failed (HTTP {st}): {raw.decode('utf-8', errors='replace')[:300]}")

    data = json.loads(raw.decode("utf-8"))
    tokens = drive_load_json(TOKENS_FILENAME)
    tokens[args.name] = {
        "access_token": data["access_token"],
        "refresh_token": data.get("refresh_token"),
        "expires_at": int(time.time()) + int(data.get("expires_in", 3600)),
        "token_endpoint": pending["token_endpoint"],
        "client_id": pending["client_id"],
    }
    drive_save_json(TOKENS_FILENAME, tokens)
    pending_path.unlink(missing_ok=True)
    print(f"Authenticated '{args.name}' and saved tokens to Google Drive (expires in {data.get('expires_in', 3600)}s).")


def cmd_tools(args: argparse.Namespace) -> None:
    config = drive_load_json(CONFIG_FILENAME)
    server = config.get("mcpServers", {}).get(args.name)
    if not server:
        raise RuntimeError(f"Server '{args.name}' not found.")

    resp = _mcp_session_call(args.name, server, "tools/list")
    tools = resp.get("result", {}).get("tools", [])
    if args.schema:
        for t in tools:
            if t.get("name") == args.schema:
                print(json.dumps(t, indent=2))
                return
        raise RuntimeError(f"Tool '{args.schema}' not found on server '{args.name}'.")

    if not tools:
        print(f"No tools returned by '{args.name}'.")
        return
    for t in tools:
        desc = (t.get("description") or "").splitlines()[0][:100]
        print(f"- {t.get('name')}: {desc}")


def cmd_call(args: argparse.Namespace) -> None:
    config = drive_load_json(CONFIG_FILENAME)
    server = config.get("mcpServers", {}).get(args.name)
    if not server:
        raise RuntimeError(f"Server '{args.name}' not found.")

    arguments = json.loads(args.arguments) if args.arguments else {}
    resp = _mcp_session_call(
        args.name, server, "tools/call", {"name": args.tool, "arguments": arguments}
    )
    print(json.dumps(resp.get("result", resp), indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description="Cloud MCP client backed by Google Drive")
    sub = parser.add_subparsers(dest="command", required=True)

    p_add = sub.add_parser("add", help="Add a remote HTTP/SSE MCP server")
    p_add.add_argument("name")
    p_add.add_argument("url")
    p_add.add_argument("--type", choices=["http", "sse"], default="http")
    p_add.add_argument("-H", "--header", action="append", default=[])
    p_add.add_argument("--env-var", default=None)
    p_add.add_argument("--client-id", default=None)
    p_add.set_defaults(func=cmd_add)

    p_list = sub.add_parser("list", help="List configured MCP servers")
    p_list.set_defaults(func=cmd_list)

    p_rm = sub.add_parser("remove", help="Remove a configured MCP server")
    p_rm.add_argument("name")
    p_rm.set_defaults(func=cmd_remove)

    p_as = sub.add_parser("auth-start", help="Start OAuth 2.1 PKCE login for an MCP server")
    p_as.add_argument("name")
    p_as.add_argument("--client-id", default=None)
    p_as.add_argument("--redirect-uri", default=DEFAULT_REDIRECT_URI)
    p_as.set_defaults(func=cmd_auth_start)

    p_af = sub.add_parser("auth-finish", help="Complete OAuth login with pasted redirect URL or code")
    p_af.add_argument("name")
    p_af.add_argument("redirect_url_or_code")
    p_af.set_defaults(func=cmd_auth_finish)

    p_tools = sub.add_parser("tools", help="List tools (or inspect one tool schema)")
    p_tools.add_argument("name")
    p_tools.add_argument("--schema", default=None)
    p_tools.set_defaults(func=cmd_tools)

    p_call = sub.add_parser("call", help="Call a tool on an MCP server")
    p_call.add_argument("name")
    p_call.add_argument("tool")
    p_call.add_argument("arguments", nargs="?", default="{}")
    p_call.set_defaults(func=cmd_call)

    args = parser.parse_args()
    try:
        args.func(args)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
