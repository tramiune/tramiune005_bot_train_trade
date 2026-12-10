import logging
import os
import re
import httpx


async def send_telegram_message(message: str) -> bool:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id or chat_id == "<WILL_BE_UPDATED>":
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": message,
        "parse_mode": "HTML",
    }
    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            resp = await client.post(url, json=payload)
            if resp.status_code == 400:
                logging.warning(
                    f"[SQUEEZE Telegram] HTML rejected (400: {resp.text[:200]}), retrying plain text..."
                )
                plain_text = re.sub(r"</?(?:b|i|code|pre|u|s|a)(?:\s[^>]*)?>", "", message)
                resp2 = await client.post(url, json={"chat_id": chat_id, "text": plain_text})
                resp2.raise_for_status()
                return True
            resp.raise_for_status()
            return True
        except Exception as e:
            logging.error(f"[SQUEEZE Telegram] Failed to send message: {e}")
            return False
