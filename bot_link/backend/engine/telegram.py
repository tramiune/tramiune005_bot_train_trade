import logging
import os
import re
import httpx

_KNOWN_HTML_TAGS = re.compile(r"</?(?:b|i|code|u|s|pre)>", re.IGNORECASE)


def _trim_telegram_text(text: str, limit: int = 4090) -> str:
    s = str(text or "")
    if len(s) <= limit:
        return s
    return s[: limit - 20] + "\n...[truncated]"


async def send_telegram_message(message: str):
    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "")
    if not token or not chat_id or chat_id == "<WILL_BE_UPDATED>":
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
            resp = await client.post(url, json=payload)
            if resp.status_code == 400:
                plain_text = _trim_telegram_text(_KNOWN_HTML_TAGS.sub("", trimmed))
                fallback_resp = await client.post(url, json={"chat_id": chat_id, "text": plain_text})
                fallback_resp.raise_for_status()
                return
            resp.raise_for_status()
        except Exception as e:
            logging.error(f"[LINK Telegram] Failed to send message: {e}")
