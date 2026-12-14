import os
import re
import httpx
import logging

# We will load these from .env later
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

_KNOWN_HTML_TAGS = re.compile(r"</?(?:b|i|code|u|s|pre)>", re.IGNORECASE)


def _trim_telegram_text(text: str, limit: int = 4090) -> str:
    s = str(text or "")
    if len(s) <= limit:
        return s
    return s[: limit - 20] + "\n...[truncated]"


async def send_telegram_message(message: str):
    token = os.getenv("TELEGRAM_BOT_TOKEN", "") or TELEGRAM_BOT_TOKEN
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "") or TELEGRAM_CHAT_ID
    if not token or not chat_id:
        logging.warning("Telegram credentials not configured. Skipping message.")
        return

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    trimmed = _trim_telegram_text(message)
    payload = {
        "chat_id": chat_id,
        "text": trimmed,
        "parse_mode": "HTML",
    }

    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            response = await client.post(url, json=payload)
            if response.status_code == 400:
                # HTML parse error (ví dụ exception chứa <, >, & chưa escape) -> tự fallback gửi text thuần để 0% rớt tin!
                plain_text = _trim_telegram_text(_KNOWN_HTML_TAGS.sub("", trimmed))
                fallback_resp = await client.post(url, json={"chat_id": chat_id, "text": plain_text})
                fallback_resp.raise_for_status()
                return
            response.raise_for_status()
        except Exception as e:
            logging.error(f"Failed to send telegram message: {e}")
