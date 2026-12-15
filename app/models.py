"""Domain models, request/response schemas, and provider capability descriptors."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class ParticipantRole(StrEnum):
    AGENT = "agent"           # Leg A: voice agent (or sales agent phone)
    LEAD = "lead"             # Leg B: customer / lead
    HUMAN = "human"           # Leg C: human specialist for handoff / warm transfer
    SUPERVISOR = "supervisor" # Leg C: muted supervisor listen-in


class ConferenceStatus(StrEnum):
    INITIALIZED = "initialized"
    AWAITING_FIRST_PARTY = "awaiting_first_party"
    AWAITING_FIRST_PARTY_CONFIRMATION = "awaiting_first_party_confirmation"
    AWAITING_SECOND_PARTY = "awaiting_second_party"
    IN_CONFERENCE = "in_conference"
    CLOSING = "closing"
    TERMINATED = "terminated"
    FAILED = "failed"


TERMINAL_STATUSES = frozenset({ConferenceStatus.TERMINATED, ConferenceStatus.FAILED})


class ProviderCapabilities(BaseModel):
    """Explicit capability matrix per provider (maps to design doc checklist)."""

    provider: str
    # None = not yet confirmed via live audio test (design doc §1: verify first!).
    mix_minus_verified: Optional[bool] = None
    supports_metadata: bool = False
    supports_third_party_join: bool = False
    supports_participant_mute: bool = False
    supports_participant_remove: bool = False
    supports_hangup: bool = False
    supports_confirm_prompt: bool = False
    confirm_digit: Optional[str] = None
    notes: str = ""


class ParticipantLeg(BaseModel):
    leg_id: str
    role: ParticipantRole
    phone: str
    muted: bool = False
    connected: bool = False
    ever_connected: bool = False
    trials: int = 0
    unreachable_reason: Optional[str] = None
    joined_at: Optional[str] = None
    left_at: Optional[str] = None


class TimelineEntry(BaseModel):
    at: str = Field(default_factory=utc_now_iso)
    event: str
    from_state: Optional[str] = None
    to_state: Optional[str] = None
    detail: dict[str, Any] = Field(default_factory=dict)


class LatencyMetrics(BaseModel):
    dial_to_leg_a_connect_ms: Optional[float] = None
    leg_a_connect_to_confirm_ms: Optional[float] = None
    confirm_to_leg_b_connect_ms: Optional[float] = None
    dial_to_in_conference_ms: Optional[float] = None
    last_mute_control_rtt_ms: Optional[float] = None
    pacer_lead_target_ms: int = 250


class DidLease(BaseModel):
    did: str
    conference_id: str
    agent_id: str
    lead_phone: str
    variables: dict[str, Any] = Field(default_factory=dict)
    custom_args: dict[str, Any] = Field(default_factory=dict)
    leased_at: str = Field(default_factory=utc_now_iso)
    expires_at_epoch: float


class ConferenceRecord(BaseModel):
    conference_id: str
    provider: str
    provider_conference_id: Optional[str] = None
    agent_id: str
    agent_did: str
    lead_phone: str
    correlation_mode: Literal["metadata", "did_pool", "direct"]
    status: ConferenceStatus = ConferenceStatus.INITIALIZED
    legs: list[ParticipantLeg] = Field(default_factory=list)
    variables: dict[str, Any] = Field(default_factory=dict)
    custom_args: dict[str, Any] = Field(default_factory=dict)
    webhook_url: Optional[str] = None
    confirm_url: Optional[str] = None
    tune_url: Optional[str] = None
    apology_url: Optional[str] = None
    timeout_seconds: Optional[int] = None
    fallback_agents: list[str] = Field(default_factory=list)
    fallback_index: int = 0
    parent_conference_id: Optional[str] = None
    fallback_conference_id: Optional[str] = None
    recording_url: Optional[str] = None
    conference_length_seconds: Optional[float] = None
    metrics: LatencyMetrics = Field(default_factory=LatencyMetrics)
    timeline: list[TimelineEntry] = Field(default_factory=list)
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)
    ended_at: Optional[str] = None

    def get_leg(self, leg_id: str) -> Optional[ParticipantLeg]:
        for leg in self.legs:
            if leg.leg_id == leg_id:
                return leg
        return None

    def get_leg_by_role(self, role: ParticipantRole) -> Optional[ParticipantLeg]:
        for leg in self.legs:
            if leg.role == role and leg.left_at is None:
                return leg
        return None


# ── API Request / Response Schemas ──────────────────────────────────────────

class CreateConferenceRequest(BaseModel):
    """Start a new conference bridging leg A (agent DID or phone) and leg B (lead)."""

    agent_id: str = Field(..., min_length=1, description="Voice agent id (or sales team identifier)")
    lead_phone: str = Field(..., min_length=5, description="Lead phone number in E.164 / international format")
    # Optional explicit leg A number. If omitted in did_pool mode, allocated from pool.
    # Required in metadata mode (the single agent DID mapped via phone_number_store.get_by_number()).
    agent_did: Optional[str] = Field(default=None, description="DID mapped to agent, or sales agent phone number")
    provider: Optional[Literal["maqsam", "simulated"]] = None
    correlation_mode: Optional[Literal["auto", "metadata", "did_pool", "direct"]] = None

    variables: dict[str, Any] = Field(default_factory=dict)
    custom_args: dict[str, Any] = Field(default_factory=dict)
    webhook_url: Optional[str] = None

    # Maqsam / provider conference options
    confirm_url: Optional[str] = Field(default=None, description="MP3 URL prompting leg A to press 1")
    tune_url: Optional[str] = Field(default=None, description="MP3 URL looped while leg B rings")
    apology_url: Optional[str] = Field(default=None, description="MP3 URL if leg B fails to connect")
    timeout_seconds: Optional[int] = Field(default=None, ge=1, le=21600)
    timeout_url: Optional[str] = None
    announcement_time: Optional[int] = Field(default=None, ge=1)
    announcement_url: Optional[str] = None
    first_party_max_trials: Optional[int] = Field(default=None, ge=0, le=10)
    first_party_retry_delay: Optional[int] = Field(default=None, ge=0, le=600)
    second_party_max_trials: Optional[int] = Field(default=None, ge=0, le=10)
    second_party_retry_delay: Optional[int] = Field(default=None, ge=0, le=600)

    # Optional fallback list of next agent phones/DIDs to try if leg A does not confirm or is unreachable.
    fallback_agents: list[str] = Field(default_factory=list)


class AddParticipantRequest(BaseModel):
    """Join a 3rd participant (leg C): human specialist or muted supervisor."""

    phone: str = Field(..., min_length=5, description="Participant phone number in E.164 format")
    role: Literal["human", "supervisor"] = "human"
    muted: Optional[bool] = Field(
        default=None,
        description="Defaults to True for supervisor listen-in and False for human handoff",
    )
    whisper_url: Optional[str] = None


class HandoffRequest(BaseModel):
    """Join a human as leg C for warm or cold handoff without dropping the lead.

    Also accepts voice_backend's streaming action webhook envelope fields (`data.to_number` / `data.reason`)
    so `handoff_to_human` / `transfer_call` can target this endpoint directly.
    """

    target_phone: Optional[str] = None
    mode: Literal["warm", "cold"] = "warm"
    reason: str = ""
    whisper_url: Optional[str] = None
    # Compatibility fields when invoked from voice_backend action_webhook.py
    data: Optional[dict[str, Any]] = None

    def resolved_target(self) -> str:
        if self.target_phone:
            return self.target_phone.strip()
        if isinstance(self.data, dict):
            val = self.data.get("normalized_to") or self.data.get("to_number") or ""
            return str(val).strip()
        return ""

    def resolved_reason(self) -> str:
        if self.reason:
            return self.reason
        if isinstance(self.data, dict):
            return str(self.data.get("reason") or "")
        return ""


class MuteRequest(BaseModel):
    muted: bool = True


class CorrelationLookupResponse(BaseModel):
    found: bool
    did: str
    conference_id: Optional[str] = None
    agent_id: Optional[str] = None
    lead_phone: Optional[str] = None
    variables: dict[str, Any] = Field(default_factory=dict)
    custom_args: dict[str, Any] = Field(default_factory=dict)
    leased_at: Optional[str] = None


class UaeLeadTriggerRequest(BaseModel):
    """Incoming UAE Meta lead payload (compatible with clinica-landing/leads-api & Slack Workflow Builder)."""

    phone: Optional[str] = None
    whatsappLink: Optional[str] = None
    lead_id: Optional[str] = None
    name: str = ""
    clinic: str = ""
    city: str = ""
    emirate: str = ""
    notes: str = ""
    source: str = ""
    ad_variant: str = "clinica-uae"
    webhook_url: Optional[str] = None
    confirm_url: Optional[str] = None
    provider: Optional[Literal["maqsam", "simulated"]] = None
    # Optional Slack thread metadata if triggered from a Slack bot/workflow
    slack_channel: Optional[str] = None
    slack_thread_ts: Optional[str] = None
    # Optional ISO timestamp override (mainly for testing/replay) or force outside 09:00-23:00 IST
    at_iso: Optional[str] = None
    force_outside_hours: bool = False
