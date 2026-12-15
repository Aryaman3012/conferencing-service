"""Conference lifecycle orchestration: correlation, callbacks, leg-C handoff, fallback, and reaping."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
import uuid
from datetime import datetime
from typing import Any, Callable, Coroutine, Mapping, Optional

import httpx

from .config import Settings
from .models import (
    TERMINAL_STATUSES,
    AddParticipantRequest,
    ConferenceRecord,
    ConferenceStatus,
    CorrelationLookupResponse,
    CreateConferenceRequest,
    HandoffRequest,
    LatencyMetrics,
    ParticipantLeg,
    ParticipantRole,
    TimelineEntry,
    UaeLeadTriggerRequest,
    utc_now_iso,
)
from .providers import (
    CapabilityNotSupportedError,
    ConferenceProvider,
    ProviderCreateParams,
    ProviderError,
    parse_maqsam_callback,
)
from .providers.maqsam import (
    EVENT_FIRST_PARTY_CONFIRMED,
    EVENT_FIRST_PARTY_CONNECTED,
    EVENT_FIRST_PARTY_HANGUP,
    EVENT_FIRST_PARTY_NOT_CONFIRMED,
    EVENT_FIRST_PARTY_UNREACHABLE,
    EVENT_SECOND_PARTY_CONNECTED,
    EVENT_SECOND_PARTY_HANGUP,
    EVENT_SECOND_PARTY_UNREACHABLE,
)
from .routing import RoutingDecision, UaeLeadRouter, normalize_uae_lead_phone
from .slack import post_slack_thread_reply
from .store import ConferenceStore, DidPoolExhaustedError, DidPoolManager

logger = logging.getLogger("conferencing.service")

WebhookSender = Callable[[str, dict[str, Any]], Coroutine[Any, Any, bool]]
SlackReplySender = Callable[[str, str, str], Coroutine[Any, Any, bool]]


class ConferenceNotFoundError(KeyError):
    """Raised when a conference_id or leg_id cannot be found."""


class InvalidConferenceStateError(RuntimeError):
    """Raised when an action is invalid for the conference's current state."""


async def default_webhook_sender(url: str, payload: dict[str, Any]) -> bool:
    """Deliver outbound conference status webhooks with bounded exponential backoff."""
    delays = (0.0, 0.5, 1.5)
    for attempt, delay in enumerate(delays, start=1):
        if delay:
            await asyncio.sleep(delay)
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(url, json=payload)
            if 200 <= resp.status_code < 300:
                return True
            logger.warning(
                "[webhook] Delivery attempt %d/%d to %s failed: HTTP %d",
                attempt,
                len(delays),
                url,
                resp.status_code,
            )
        except Exception as exc:
            logger.warning(
                "[webhook] Delivery attempt %d/%d to %s raised %s",
                attempt,
                len(delays),
                url,
                exc,
            )
    return False


class ConferenceService:
    """Coordinates providers, correlation (metadata vs DID pool), callbacks, and 3-party legs."""

    def __init__(
        self,
        *,
        settings: Settings,
        store: ConferenceStore,
        did_pool: DidPoolManager,
        providers: dict[str, ConferenceProvider],
        webhook_sender: Optional[WebhookSender] = None,
        uae_lead_router: Optional[UaeLeadRouter] = None,
        slack_reply_sender: Optional[SlackReplySender] = None,
    ) -> None:
        self._settings = settings
        self._store = store
        self._did_pool = did_pool
        self._providers = dict(providers)
        self._webhook_sender: WebhookSender = webhook_sender or default_webhook_sender
        self._uae_lead_router = uae_lead_router or UaeLeadRouter(
            india_agent_phone=settings.uae_lead_india_agent_phone,
            uae_agent_phone=settings.uae_lead_uae_agent_phone,
            india_agent_label=settings.uae_lead_india_agent_label,
            uae_agent_label=settings.uae_lead_uae_agent_label,
            timezone_name=settings.uae_lead_timezone,
            off_hours_policy=settings.uae_lead_off_hours_policy,
        )
        self._slack_reply_sender = slack_reply_sender
        # Monotonic timestamps keyed by conference_id for accurate intra-call latency metrics.
        self._mono_marks: dict[str, dict[str, float]] = {}

    def get_provider(self, name: Optional[str] = None) -> ConferenceProvider:
        key = (name or self._settings.default_provider).strip().lower()
        provider = self._providers.get(key)
        if not provider:
            raise ValueError(f"Unknown conferencing provider {key!r}; available: {sorted(self._providers)}")
        return provider

    def list_capabilities(self) -> list[dict[str, Any]]:
        return [p.capabilities().model_dump() for p in self._providers.values()]

    def build_maqsam_callback_url(self) -> Optional[str]:
        base = self._settings.effective_public_url
        if not base:
            return None
        url = f"{base}/v1/webhooks/maqsam/conference"
        secret = self._settings.effective_webhook_secret
        if secret:
            url = f"{url}?secret={secret}"
        return url

    # ── Create Conference ────────────────────────────────────────────────────

    async def create_conference(
        self,
        req: CreateConferenceRequest,
        *,
        parent_conference_id: Optional[str] = None,
        fallback_index: int = 0,
    ) -> ConferenceRecord:
        provider = self.get_provider(req.provider)
        caps = provider.capabilities()

        requested_mode = req.correlation_mode or self._settings.correlation_mode
        if requested_mode == "auto":
            resolved_mode = "metadata" if caps.supports_metadata else "did_pool"
        else:
            resolved_mode = requested_mode

        if resolved_mode == "metadata" and not caps.supports_metadata:
            raise CapabilityNotSupportedError(
                f"Provider {provider.name!r} does not support attaching metadata to leg A; "
                "use correlation_mode='did_pool' or 'auto'."
            )

        conference_id = f"conf_{uuid.uuid4().hex[:16]}"
        leased_did: Optional[str] = None

        if resolved_mode == "direct":
            agent_did = (req.agent_did or "").strip()
            if not agent_did:
                raise ValueError("agent_did is required in direct correlation mode")
        elif resolved_mode == "metadata":
            agent_did = (req.agent_did or "").strip()
            if not agent_did:
                candidates = self._did_pool.candidates_for_agent(req.agent_id)
                agent_did = candidates[0] if candidates else ""
            if not agent_did:
                raise ValueError(
                    "agent_did is required in metadata correlation mode (or configure a default DID in DID_POOL_NUMBERS)"
                )
        else:
            # DID pool correlation: atomically reserve a distinct DID BEFORE dialing the provider.
            lease = await self._did_pool.reserve(
                conference_id=conference_id,
                agent_id=req.agent_id,
                lead_phone=req.lead_phone,
                variables=req.variables,
                custom_args=req.custom_args,
                preferred_did=req.agent_did,
                ttl_seconds=self._settings.did_lease_ttl_seconds,
            )
            agent_did = lease.did
            leased_did = lease.did

        leg_a_metadata: dict[str, Any] = {}
        if resolved_mode == "metadata":
            leg_a_metadata = {
                "conference_id": conference_id,
                "agent_id": req.agent_id,
                "lead_phone": req.lead_phone,
                "variables": dict(req.variables),
                "custom_args": dict(req.custom_args),
                "pacer_lead_target_ms": self._settings.conference_pacer_lead_ms,
            }

        callback_url = self.build_maqsam_callback_url() if provider.name == "maqsam" else None

        confirm_url = req.confirm_url or self._settings.maqsam_default_confirm_url or None
        tune_url = req.tune_url or self._settings.maqsam_default_tune_url or None
        apology_url = req.apology_url or self._settings.maqsam_default_apology_url or None
        timeout_url = req.timeout_url or self._settings.maqsam_default_timeout_url or None
        timeout_seconds = (
            req.timeout_seconds
            if req.timeout_seconds is not None
            else (self._settings.maqsam_default_conference_timeout if provider.name == "maqsam" else None)
        )
        fp_max_trials = (
            req.first_party_max_trials
            if req.first_party_max_trials is not None
            else (self._settings.maqsam_default_max_trials if provider.name == "maqsam" else None)
        )
        fp_retry_delay = (
            req.first_party_retry_delay
            if req.first_party_retry_delay is not None
            else (self._settings.maqsam_default_retry_delay if provider.name == "maqsam" else None)
        )
        sp_max_trials = (
            req.second_party_max_trials
            if req.second_party_max_trials is not None
            else (self._settings.maqsam_default_max_trials if provider.name == "maqsam" else None)
        )
        sp_retry_delay = (
            req.second_party_retry_delay
            if req.second_party_retry_delay is not None
            else (self._settings.maqsam_default_retry_delay if provider.name == "maqsam" else None)
        )

        params = ProviderCreateParams(
            conference_id=conference_id,
            first_party=agent_did,
            second_party=req.lead_phone,
            callback_url=callback_url,
            confirm_url=confirm_url,
            tune_url=tune_url,
            apology_url=apology_url,
            timeout_seconds=timeout_seconds,
            timeout_url=timeout_url,
            announcement_time=req.announcement_time,
            announcement_url=req.announcement_url,
            first_party_max_trials=fp_max_trials,
            first_party_retry_delay=fp_retry_delay,
            second_party_max_trials=sp_max_trials,
            second_party_retry_delay=sp_retry_delay,
            leg_a_metadata=leg_a_metadata,
        )

        dial_started = time.monotonic()
        try:
            prov_result = await provider.create_conference(params)
        except Exception:
            if leased_did:
                await self._did_pool.release(leased_did, conference_id=conference_id)
            raise

        now_iso = utc_now_iso()
        initial_status = (
            ConferenceStatus.IN_CONFERENCE if prov_result.initial_connected else ConferenceStatus.INITIALIZED
        )
        legs = [
            ParticipantLeg(
                leg_id=prov_result.leg_a_id,
                role=ParticipantRole.AGENT,
                phone=agent_did,
                connected=prov_result.initial_connected,
                ever_connected=prov_result.initial_connected,
                joined_at=now_iso if prov_result.initial_connected else None,
            ),
            ParticipantLeg(
                leg_id=prov_result.leg_b_id,
                role=ParticipantRole.LEAD,
                phone=req.lead_phone,
                connected=prov_result.initial_connected,
                ever_connected=prov_result.initial_connected,
                joined_at=now_iso if prov_result.initial_connected else None,
            ),
        ]

        record = ConferenceRecord(
            conference_id=conference_id,
            provider=provider.name,
            provider_conference_id=prov_result.provider_conference_id,
            agent_id=req.agent_id,
            agent_did=agent_did,
            lead_phone=req.lead_phone,
            correlation_mode=resolved_mode,
            status=initial_status,
            legs=legs,
            variables=dict(req.variables),
            custom_args=dict(req.custom_args),
            webhook_url=req.webhook_url,
            confirm_url=confirm_url,
            tune_url=tune_url,
            apology_url=apology_url,
            timeout_seconds=timeout_seconds,
            fallback_agents=list(req.fallback_agents),
            fallback_index=fallback_index,
            parent_conference_id=parent_conference_id,
            metrics=LatencyMetrics(pacer_lead_target_ms=self._settings.conference_pacer_lead_ms),
            timeline=[
                TimelineEntry(
                    at=now_iso,
                    event="created",
                    to_state=initial_status.value,
                    detail={
                        "provider": provider.name,
                        "provider_conference_id": prov_result.provider_conference_id,
                        "correlation_mode": resolved_mode,
                    },
                )
            ],
            created_at=now_iso,
            updated_at=now_iso,
        )
        self._mono_marks[conference_id] = {"dial": dial_started}
        await self._store.save(record)
        return record

    # ── Read & Correlation Lookup ────────────────────────────────────────────

    async def get_conference(self, conference_id: str) -> ConferenceRecord:
        rec = await self._store.get(conference_id)
        if not rec:
            raise ConferenceNotFoundError(f"Conference {conference_id!r} not found")
        return rec

    async def list_conferences(
        self,
        *,
        status: Optional[ConferenceStatus] = None,
        agent_id: Optional[str] = None,
        lead_phone: Optional[str] = None,
    ) -> list[ConferenceRecord]:
        return await self._store.list_conferences(status=status, agent_id=agent_id, lead_phone=lead_phone)

    async def lookup_by_did(self, did: str) -> CorrelationLookupResponse:
        lease = await self._did_pool.lookup_by_did(did)
        if not lease:
            return CorrelationLookupResponse(found=False, did=did)
        return CorrelationLookupResponse(
            found=True,
            did=lease.did,
            conference_id=lease.conference_id,
            agent_id=lease.agent_id,
            lead_phone=lease.lead_phone,
            variables=lease.variables,
            custom_args=lease.custom_args,
            leased_at=lease.leased_at,
        )

    # ── Maqsam Callback State Machine ────────────────────────────────────────

    async def handle_maqsam_callback(self, raw_params: Mapping[str, Any]) -> dict[str, Any]:
        payload = parse_maqsam_callback(raw_params)
        record = await self._store.get_by_provider_id(payload.conference_id)
        if not record:
            logger.warning(
                "[maqsam] Callback for unknown ConferenceId=%s event=%s — ignoring",
                payload.conference_id,
                payload.event,
            )
            return {"ok": True, "matched": False}

        is_terminal = payload.to_state in TERMINAL_STATUSES
        if is_terminal:
            dedupe_key = f"terminal:{payload.to_state.value if payload.to_state else payload.raw_to_state}"
            if not await self._store.try_claim_event(record.conference_id, dedupe_key):
                logger.info(
                    "[maqsam] Duplicate terminal callback %s for %s — skipping",
                    dedupe_key,
                    record.conference_id,
                )
                return {"ok": True, "matched": True, "duplicate": True}

        now_iso = utc_now_iso()
        now_mono = time.monotonic()
        marks = self._mono_marks.setdefault(record.conference_id, {})

        prev_status = record.status
        if payload.to_state is not None:
            record.status = payload.to_state

        leg_a = record.get_leg_by_role(ParticipantRole.AGENT) or (record.legs[0] if record.legs else None)
        leg_b = record.get_leg_by_role(ParticipantRole.LEAD) or (record.legs[1] if len(record.legs) > 1 else None)

        if leg_a:
            leg_a.ever_connected = leg_a.ever_connected or payload.first_party_connected
            leg_a.trials = max(leg_a.trials, payload.first_party_trials)
            if payload.first_party_unreachable_reason:
                leg_a.unreachable_reason = payload.first_party_unreachable_reason
            if payload.event == EVENT_FIRST_PARTY_CONNECTED:
                leg_a.connected = True
                leg_a.joined_at = leg_a.joined_at or now_iso
                marks.setdefault("leg_a_connected", now_mono)
                if "dial" in marks:
                    record.metrics.dial_to_leg_a_connect_ms = round((now_mono - marks["dial"]) * 1000.0, 1)
            elif payload.event == EVENT_FIRST_PARTY_HANGUP:
                leg_a.connected = False
                leg_a.left_at = leg_a.left_at or now_iso

        if payload.event == EVENT_FIRST_PARTY_CONFIRMED:
            marks.setdefault("confirmed", now_mono)
            if "leg_a_connected" in marks:
                record.metrics.leg_a_connect_to_confirm_ms = round(
                    (now_mono - marks["leg_a_connected"]) * 1000.0, 1
                )

        if leg_b:
            leg_b.ever_connected = leg_b.ever_connected or payload.second_party_connected
            leg_b.trials = max(leg_b.trials, payload.second_party_trials)
            if payload.second_party_unreachable_reason:
                leg_b.unreachable_reason = payload.second_party_unreachable_reason
            if payload.event == EVENT_SECOND_PARTY_CONNECTED:
                leg_b.connected = True
                leg_b.joined_at = leg_b.joined_at or now_iso
                marks.setdefault("leg_b_connected", now_mono)
                if "confirmed" in marks:
                    record.metrics.confirm_to_leg_b_connect_ms = round(
                        (now_mono - marks["confirmed"]) * 1000.0, 1
                    )
                if "dial" in marks:
                    record.metrics.dial_to_in_conference_ms = round((now_mono - marks["dial"]) * 1000.0, 1)
            elif payload.event == EVENT_SECOND_PARTY_HANGUP:
                leg_b.connected = False
                leg_b.left_at = leg_b.left_at or now_iso

        if payload.recording_url:
            record.recording_url = payload.recording_url
        if payload.conference_length is not None:
            record.conference_length_seconds = payload.conference_length

        record.timeline.append(
            TimelineEntry(
                at=now_iso,
                event=payload.event or "callback",
                from_state=payload.from_state.value if payload.from_state else (payload.raw_from_state or prev_status.value),
                to_state=record.status.value,
                detail={
                    "first_party_connected": payload.first_party_connected,
                    "second_party_connected": payload.second_party_connected,
                    "first_party_trials": payload.first_party_trials,
                    "second_party_trials": payload.second_party_trials,
                    "first_party_unreachable_reason": payload.first_party_unreachable_reason,
                    "second_party_unreachable_reason": payload.second_party_unreachable_reason,
                    "recording_url": payload.recording_url,
                    "conference_length": payload.conference_length,
                },
            )
        )
        record.updated_at = now_iso

        if is_terminal:
            record.ended_at = now_iso
            for leg in record.legs:
                leg.connected = False
                leg.left_at = leg.left_at or now_iso
            if record.correlation_mode == "did_pool":
                await self._did_pool.release(record.agent_did, conference_id=record.conference_id)
            self._mono_marks.pop(record.conference_id, None)

        # Fallback rule:
        #   - If FirstParty (agent #1) did NOT pick up (first-party-unreachable or terminal with
        #     FirstPartyConnected=false) OR declined ConfirmUrl (first-party-not-confirmed),
        #     call the next fallback agent.
        #   - If ANY agent picked up and SecondParty (lead) did NOT pick up (second-party-unreachable
        #     or terminal with FirstPartyConnected=true), STOP — do NOT call any other agent.
        first_party_failed_to_answer = (
            payload.event in (EVENT_FIRST_PARTY_NOT_CONFIRMED, EVENT_FIRST_PARTY_UNREACHABLE)
            or (is_terminal and not payload.first_party_connected)
        )
        lead_only_unreachable = (
            payload.event == EVENT_SECOND_PARTY_UNREACHABLE
            or (payload.first_party_connected and payload.event != EVENT_FIRST_PARTY_NOT_CONFIRMED)
        )
        should_fallback = (
            first_party_failed_to_answer
            and not lead_only_unreachable
            and not record.fallback_conference_id
            and record.fallback_index < len(record.fallback_agents)
        )

        fallback_triggered_id: Optional[str] = None
        if should_fallback:
            # Release current DID before spinning up fallback so the pool can reuse it if needed.
            if record.correlation_mode == "did_pool":
                await self._did_pool.release(record.agent_did, conference_id=record.conference_id)
            next_agent_phone = record.fallback_agents[record.fallback_index]
            try:
                next_conf = await self.create_conference(
                    CreateConferenceRequest(
                        agent_id=record.agent_id,
                        lead_phone=record.lead_phone,
                        agent_did=next_agent_phone,
                        provider=record.provider,  # type: ignore[arg-type]
                        correlation_mode=record.correlation_mode,
                        variables=record.variables,
                        custom_args=record.custom_args,
                        webhook_url=record.webhook_url,
                        confirm_url=record.confirm_url,
                        tune_url=record.tune_url,
                        apology_url=record.apology_url,
                        timeout_seconds=record.timeout_seconds,
                        first_party_max_trials=self._settings.uae_lead_first_party_max_trials
                        if record.correlation_mode == "direct"
                        else None,
                        second_party_max_trials=self._settings.uae_lead_second_party_max_trials
                        if record.correlation_mode == "direct"
                        else None,
                        fallback_agents=record.fallback_agents,
                    ),
                    parent_conference_id=record.conference_id,
                    fallback_index=record.fallback_index + 1,
                )
                record.fallback_conference_id = next_conf.conference_id
                fallback_triggered_id = next_conf.conference_id
                record.timeline.append(
                    TimelineEntry(
                        at=utc_now_iso(),
                        event="fallback_triggered",
                        detail={
                            "next_agent_did": next_agent_phone,
                            "fallback_conference_id": next_conf.conference_id,
                            "fallback_index": record.fallback_index + 1,
                        },
                    )
                )
                await self._notify_slack_thread(
                    record,
                    f"Agent {record.agent_did} did not pick up — falling back to {next_agent_phone} "
                    f"(lead {record.lead_phone}, conf `{next_conf.conference_id}`).",
                )
            except (DidPoolExhaustedError, ProviderError, ValueError) as exc:
                logger.warning(
                    "[maqsam] Fallback to %s failed for %s: %s",
                    next_agent_phone,
                    record.conference_id,
                    exc,
                )
                record.timeline.append(
                    TimelineEntry(
                        at=utc_now_iso(),
                        event="fallback_failed",
                        detail={"next_agent_did": next_agent_phone, "error": str(exc)},
                    )
                )
        elif payload.event == EVENT_SECOND_PARTY_UNREACHABLE:
            await self._notify_slack_thread(
                record,
                f"Agent {record.agent_did} picked up, but lead {record.lead_phone} did not answer "
                f"({payload.second_party_unreachable_reason or 'unreachable'}). Stopping — no further calls.",
            )
        elif is_terminal and payload.first_party_connected and payload.second_party_connected:
            dur = f"{record.conference_length_seconds:.0f}s" if record.conference_length_seconds is not None else "done"
            rec_note = f" | Recording: {record.recording_url}" if record.recording_url else ""
            await self._notify_slack_thread(
                record,
                f"Call completed between {record.agent_did} and lead {record.lead_phone} ({dur}).{rec_note}",
            )

        await self._store.save(record)

        if record.webhook_url:
            await self._emit_webhook(record, event=payload.event, extra={
                "first_party_unreachable_reason": payload.first_party_unreachable_reason,
                "second_party_unreachable_reason": payload.second_party_unreachable_reason,
                "fallback_conference_id": record.fallback_conference_id,
            })

        return {
            "ok": True,
            "matched": True,
            "conference_id": record.conference_id,
            "status": record.status.value,
            "fallback_conference_id": fallback_triggered_id,
        }

    # ── 3-Party Controls: Leg C Join, Handoff, Mute, Remove, Hangup ──────────

    async def add_participant(
        self,
        conference_id: str,
        req: AddParticipantRequest,
    ) -> tuple[ConferenceRecord, ParticipantLeg]:
        record = await self._require_active_conference(conference_id)
        provider = self.get_provider(record.provider)

        role = ParticipantRole(req.role)
        muted = req.muted if req.muted is not None else (role == ParticipantRole.SUPERVISOR)

        leg_res = await provider.add_participant(
            record.provider_conference_id or record.conference_id,
            phone=req.phone,
            role=role,
            muted=muted,
            whisper_url=req.whisper_url,
        )

        now_iso = utc_now_iso()
        leg = ParticipantLeg(
            leg_id=leg_res.leg_id,
            role=role,
            phone=req.phone,
            muted=leg_res.muted,
            connected=leg_res.connected,
            ever_connected=leg_res.connected,
            trials=1,
            unreachable_reason=leg_res.unreachable_reason,
            joined_at=now_iso if leg_res.connected else None,
            left_at=None if leg_res.connected else now_iso,
        )
        record.legs.append(leg)
        record.timeline.append(
            TimelineEntry(
                at=now_iso,
                event="participant_joined" if leg.connected else "participant_unreachable",
                detail={
                    "leg_id": leg.leg_id,
                    "role": role.value,
                    "phone": req.phone,
                    "muted": leg.muted,
                    "unreachable_reason": leg.unreachable_reason,
                },
            )
        )
        record.updated_at = now_iso
        await self._store.save(record)

        if record.webhook_url:
            await self._emit_webhook(record, event="participant_joined" if leg.connected else "participant_unreachable", extra={
                "leg": leg.model_dump(),
            })
        return record, leg

    async def handoff_to_human(self, conference_id: str, req: HandoffRequest) -> dict[str, Any]:
        """Join a human specialist as leg C without dropping the lead.

        - If the human fails to answer, leg A (agent) and leg B (lead) remain connected.
        - In `mode="warm"`, leg A stays in the conference so the agent can brief the human,
          then exits via `remove_participant`.
        - In `mode="cold"`, once leg C connects, leg A is removed automatically.
        """
        target = req.resolved_target()
        if not target:
            raise ValueError("target_phone (or data.to_number) is required for handoff")

        record, leg_c = await self.add_participant(
            conference_id,
            AddParticipantRequest(
                phone=target,
                role="human",
                muted=False,
                whisper_url=req.whisper_url,
            ),
        )

        if not leg_c.connected:
            return {
                "handed_off": False,
                "mode": req.mode,
                "reason": req.resolved_reason(),
                "leg_c": leg_c.model_dump(),
                "conference_preserved": True,
                "conference": record.model_dump(),
            }

        agent_removed = False
        if req.mode == "cold":
            agent_leg = record.get_leg_by_role(ParticipantRole.AGENT)
            if agent_leg:
                record = await self.remove_participant(conference_id, agent_leg.leg_id)
                agent_removed = True

        return {
            "handed_off": True,
            "mode": req.mode,
            "reason": req.resolved_reason(),
            "leg_c": leg_c.model_dump(),
            "agent_removed": agent_removed,
            "conference": record.model_dump(),
        }

    async def set_participant_mute(self, conference_id: str, leg_id: str, *, muted: bool) -> ConferenceRecord:
        record = await self._require_active_conference(conference_id)
        leg = record.get_leg(leg_id)
        if not leg or leg.left_at is not None:
            raise ConferenceNotFoundError(f"Active leg {leg_id!r} not found in {conference_id}")

        provider = self.get_provider(record.provider)
        t0 = time.monotonic()
        await provider.set_participant_mute(
            record.provider_conference_id or record.conference_id,
            leg_id=leg_id,
            muted=muted,
        )
        rtt_ms = round((time.monotonic() - t0) * 1000.0, 2)

        leg.muted = muted
        record.metrics.last_mute_control_rtt_ms = rtt_ms
        now_iso = utc_now_iso()
        record.timeline.append(
            TimelineEntry(
                at=now_iso,
                event="participant_muted" if muted else "participant_unmuted",
                detail={"leg_id": leg_id, "role": leg.role.value, "control_rtt_ms": rtt_ms},
            )
        )
        record.updated_at = now_iso
        await self._store.save(record)
        return record

    async def remove_participant(self, conference_id: str, leg_id: str) -> ConferenceRecord:
        record = await self._require_active_conference(conference_id)
        leg = record.get_leg(leg_id)
        if not leg or leg.left_at is not None:
            raise ConferenceNotFoundError(f"Active leg {leg_id!r} not found in {conference_id}")

        provider = self.get_provider(record.provider)
        await provider.remove_participant(
            record.provider_conference_id or record.conference_id,
            leg_id=leg_id,
        )

        now_iso = utc_now_iso()
        leg.connected = False
        leg.left_at = now_iso

        # If leg A (agent) left, release the DID pool lease early so capacity returns immediately.
        if leg.role == ParticipantRole.AGENT and record.correlation_mode == "did_pool":
            await self._did_pool.release(record.agent_did, conference_id=record.conference_id)

        record.timeline.append(
            TimelineEntry(
                at=now_iso,
                event="participant_removed",
                detail={"leg_id": leg_id, "role": leg.role.value},
            )
        )

        # If no participants remain connected, mark the conference terminated.
        if not any(item.connected for item in record.legs):
            record.status = ConferenceStatus.TERMINATED
            record.ended_at = now_iso

        record.updated_at = now_iso
        await self._store.save(record)
        return record

    async def hangup_conference(self, conference_id: str, *, force_release: bool = False) -> ConferenceRecord:
        record = await self.get_conference(conference_id)
        if record.status in TERMINAL_STATUSES:
            return record

        provider = self.get_provider(record.provider)
        try:
            await provider.hangup_conference(record.provider_conference_id or record.conference_id)
        except CapabilityNotSupportedError:
            if not force_release:
                raise

        now_iso = utc_now_iso()
        prev = record.status
        record.status = ConferenceStatus.TERMINATED
        record.ended_at = now_iso
        record.updated_at = now_iso
        for leg in record.legs:
            leg.connected = False
            leg.left_at = leg.left_at or now_iso
        record.timeline.append(
            TimelineEntry(
                at=now_iso,
                event="force_released" if force_release else "hangup",
                from_state=prev.value,
                to_state=record.status.value,
            )
        )
        if record.correlation_mode == "did_pool":
            await self._did_pool.release(record.agent_did, conference_id=record.conference_id)
        self._mono_marks.pop(record.conference_id, None)
        await self._store.save(record)

        if record.webhook_url:
            await self._emit_webhook(record, event="terminated")
        return record

    # ── Abandoned Call Reaper ────────────────────────────────────────────────

    async def reap_abandoned_leases(self, *, now_epoch: Optional[float] = None) -> int:
        """Sweep expired DID leases and mark orphaned conferences failed."""
        expired = await self._did_pool.reap_expired(now_epoch=now_epoch)
        swept = 0
        for lease in expired:
            rec = await self._store.get(lease.conference_id)
            if not rec or rec.status in TERMINAL_STATUSES:
                continue
            now_iso = utc_now_iso()
            prev = rec.status
            rec.status = ConferenceStatus.FAILED
            rec.ended_at = now_iso
            rec.updated_at = now_iso
            for leg in rec.legs:
                leg.connected = False
                leg.left_at = leg.left_at or now_iso
            rec.timeline.append(
                TimelineEntry(
                    at=now_iso,
                    event="lease_expired_abandoned",
                    from_state=prev.value,
                    to_state=rec.status.value,
                    detail={"did": lease.did},
                )
            )
            self._mono_marks.pop(rec.conference_id, None)
            await self._store.save(rec)
            swept += 1
            if rec.webhook_url:
                await self._emit_webhook(rec, event="lease_expired_abandoned")
        return swept

    # ── Helpers ──────────────────────────────────────────────────────────────

    async def _require_active_conference(self, conference_id: str) -> ConferenceRecord:
        record = await self.get_conference(conference_id)
        if record.status in TERMINAL_STATUSES:
            raise InvalidConferenceStateError(
                f"Conference {conference_id!r} is already {record.status.value}"
            )
        return record

    async def _emit_webhook(
        self,
        record: ConferenceRecord,
        *,
        event: str,
        extra: Optional[dict[str, Any]] = None,
    ) -> None:
        if not record.webhook_url:
            return
        body: dict[str, Any] = {
            "event": f"conference.{event}",
            "conference_id": record.conference_id,
            "provider": record.provider,
            "provider_conference_id": record.provider_conference_id,
            "agent_id": record.agent_id,
            "agent_did": record.agent_did,
            "lead_phone": record.lead_phone,
            "status": record.status.value,
            "recording_url": record.recording_url,
            "conference_length_seconds": record.conference_length_seconds,
            "variables": record.variables,
            "custom_args": record.custom_args,
            "timestamp": utc_now_iso(),
        }
        if extra:
            body.update({k: v for k, v in extra.items() if v is not None})
        with contextlib.suppress(Exception):
            await self._webhook_sender(record.webhook_url, body)

    # ── UAE Meta Leads Time-Window Routing ───────────────────────────────────

    def preview_uae_lead_routing(self, *, now: Optional[datetime] = None) -> RoutingDecision:
        return self._uae_lead_router.select_agents(now=now)

    async def trigger_uae_meta_lead(
        self,
        req: UaeLeadTriggerRequest,
        *,
        dedupe_key: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        """Route an incoming UAE Meta lead using IST time windows and trigger Maqsam conference."""
        raw_phone = (req.phone or "").strip()
        if not raw_phone and req.whatsappLink:
            m = re.search(r"wa\.me/(\d{8,15})", req.whatsappLink, re.IGNORECASE)
            if m:
                raw_phone = f"+{m.group(1)}"
        lead_phone = normalize_uae_lead_phone(raw_phone)
        if not lead_phone:
            raise ValueError("Lead payload must contain a valid phone number or whatsappLink")

        eval_dt = now
        if eval_dt is None and req.at_iso:
            eval_dt = datetime.fromisoformat(req.at_iso)

        decision = self._uae_lead_router.select_agents(now=eval_dt)
        if not decision.should_call and not req.force_outside_hours:
            return {
                "triggered": False,
                "reason": decision.reason or "outside_calling_hours",
                "window": decision.window,
                "local_time_ist": decision.local_time_iso,
                "lead_phone": lead_phone,
            }
        if not decision.should_call and req.force_outside_hours:
            # Explicitly forced outside hours: fall back to UAE-first ordering
            forced_router = UaeLeadRouter(
                india_agent_phone=self._settings.uae_lead_india_agent_phone,
                uae_agent_phone=self._settings.uae_lead_uae_agent_phone,
                india_agent_label=self._settings.uae_lead_india_agent_label,
                uae_agent_label=self._settings.uae_lead_uae_agent_label,
                timezone_name=self._settings.uae_lead_timezone,
                off_hours_policy="uae_first",
            )
            decision = forced_router.select_agents(now=eval_dt)

        assert decision.primary is not None

        claim_key = (dedupe_key or req.lead_id or f"phone:{lead_phone}").strip()
        ttl = max(1, int(self._settings.uae_lead_dedupe_ttl_seconds))
        if not await self._store.try_claim_event("uae_lead", claim_key, ttl_seconds=ttl):
            return {
                "triggered": False,
                "duplicate": True,
                "reason": "duplicate_lead",
                "lead_phone": lead_phone,
                "window": decision.window,
                "local_time_ist": decision.local_time_iso,
            }

        custom_args: dict[str, Any] = {
            "source": req.source or "uae-meta-leads",
            "ad_variant": req.ad_variant,
            "routing_window": decision.window,
            "primary_agent_label": decision.primary.label,
            "fallback_agent_label": decision.fallback.label if decision.fallback else None,
        }
        if req.slack_channel:
            custom_args["slack_channel"] = req.slack_channel
        if req.slack_thread_ts:
            custom_args["slack_thread_ts"] = req.slack_thread_ts

        variables: dict[str, Any] = {
            "lead_id": req.lead_id or "",
            "name": req.name,
            "clinic": req.clinic,
            "city": req.city or req.emirate,
            "notes": req.notes,
        }

        conf = await self.create_conference(
            CreateConferenceRequest(
                agent_id=f"uae-meta-leads:{decision.primary.label}",
                agent_did=decision.primary.phone,
                lead_phone=lead_phone,
                provider=req.provider,
                correlation_mode="direct",
                variables=variables,
                custom_args=custom_args,
                webhook_url=req.webhook_url,
                confirm_url=req.confirm_url,
                first_party_max_trials=self._settings.uae_lead_first_party_max_trials,
                second_party_max_trials=self._settings.uae_lead_second_party_max_trials,
                fallback_agents=decision.fallback_phones,
            )
        )

        fallback_desc = f" (fallback: {decision.fallback.label} {decision.fallback.phone})" if decision.fallback else ""
        await self._notify_slack_thread(
            conf,
            f"Dialing {decision.primary.label} ({decision.primary.phone}) -> lead {lead_phone}"
            f"{fallback_desc} | window=`{decision.window}` | conf=`{conf.conference_id}`",
        )

        return {
            "triggered": True,
            "window": decision.window,
            "local_time_ist": decision.local_time_iso,
            "primary_agent": {"label": decision.primary.label, "phone": decision.primary.phone},
            "fallback_agent": (
                {"label": decision.fallback.label, "phone": decision.fallback.phone}
                if decision.fallback
                else None
            ),
            "conference": conf.model_dump(),
        }

    async def _notify_slack_thread(self, record: ConferenceRecord, text: str) -> None:
        if not self._settings.slack_notify_thread_updates:
            return
        channel = str((record.custom_args or {}).get("slack_channel") or "").strip()
        thread_ts = str((record.custom_args or {}).get("slack_thread_ts") or "").strip()
        if not channel or not thread_ts:
            return
        if self._slack_reply_sender is not None:
            with contextlib.suppress(Exception):
                await self._slack_reply_sender(channel, thread_ts, text)
            return
        if self._settings.slack_bot_token:
            await post_slack_thread_reply(
                bot_token=self._settings.slack_bot_token,
                channel=channel,
                thread_ts=thread_ts,
                text=text,
            )
