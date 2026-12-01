#!/usr/bin/env python3
"""
Reusable: Upwork API access (credentials, OAuth2 login, GraphQL calls).
=======================================================================
Any bid workflow that needs job or client details should call this instead of
scraping the website. Secrets live only in `.env` and `upwork_token.json`
(both gitignored) and are never printed.

Commands (run from the Upwork/ folder with the project venv):
    .venv/bin/python tools/upwork_api.py setup   # type Client ID/secret, hidden
    .venv/bin/python tools/upwork_api.py login   # one-time browser authorize
    .venv/bin/python tools/upwork_api.py test    # confirm the token works
"""

import getpass
import json
import os
import sys
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer

import requests
from dotenv import load_dotenv

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # Upwork/
ENV_PATH = os.path.join(_ROOT, ".env")
TOKEN_PATH = os.path.join(_ROOT, "upwork_token.json")

AUTHORIZE_URL = "https://www.upwork.com/ab/account-security/oauth2/authorize"
TOKEN_URL = "https://www.upwork.com/api/v3/oauth2/token"
GRAPHQL_URL = "https://api.upwork.com/graphql"
DEFAULT_REDIRECT = "http://localhost:8765/callback"


# ---------------------------------------------------------------- .env helpers
def _set_env_values(values: dict) -> None:
    """Insert or replace KEY=value lines in .env without touching other lines."""
    lines = []
    if os.path.exists(ENV_PATH):
        with open(ENV_PATH, "r", encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    remaining = dict(values)
    for i, line in enumerate(lines):
        key = line.split("=", 1)[0].strip()
        if key in remaining:
            lines[i] = f"{key}={remaining.pop(key)}"
    if remaining:
        lines += ["", "# ---- Upwork API ----"]
        lines += [f"{k}={v}" for k, v in remaining.items()]
    with open(ENV_PATH, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    os.chmod(ENV_PATH, 0o600)


def _config() -> dict:
    """Read Upwork settings from .env; fail explicitly if setup hasn't run."""
    load_dotenv(ENV_PATH, override=True)
    cfg = {
        "client_id": os.getenv("UPWORK_CLIENT_ID", ""),
        "client_secret": os.getenv("UPWORK_CLIENT_SECRET", ""),
        "redirect_uri": os.getenv("UPWORK_REDIRECT_URI", DEFAULT_REDIRECT),
    }
    if not cfg["client_id"] or not cfg["client_secret"]:
        sys.exit("Missing UPWORK_CLIENT_ID / UPWORK_CLIENT_SECRET. Run: tools/upwork_api.py setup")
    return cfg


# ---------------------------------------------------------------- token store
def _save_token(tok: dict) -> None:
    tok["expires_at"] = int(time.time()) + int(tok.get("expires_in", 0)) - 60
    with open(TOKEN_PATH, "w", encoding="utf-8") as fh:
        json.dump(tok, fh)
    os.chmod(TOKEN_PATH, 0o600)


def _token_request(data: dict, cfg: dict) -> dict:
    data = {**data, "client_id": cfg["client_id"], "client_secret": cfg["client_secret"]}
    r = requests.post(TOKEN_URL, data=data, timeout=30)
    if r.status_code != 200:
        sys.exit(f"Token request failed ({r.status_code}): {r.text[:300]}")
    return r.json()


def access_token() -> str:
    """Return a valid access token, refreshing it when expired."""
    if not os.path.exists(TOKEN_PATH):
        sys.exit("Not logged in. Run: tools/upwork_api.py login")
    with open(TOKEN_PATH, "r", encoding="utf-8") as fh:
        tok = json.load(fh)
    if time.time() >= tok.get("expires_at", 0):
        cfg = _config()
        new = _token_request(
            {"grant_type": "refresh_token", "refresh_token": tok["refresh_token"]}, cfg
        )
        new.setdefault("refresh_token", tok["refresh_token"])
        _save_token(new)
        tok = new
    return tok["access_token"]


def graphql(query: str, variables: dict = None) -> dict:
    """Run one GraphQL query; raise on HTTP or GraphQL errors."""
    r = requests.post(
        GRAPHQL_URL,
        json={"query": query, "variables": variables or {}},
        headers={"Authorization": f"Bearer {access_token()}"},
        timeout=30,
    )
    if r.status_code != 200:
        raise RuntimeError(f"GraphQL HTTP {r.status_code}: {r.text[:300]}")
    body = r.json()
    if body.get("errors"):
        raise RuntimeError(f"GraphQL errors: {json.dumps(body['errors'])[:500]}")
    return body["data"]


# ---------------------------------------------------------------- commands
def cmd_setup() -> None:
    """Prompt for credentials with hidden input and write them to .env."""
    print("Paste values from upwork.com/developer/keys (input is hidden).")
    cid = getpass.getpass("Client ID (Key): ").strip()
    secret = getpass.getpass("Client Secret: ").strip()
    redirect = input(f"Callback URL [{DEFAULT_REDIRECT}]: ").strip() or DEFAULT_REDIRECT
    if not cid or not secret:
        sys.exit("Client ID and secret are both required. Nothing saved.")
    # Guard: a pasted command (not a URL) once landed here and broke login.
    if not redirect.startswith(("http://", "https://")) or " " in redirect:
        sys.exit(f"Callback URL must look like {DEFAULT_REDIRECT}. Nothing saved.")
    _set_env_values(
        {"UPWORK_CLIENT_ID": cid, "UPWORK_CLIENT_SECRET": secret, "UPWORK_REDIRECT_URI": redirect}
    )
    print(f"Saved to .env (ID ends ...{cid[-4:]}). Next: tools/upwork_api.py login")


def cmd_login() -> None:
    """Authorization-code flow: open browser, catch the code on localhost."""
    cfg = _config()
    parsed = urllib.parse.urlparse(cfg["redirect_uri"])
    if parsed.hostname not in ("localhost", "127.0.0.1"):
        sys.exit("UPWORK_REDIRECT_URI must be a localhost URL for terminal login.")
    port = parsed.port or 80
    result = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            result["code"] = (qs.get("code") or [""])[0]
            result["error"] = (qs.get("error") or [""])[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<h3>Upwork connected. You can close this tab.</h3>")

        def log_message(self, *args):
            pass

    url = AUTHORIZE_URL + "?" + urllib.parse.urlencode(
        {"response_type": "code", "client_id": cfg["client_id"], "redirect_uri": cfg["redirect_uri"]}
    )
    print("Opening Upwork to authorize. If nothing opens, visit:\n" + url)
    webbrowser.open(url)
    server = HTTPServer(("127.0.0.1", port), Handler)
    while "code" not in result:
        server.handle_request()
    server.server_close()
    if not result["code"]:
        sys.exit(f"Authorization failed: {result.get('error') or 'no code returned'}")
    tok = _token_request(
        {"grant_type": "authorization_code", "code": result["code"], "redirect_uri": cfg["redirect_uri"]},
        cfg,
    )
    _save_token(tok)
    print("Logged in. Token saved to upwork_token.json. Next: tools/upwork_api.py test")


def cmd_test() -> None:
    data = graphql("query { user { id nid name } }")
    print("API OK — connected as:", data["user"].get("name") or data["user"].get("nid"))


if __name__ == "__main__":
    cmds = {"setup": cmd_setup, "login": cmd_login, "test": cmd_test}
    if len(sys.argv) != 2 or sys.argv[1] not in cmds:
        sys.exit("Usage: tools/upwork_api.py [setup|login|test]")
    cmds[sys.argv[1]]()
