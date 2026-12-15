"""Maqsam Conferencing API provider (`POST https://api.{base_url}/v1/conferences`).

Spec reference: https://portal.mq.maqsam.com/docs/v1/conferencing

Wire details verified directly against Maqsam's live documentation:
  - Endpoint: POST https://api.{base_url}/v1/conferences
  - Encoding: application/x-www-form-urlencoded (Basic Auth: access_key_id / access_secret)
  - Response: HTTP 200 with a plain ConferenceId string (<= 255 bytes), async
  - Maqsam returns 400 if ANY unknown param is present, so only documented non-empty fields are sent
  - Confirmation digit is hardcoded to '1' in Maqsam's state machine
  - Callbacks POST application/x-www-form-urlencoded on every state machine event; prose uses
    hyphenated names while the doc's Graphviz diagram uses underscored names — we normalize both.

Important capability boundaries (per docs/conferencing-service-design.md):
  - Maqsam /v1/conferences is strictly 2-party (FirstParty + SecondParty). It does NOT expose
    endpoints to attach arbitrary metadata to FirstParty, add a 3rd participant (leg C), or
    mute/unmute a participant mid-call. Those calls fail explicitly with CapabilityNotSupportedError,
    and correlation automatically falls back to DID pool mode.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any, Mapping, Optional
from urllib.parse import urlparse

import httpx

from ..models import ConferenceStatus, ProviderCapabilities
from ..store import normalize_digits
from .base import (
    ConferenceProvider,
    ProviderCreateParams,
    ProviderCreateResult,
    ProviderError,
)

logger = logging.getLogger("conferencing.providers.maqsam")

# Documented Maqsam states (normalized to lowercase hyphenated form) -> ConferenceStatus
_STATE_MAP: dict[str, ConferenceStatus] = {
    "initialized": ConferenceStatus.INITIALIZED,
    "awaiting-first-party": ConferenceStatus.AWAITING_FIRST_PARTY,
    "awaiting-first-party-confirmation": ConferenceStatus.AWAITING_FIRST_PARTY_CONFIRMATION,
    # Variant appearing in the doc's embedded Graphviz diagram (`awaiting_first_party_confirm`)
    "awaiting-first-party-confirm": ConferenceStatus.AWAITING_FIRST_PARTY_CONFIRMATION,
    "awaiting-second-party": ConferenceStatus.AWAITING_SECOND_PARTY,
    "in-conference": ConferenceStatus.IN_CONFERENCE,
    "closing": ConferenceStatus.CLOSING,
    "terminated": ConferenceStatus.TERMINATED,
}

# Canonical event names
EVENT_STARTING = "starting"
EVENT_RETRYING_FIRST_PARTY = "retrying-first-party"
EVENT_FIRST_PARTY_CONNECTED = "first-party-connected"
EVENT_FIRST_PARTY_CONFIRMED = "first-party-confirmed"
EVENT_FIRST_PARTY_NOT_CONFIRMED = "first-party-not-confirmed"
EVENT_FIRST_PARTY_UNREACHABLE = "first-party-unreachable"
EVENT_RETRYING_SECOND_PARTY = "retrying-second-party"
EVENT_SECOND_PARTY_CONNECTED = "second-party-connected"
EVENT_SECOND_PARTY_UNREACHABLE = "second-party-unreachable"
EVENT_FIRST_PARTY_HANGUP = "first-party-hangup"
EVENT_SECOND_PARTY_HANGUP = "second-party-hangup"
EVENT_TIMEOUT_REACHED = "timeout-reached"
EVENT_CLOSED = "closed"

DEFAULT_MAQSAM_TIMEOUT = 3600


def to_maqsam_number(phone: str) -> str:
    """Format phone number for Maqsam REST APIs: E.164 digits without leading '+'."""
    return normalize_digits(phone)


def normalize_token(value: Optional[str]) -> str:
    """Normalize Maqsam state/event identifiers across hyphen vs underscore variants."""
    return (value or "").strip().lower().replace("_", "-")


def _validate_http_url(label: str, url: str) -> str:
    cleaned = (url or "").strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"{label} must be a valid http(s) URL, got {url!r}")
    return cleaned


def _parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("true", "1", "yes", "t")


def _parse_int(value: Any, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _parse_float(value: Any) -> Optional[float]:
    if value in (None, ""):
        return None
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


@dataclass
class MaqsamCallbackPayload:
    conference_id: str
    event: str
    from_state: Optional[ConferenceStatus]
    to_state: Optional[ConferenceStatus]
    raw_from_state: str
    raw_to_state: str
    first_party_connected: bool
    second_party_connected: bool
    first_party_trials: int
    second_party_trials: int
    first_party_unreachable_reason: Optional[str] = None
    second_party_unreachable_reason: Optional[str] = None
    recording_url: Optional[str] = None
    conference_length: Optional[float] = None


def parse_maqsam_callback(params: Mapping[str, Any]) -> MaqsamCallbackPayload:
    """Parse a Maqsam CallbackUrl form payload into a typed structure."""
    conf_id = str(params.get("ConferenceId") or params.get("conference_id") or "").strip()
    if not conf_id:
        raise ValueError("Missing required ConferenceId in Maqsam callback")

    raw_event = str(params.get("Event") or params.get("event") or "").strip()
    raw_from = str(params.get("FromState") or params.get("from_state") or "").strip()
    raw_to = str(params.get("ToState") or params.get("to_state") or "").strip()

    norm_from = normalize_token(raw_from)
    norm_to = normalize_token(raw_to)

    fp_reason = str(params.get("FirstPartyUnreachableReason") or "").strip() or None
    sp_reason = str(params.get("SecondPartyUnreachableReason") or "").strip() or None
    rec_url = str(params.get("RecordingUrl") or "").strip() or None

    return MaqsamCallbackPayload(
        conference_id=conf_id,
        event=normalize_token(raw_event),
        from_state=_STATE_MAP.get(norm_from),
        to_state=_STATE_MAP.get(norm_to),
        raw_from_state=raw_from,
        raw_to_state=raw_to,
        first_party_connected=_parse_bool(params.get("FirstPartyConnected")),
        second_party_connected=_parse_bool(params.get("SecondPartyConnected")),
        first_party_trials=_parse_int(params.get("FirstPartyTrials"), 0),
        second_party_trials=_parse_int(params.get("SecondPartyTrials"), 0),
        first_party_unreachable_reason=fp_reason,
        second_party_unreachable_reason=sp_reason,
        recording_url=rec_url,
        conference_length=_parse_float(params.get("ConferenceLength")),
    )


def parse_conference_id(body: str) -> str:
    """Extract ConferenceId from Maqsam's HTTP 200 response body.

    Documented as a plain string <= 255 bytes; also tolerates JSON wrappers
    defensively in case an account/cluster returns JSON.
    """
    raw = (body or "").strip()
    if not raw:
        raise ProviderError("Maqsam returned an empty ConferenceId response body")

    candidate = raw
    if raw.startswith("{"):
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            for key in ("ConferenceId", "conference_id", "conferenceId", "id"):
                val = parsed.get(key)
                if isinstance(val, str) and val.strip():
                    candidate = val.strip()
                    break
            else:
                res = parsed.get("result")
                if isinstance(res, dict):
                    for key in ("ConferenceId", "conference_id", "id"):
                        val = res.get(key)
                        if isinstance(val, str) and val.strip():
                            candidate = val.strip()
                            break
                elif isinstance(res, str) and res.strip():
                    candidate = res.strip()
    elif raw.startswith('"') and raw.endswith('"'):
        try:
            unquoted = json.loads(raw)
            if isinstance(unquoted, str):
                candidate = unquoted.strip()
        except ValueError:
            pass

    if not candidate or len(candidate.encode("utf-8")) > 255:
        raise ProviderError(
            f"Invalid ConferenceId from Maqsam (len={len(candidate.encode('utf-8'))} bytes)",
            response_body=raw[:300],
        )
    return candidate


class MaqsamConferenceProvider(ConferenceProvider):
    """Async client for Maqsam's `POST https://api.{base_url}/v1/conferences`."""

    def __init__(
        self,
        *,
        base_url: str,
        access_key_id: str,
        access_secret: str,
        timeout_seconds: float = 20.0,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        cleaned = (base_url or "").strip().strip("/")
        # Tolerate someone passing "https://api.mq.maqsam.com" or "mq.maqsam.com"
        if cleaned.startswith("https://"):
            cleaned = cleaned[len("https://") :]
        elif cleaned.startswith("http://"):
            cleaned = cleaned[len("http://") :]
        if cleaned.startswith("api."):
            cleaned = cleaned[len("api.") :]
        self._base_url = cleaned
        self._access_key_id = (access_key_id or "").strip()
        self._access_secret = (access_secret or "").strip()
        self._timeout = timeout_seconds
        self._injected_client = http_client

    @property
    def name(self) -> str:
        return "maqsam"

    @property
    def is_configured(self) -> bool:
        return bool(self._base_url and self._access_key_id and self._access_secret)

    @property
    def endpoint_url(self) -> str:
        return f"https://api.{self._base_url}/v1/conferences"

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider=self.name,
            # Design doc §1: must be confirmed via a live audio test before production use.
            mix_minus_verified=None,
            supports_metadata=False,
            supports_third_party_join=False,
            supports_participant_mute=False,
            supports_participant_remove=False,
            supports_hangup=False,
            supports_confirm_prompt=True,
            confirm_digit="1",
            notes=(
                "Maqsam v1/conferences bridges FirstParty and SecondParty with optional press-1 "
                "confirmation (ConfirmUrl). Does not expose per-leg metadata, mid-call 3rd-party "
                "join, or participant mute/unmute APIs; requires DID pool correlation."
            ),
        )

    def build_form_payload(self, params: ProviderCreateParams) -> dict[str, str]:
        """Validate and construct the exact application/x-www-form-urlencoded payload.

        Mirrors every documented 400 validation rule from Maqsam so invalid requests
        fail fast locally with a clear message.
        """
        first = to_maqsam_number(params.first_party)
        second = to_maqsam_number(params.second_party)
        if not first:
            raise ValueError("FirstParty must contain a valid international phone number")
        if not second:
            raise ValueError("SecondParty must contain a valid international phone number")

        payload: dict[str, str] = {
            "FirstParty": first,
            "SecondParty": second,
        }

        if params.first_party_max_trials is not None:
            if not (0 <= params.first_party_max_trials <= 10):
                raise ValueError("FirstPartyMaxTrials must be between 0 and 10")
            payload["FirstPartyMaxTrials"] = str(params.first_party_max_trials)

        if params.first_party_retry_delay is not None:
            if not (0 <= params.first_party_retry_delay <= 600):
                raise ValueError("FirstPartyRetryDelay must be between 0 and 600 seconds")
            payload["FirstPartyRetryDelay"] = str(params.first_party_retry_delay)

        if params.second_party_max_trials is not None:
            if not (0 <= params.second_party_max_trials <= 10):
                raise ValueError("SecondPartyMaxTrials must be between 0 and 10")
            payload["SecondPartyMaxTrials"] = str(params.second_party_max_trials)

        if params.second_party_retry_delay is not None:
            if not (0 <= params.second_party_retry_delay <= 600):
                raise ValueError("SecondPartyRetryDelay must be between 0 and 600 seconds")
            payload["SecondPartyRetryDelay"] = str(params.second_party_retry_delay)

        effective_timeout = DEFAULT_MAQSAM_TIMEOUT
        if params.timeout_seconds is not None:
            if not (1 <= params.timeout_seconds <= 21600):
                raise ValueError("Timeout must be between 1 and 21600 seconds")
            effective_timeout = params.timeout_seconds
            payload["Timeout"] = str(params.timeout_seconds)

        # AnnouncementTime and AnnouncementUrl must be paired, and AnnouncementTime < Timeout.
        if (params.announcement_time is None) != (not params.announcement_url):
            raise ValueError("AnnouncementTime and AnnouncementUrl must be provided together")
        if params.announcement_time is not None and params.announcement_url:
            if params.announcement_time <= 0 or params.announcement_time >= effective_timeout:
                raise ValueError(
                    f"AnnouncementTime ({params.announcement_time}) must be > 0 and < Timeout ({effective_timeout})"
                )
            payload["AnnouncementTime"] = str(params.announcement_time)
            payload["AnnouncementUrl"] = _validate_http_url("AnnouncementUrl", params.announcement_url)

        for field_name, value in (
            ("CallbackUrl", params.callback_url),
            ("TuneUrl", params.tune_url),
            ("ApologyUrl", params.apology_url),
            ("ConfirmUrl", params.confirm_url),
            ("TimeoutUrl", params.timeout_url),
        ):
            if value:
                payload[field_name] = _validate_http_url(field_name, value)

        return payload

    async def create_conference(self, params: ProviderCreateParams) -> ProviderCreateResult:
        if not self.is_configured:
            raise ProviderError(
                "Maqsam credentials not configured (MAQSAM_BASE_URL / MAQSAM_ACCESS_KEY_ID / MAQSAM_ACCESS_SECRET)",
                status_code=503,
            )

        form_data = self.build_form_payload(params)
        auth = (self._access_key_id, self._access_secret)

        if self._injected_client is not None:
            response = await self._injected_client.post(self.endpoint_url, data=form_data, auth=auth)
        else:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                response = await client.post(self.endpoint_url, data=form_data, auth=auth)

        if not response.is_success:
            logger.error(
                "[maqsam] POST /v1/conferences failed: status=%d body=%s",
                response.status_code,
                response.text[:500],
            )
            raise ProviderError(
                f"Maqsam Conferencing API returned HTTP {response.status_code}",
                status_code=response.status_code,
                response_body=response.text[:500],
            )

        provider_conf_id = parse_conference_id(response.text)
        logger.info(
            "[maqsam] Conference started: provider_id=%s first=%s second=%s confirm=%s",
            provider_conf_id,
            form_data["FirstParty"],
            form_data["SecondParty"],
            bool(form_data.get("ConfirmUrl")),
        )
        return ProviderCreateResult(
            provider_conference_id=provider_conf_id,
            leg_a_id="first-party",
            leg_b_id="second-party",
            initial_connected=False,
        )
