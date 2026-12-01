#!/usr/bin/env python3
"""
Reusable: send messages to Jason's Telegram through a bot.
==========================================================
Any workflow that needs to push a report to Telegram (Upwork scout, Velabody alerts,
DIO dashboards) should call `send()` instead of hand-rolling requests.

Secrets live only in `.env` (gitignored) and are never printed:
    TELEGRAM_BOT_TOKEN   from @BotFather
    TELEGRAM_CHAT_ID     filled in by `discover` below

Commands (run from the Upwork/ folder with the project venv):
    .venv/bin/python tools/telegram_notify.py discover        # find + save chat id
    .venv/bin/python tools/telegram_notify.py test            # send a test message
    .venv/bin/python tools/telegram_notify.py send FILE.md    # send a file's text
    echo "hi" | .venv/bin/python tools/telegram_notify.py send -

Known limits handled here:
- Telegram caps one message at 4,096 characters -> long text is split on line breaks.
- 429 "Too Many Requests" -> wait `retry_after` seconds and retry (max 3 tries).
- Uses only the Python standard library, so it runs anywhere with no pip install.
- Messages are sent as plain text by default. Job titles and cover letters are full of
  characters (_ * [ ] etc.) that break Telegram's Markdown parser, and a parse error
  drops the whole message. Plain text never fails that way.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request

# Standard library only: the cloud routine's sandbox had no `requests` and its pip
# installed into a different interpreter (Dec 1 2026). No third-party imports here.

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # Upwork/
ENV_PATH = os.path.join(_ROOT, ".env")
API = "https://api.telegram.org/bot{token}/{method}"
MAX_LEN = 4096
MAX_TRIES = 3


# ---------------------------------------------------------------- config
def _load_env_file() -> None:
    """Minimal .env reader: KEY=value lines; real environment variables always win."""
    if not os.path.exists(ENV_PATH):
        return
    with open(ENV_PATH, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _config(require_chat: bool = True) -> dict:
    """Read token/chat id from the environment or .env; fail explicitly if missing."""
    _load_env_file()  # real env vars (cloud) win over .env
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not set (.env or environment).")
    if require_chat and not chat:
        raise RuntimeError("TELEGRAM_CHAT_ID is not set. Run: tools/telegram_notify.py discover")
    return {"token": token, "chat": chat}


def _call(token: str, method: str, payload: dict) -> dict:
    """POST one Bot API method with 429 retry. Raises on any non-ok response."""
    url = API.format(token=token, method=method)
    body = json.dumps(payload).encode("utf-8")
    for attempt in range(1, MAX_TRIES + 1):
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                status, raw = resp.status, resp.read()
        except urllib.error.HTTPError as err:   # Telegram returns JSON bodies on 4xx too
            status, raw = err.code, err.read()
        except urllib.error.URLError as err:    # DNS / blocked network: say so, no token
            raise RuntimeError(f"Telegram {method} unreachable: {err.reason}") from None
        data = json.loads(raw) if raw else {}
        if status == 429 and attempt < MAX_TRIES:
            wait = int(data.get("parameters", {}).get("retry_after", 5))
            time.sleep(wait)
            continue
        if not data.get("ok"):
            # Never include the token in the error: only method + Telegram's description.
            raise RuntimeError(f"Telegram {method} failed ({status}): {data.get('description')}")
        return data
    raise RuntimeError(f"Telegram {method} failed after {MAX_TRIES} tries")


# ---------------------------------------------------------------- splitting
def split_text(text: str, limit: int = MAX_LEN) -> list:
    """Split text into chunks <= limit, preferring paragraph, then line, then hard cuts."""
    text = text.strip()
    chunks = []
    while len(text) > limit:
        cut = text.rfind("\n\n", 0, limit)
        if cut < limit // 2:
            cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    if text:
        chunks.append(text)
    return chunks


# ---------------------------------------------------------------- public API
def send(text: str, disable_preview: bool = True) -> int:
    """Send `text` to the configured chat, split as needed. Returns messages sent."""
    cfg = _config()
    chunks = split_text(text)
    for chunk in chunks:
        _call(cfg["token"], "sendMessage", {
            "chat_id": cfg["chat"],
            "text": chunk,
            "disable_web_page_preview": disable_preview,
        })
    return len(chunks)


def discover() -> str:
    """Find the chat id from the latest message sent to the bot and save it to .env."""
    cfg = _config(require_chat=False)
    updates = _call(cfg["token"], "getUpdates", {}).get("result", [])
    chats = [u["message"]["chat"] for u in updates if "message" in u]
    if not chats:
        raise RuntimeError("No messages found. Open your bot in Telegram, send it 'hi', then retry.")
    chat = chats[-1]
    chat_id = str(chat["id"])
    # Reuse the .env writer from the Upwork API tool so .env editing lives in one place.
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from upwork_api import _set_env_values  # noqa: E402
    _set_env_values({"TELEGRAM_CHAT_ID": chat_id})
    return f"Saved TELEGRAM_CHAT_ID for chat with {chat.get('first_name') or chat.get('title')}"


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "discover":
        print(discover())
    elif cmd == "test":
        n = send("✅ Upwork Scout is connected. Reports will arrive here.")
        print(f"Sent {n} message(s).")
    elif cmd == "send" and len(sys.argv) > 2:
        src = sys.argv[2]
        body = sys.stdin.read() if src == "-" else open(src, encoding="utf-8").read()
        print(f"Sent {send(body)} message(s).")
    else:
        print(__doc__)
        sys.exit(1)
