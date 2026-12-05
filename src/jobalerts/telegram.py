from __future__ import annotations

import html
import os
import time

import requests

LIMIT = 3900  # Telegram max is 4096 chars per message


def send(text_blocks: list[str], header: str, chat_id: str = "", silent: bool = False) -> bool:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip() or str(chat_id or "").strip()
    if not token or not chat_id:
        print("Telegram secrets missing — message not sent. Preview:\n" + header + "\n\n" + "\n\n".join(text_blocks))
        return False

    messages, cur = [], header
    for block in text_blocks:
        if len(cur) + len(block) + 2 > LIMIT:
            messages.append(cur)
            cur = block
        else:
            cur += "\n\n" + block
    messages.append(cur)

    ok = True
    for m in messages:
        ok = _post(token, {"chat_id": chat_id, "text": m, "parse_mode": "HTML",
                           "disable_web_page_preview": True, "disable_notification": silent}) and ok
    return ok


def _post(token: str, payload: dict, attempts: int = 3) -> bool:
    """Send one message; retry on timeouts / server errors. Never raises."""
    for i in range(attempts):
        try:
            r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage", json=payload, timeout=30)
            if r.ok:
                return True
            print(f"Telegram error {r.status_code}: {r.text[:300]}")
            if r.status_code == 429:
                time.sleep(float((r.json().get("parameters") or {}).get("retry_after", 5)))
            elif r.status_code < 500:
                return False  # bad request / bad token: retrying won't help
        except requests.RequestException as e:
            print(f"Telegram network error (attempt {i + 1}): {e}")
        time.sleep(5 * (i + 1))
    return False


def esc(s: str) -> str:
    return html.escape(s or "", quote=False)
