"""WhatsApp Business Cloud API: webhook verification, signature check, reply.

Meta only allows business-specific assistants on the WhatsApp Business Platform
(customer support, orders, bookings), not general-purpose chatbots. This bot answers
from one business's data only, which is the allowed use."""
from __future__ import annotations

import hashlib
import hmac

import httpx

GRAPH = "https://graph.facebook.com/v21.0"


def valid_signature(app_secret: str, body: bytes, header: str | None) -> bool:
    if not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header[7:])


def inbound_texts(payload: dict) -> list[tuple[str, str]]:
    """[(from_number, text)] for every text message in a webhook payload."""
    out = []
    for entry in payload.get("entry", []):
        for ch in entry.get("changes", []):
            for m in ch.get("value", {}).get("messages", []) or []:
                if m.get("type") == "text":
                    out.append((m["from"], m["text"]["body"]))
    return out


def send_text(token: str, phone_number_id: str, to: str, body: str) -> None:
    r = httpx.post(f"{GRAPH}/{phone_number_id}/messages", timeout=20,
                   headers={"Authorization": f"Bearer {token}"},
                   json={"messaging_product": "whatsapp", "to": to, "type": "text",
                         "text": {"body": body[:4000]}})
    r.raise_for_status()
