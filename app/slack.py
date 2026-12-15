"""Slack Events API verification, UAE Meta lead message parser, and thread status updates."""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Optional

import httpx

from .routing import normalize_uae_lead_phone

logger = logging.getLogger("conferencing.slack")

# Matches wa.me/971588245540 links emitted by clinica-landing/leads-api
_WA_LINK_RE = re.compile(r"wa\.me/(\d{8,15})", re.IGNORECASE)
# Matches labeled phone lines (e.g. "Phone: +971 50 123 4567", "*Mobile*: 0501234567")
_LABELED_PHONE_RE = re.compile(
    r"(?:phone|mobile|whatsapp|number|contact|tel)\s*[*_`]*\s*[:\-–]\s*[*_`]*\s*([+\d][\d\s().\-]{7,18}\d)",
    re.IGNORECASE,
)
# Fallback international or UAE local mobile pattern
_GENERIC_PHONE_RE = re.compile(r"(?:\+\d{1,3}[\s\-]?\d[\d\s\-]{7,14}\d|\b05\d[\s\-]?\d{3}[\s\-]?\d{4}\b)")

_NAME_RE = re.compile(r"(?:^|\n)\s*[*_•\-]*\s*(?:name|lead(?:\s+name)?)\s*[*_]*\s*[:\-–]\s*[*_]*\s*([^\n|*`]+)", re.IGNORECASE)
_CLINIC_RE = re.compile(r"(?:^|\n)\s*[*_•\-]*\s*(?:clinic|company|business)\s*[*_]*\s*[:\-–]\s*[*_]*\s*([^\n|*`]+)", re.IGNORECASE)
_CITY_RE = re.compile(r"(?:^|\n)\s*[*_•\-]*\s*(?:city|emirate|location)\s*[*_]*\s*[:\-–]\s*[*_]*\s*([^\n|*`]+)", re.IGNORECASE)

_IGNORED_SUBTYPES = frozenset({
    "message_changed",
    "message_deleted",
    "channel_join",
    "channel_leave",
    "channel_topic",
    "channel_purpose",
    "thread_broadcast",
})


@dataclass
class ExtractedSlackLead:
    lead_phone: str
    name: str = ""
    clinic: str = ""
    city: str = ""
    channel: str = ""
    message_ts: str = ""
    raw_text: str = ""


def verify_slack_signature(
    *,
    signing_secret: str,
    timestamp: str,
    signature: str,
    raw_body: bytes,
    now_epoch: Optional[float] = None,
    max_skew_seconds: int = 300,
) -> bool:
    """Verify Slack's `X-Slack-Signature` HMAC-SHA256 header."""
    secret = (signing_secret or "").strip()
    if not secret:
        return True
    if not timestamp or not signature:
        return False
    try:
        ts_val = int(timestamp)
    except ValueError:
        return False
    now = time.time() if now_epoch is None else now_epoch
    if abs(now - ts_val) > max_skew_seconds:
        return False

    basestring = f"v0:{timestamp}:".encode("utf-8") + raw_body
    digest = hmac.new(secret.encode("utf-8"), basestring, hashlib.sha256).hexdigest()
    expected = f"v0={digest}"
    return hmac.compare_digest(expected, signature.strip())


def _collect_slack_text(event: dict[str, Any]) -> str:
    """Gather human-readable text across message text, Block Kit blocks, and attachments."""
    parts: list[str] = []
    if event.get("text"):
        parts.append(str(event["text"]))

    for block in event.get("blocks") or []:
        if not isinstance(block, dict):
            continue
        text_obj = block.get("text")
        if isinstance(text_obj, dict) and text_obj.get("text"):
            parts.append(str(text_obj["text"]))
        for field in block.get("fields") or []:
            if isinstance(field, dict) and field.get("text"):
                parts.append(str(field["text"]))
        for elem in block.get("elements") or []:
            if isinstance(elem, dict):
                if elem.get("text"):
                    parts.append(str(elem["text"]))
                for sub in elem.get("elements") or []:
                    if isinstance(sub, dict):
                        if sub.get("url"):
                            parts.append(str(sub["url"]))
                        if sub.get("text"):
                            parts.append(str(sub["text"]))

    for att in event.get("attachments") or []:
        if not isinstance(att, dict):
            continue
        for key in ("pretext", "title", "text", "fallback"):
            if att.get(key):
                parts.append(str(att[key]))
        for field in att.get("fields") or []:
            if isinstance(field, dict):
                title = str(field.get("title") or "").strip()
                value = str(field.get("value") or "").strip()
                if title and value:
                    parts.append(f"{title}: {value}")
                elif value:
                    parts.append(value)

    return "\n".join(parts)


def extract_lead_from_slack_event(
    event: dict[str, Any],
    *,
    allowed_channel_id: str = "",
    ignore_bot_id: str = "",
) -> Optional[ExtractedSlackLead]:
    """Extract a UAE Meta lead from a Slack `message` event payload, or return None."""
    if not isinstance(event, dict) or event.get("type") != "message":
        return None
    if event.get("subtype") in _IGNORED_SUBTYPES:
        return None
    # Ignore replies in threads (our own status updates land in threads)
    if event.get("thread_ts") and event.get("thread_ts") != event.get("ts"):
        return None

    channel = str(event.get("channel") or "").strip()
    if allowed_channel_id and channel != allowed_channel_id.strip():
        return None
    if ignore_bot_id and str(event.get("bot_id") or "").strip() == ignore_bot_id.strip():
        return None

    combined = _collect_slack_text(event)
    if not combined.strip():
        return None

    # Prefer explicit wa.me link, then labeled phone field, then generic international/UAE number.
    raw_phone = ""
    wa_match = _WA_LINK_RE.search(combined)
    if wa_match:
        raw_phone = f"+{wa_match.group(1)}"
    else:
        labeled = _LABELED_PHONE_RE.search(combined)
        if labeled:
            raw_phone = labeled.group(1)
        else:
            generic = _GENERIC_PHONE_RE.search(combined)
            if generic:
                raw_phone = generic.group(0)

    lead_phone = normalize_uae_lead_phone(raw_phone)
    if not lead_phone:
        return None

    name_m = _NAME_RE.search(combined)
    clinic_m = _CLINIC_RE.search(combined)
    city_m = _CITY_RE.search(combined)

    return ExtractedSlackLead(
        lead_phone=lead_phone,
        name=name_m.group(1).strip(" *_") if name_m else "",
        clinic=clinic_m.group(1).strip(" *_") if clinic_m else "",
        city=city_m.group(1).strip(" *_") if city_m else "",
        channel=channel,
        message_ts=str(event.get("ts") or "").strip(),
        raw_text=combined[:1000],
    )


async def post_slack_thread_reply(
    *,
    bot_token: str,
    channel: str,
    thread_ts: str,
    text: str,
) -> bool:
    """Post a call progress update into the lead's Slack thread (best-effort)."""
    token = (bot_token or "").strip()
    if not token or not channel or not thread_ts:
        return False
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                "https://slack.com/api/chat.postMessage",
                headers={"Authorization": f"Bearer {token}"},
                json={"channel": channel, "thread_ts": thread_ts, "text": text},
            )
        if resp.is_success:
            data = resp.json()
            if data.get("ok"):
                return True
            logger.warning("[slack] chat.postMessage error: %s", data.get("error"))
    except Exception as exc:
        logger.warning("[slack] chat.postMessage failed: %s", exc)
    return False
