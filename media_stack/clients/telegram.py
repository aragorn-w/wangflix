"""Telegram Bot API client. The token lives outside the repo, in
`$HOME/.claude/channels/telegram/.env`; `credentials()` loads it."""

from __future__ import annotations

import os
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path

from media_stack.paths import load_env_file


def credentials(log: Callable[[str], None] | None = None) -> tuple[str, str]:
    """`(token, chat_id)`, either possibly empty. Process env wins (both set: the `.env` is not
    read); else `TELEGRAM_ENV` (default `~/.claude/channels/telegram/.env`, never this repo's)
    fills the gaps. A read failure is reported through `log` (if given) and fails soft."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat = os.environ.get("TELEGRAM_CHAT_ID", "")
    if token and chat:
        return token, chat
    env_path = None
    try:
        env_path = Path(os.environ.get("TELEGRAM_ENV")
                        or Path.home() / ".claude" / "channels" / "telegram" / ".env")
        vals = load_env_file(env_path)
    except Exception as exc:
        if log:
            log(f"notify: could not read the Telegram .env ({env_path}): "
                f"{type(exc).__name__}: {exc}")
        return token, chat
    return token or vals.get("TELEGRAM_BOT_TOKEN", ""), chat or vals.get("TELEGRAM_CHAT_ID", "")


def send(bot_token: str, chat_id: str, text: str, *, timeout: int = 30) -> bool:
    """True on HTTP 200. The Bot API puts the token in the URL path, so callers must not log the
    request URL or response."""
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode()
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{bot_token}/sendMessage",
        data=data, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False
