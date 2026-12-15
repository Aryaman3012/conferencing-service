"""Programmable 3-party simulated conferencing provider.

Implements every capability discussed in docs/conferencing-service-design.md:
  - Per-leg metadata attached to leg A (eliminating DID pool dependency)
  - 3rd participant join (leg C: human handoff, warm transfer, muted supervisor listen-in)
  - Per-participant mute/unmute (for barge-in leg-A muting and supervisor controls)
  - Individual participant removal (agent leaves after warm handover without tearing down B+C)
  - Configurable failure injection (e.g. failing leg C answer to verify handoff safety)

Used for local development, end-to-end tests, and as the reference contract for any
full-featured 3-party provider (Twilio, Plivo, LiveKit SIP, Exotel CCM).
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

from ..models import ParticipantRole, ProviderCapabilities
from .base import (
    ConferenceProvider,
    ProviderCreateParams,
    ProviderCreateResult,
    ProviderError,
    ProviderLegResult,
)


@dataclass
class SimulatedLeg:
    leg_id: str
    role: ParticipantRole
    phone: str
    muted: bool = False
    connected: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class SimulatedConference:
    provider_conference_id: str
    legs: dict[str, SimulatedLeg] = field(default_factory=dict)
    active: bool = True
    confirm_url: Optional[str] = None
    history: list[dict[str, Any]] = field(default_factory=list)


class SimulatedConferenceProvider(ConferenceProvider):
    """In-process programmable 3-party conferencing provider."""

    def __init__(
        self,
        *,
        supports_metadata: bool = True,
        teardown_on_leg_drop: bool = False,
        mute_latency_ms: float = 0.0,
        unreachable_phones: Optional[set[str]] = None,
    ) -> None:
        self._supports_metadata = supports_metadata
        self._teardown_on_leg_drop = teardown_on_leg_drop
        self._mute_latency_ms = mute_latency_ms
        self.unreachable_phones: set[str] = set(unreachable_phones or set())
        self.conferences: dict[str, SimulatedConference] = {}

    @property
    def name(self) -> str:
        return "simulated"

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider=self.name,
            mix_minus_verified=True,
            supports_metadata=self._supports_metadata,
            supports_third_party_join=True,
            supports_participant_mute=True,
            supports_participant_remove=True,
            supports_hangup=True,
            supports_confirm_prompt=True,
            confirm_digit="1",
            notes=(
                "In-process programmable 3-party conference provider supporting metadata correlation, "
                "leg C join (warm transfer / supervisor listen-in), and per-leg mute/unmute."
            ),
        )

    async def create_conference(self, params: ProviderCreateParams) -> ProviderCreateResult:
        if params.first_party in self.unreachable_phones:
            raise ProviderError(f"Simulated leg A unreachable: {params.first_party}", status_code=502)

        prov_id = f"sim-{uuid.uuid4().hex[:12]}"
        leg_a = SimulatedLeg(
            leg_id="leg-a",
            role=ParticipantRole.AGENT,
            phone=params.first_party,
            connected=True,
            metadata=dict(params.leg_a_metadata) if self._supports_metadata else {},
        )
        leg_b = SimulatedLeg(
            leg_id="leg-b",
            role=ParticipantRole.LEAD,
            phone=params.second_party,
            connected=params.second_party not in self.unreachable_phones,
        )
        conf = SimulatedConference(
            provider_conference_id=prov_id,
            legs={leg_a.leg_id: leg_a, leg_b.leg_id: leg_b},
            active=True,
            confirm_url=params.confirm_url,
            history=[{"action": "create", "first_party": params.first_party, "second_party": params.second_party}],
        )
        self.conferences[prov_id] = conf
        return ProviderCreateResult(
            provider_conference_id=prov_id,
            leg_a_id=leg_a.leg_id,
            leg_b_id=leg_b.leg_id,
            initial_connected=leg_a.connected and leg_b.connected,
        )

    async def add_participant(
        self,
        provider_conference_id: str,
        *,
        phone: str,
        role: ParticipantRole,
        muted: bool = False,
        whisper_url: Optional[str] = None,
    ) -> ProviderLegResult:
        conf = self._require_active(provider_conference_id)
        if phone in self.unreachable_phones:
            conf.history.append({"action": "add_participant_failed", "phone": phone, "role": role.value})
            return ProviderLegResult(
                leg_id=f"leg-{uuid.uuid4().hex[:8]}",
                connected=False,
                muted=muted,
                unreachable_reason="no-answer",
            )
        leg_id = f"leg-{role.value}-{uuid.uuid4().hex[:6]}"
        leg = SimulatedLeg(leg_id=leg_id, role=role, phone=phone, muted=muted, connected=True)
        conf.legs[leg_id] = leg
        conf.history.append({
            "action": "add_participant",
            "leg_id": leg_id,
            "phone": phone,
            "role": role.value,
            "muted": muted,
            "whisper_url": whisper_url,
        })
        return ProviderLegResult(leg_id=leg_id, connected=True, muted=muted)

    async def remove_participant(self, provider_conference_id: str, *, leg_id: str) -> None:
        conf = self._require_active(provider_conference_id)
        leg = conf.legs.get(leg_id)
        if not leg:
            raise ProviderError(f"Leg {leg_id!r} not found in {provider_conference_id}", status_code=404)
        leg.connected = False
        conf.history.append({"action": "remove_participant", "leg_id": leg_id})
        if self._teardown_on_leg_drop or not any(item.connected for item in conf.legs.values()):
            conf.active = False

    async def set_participant_mute(self, provider_conference_id: str, *, leg_id: str, muted: bool) -> None:
        conf = self._require_active(provider_conference_id)
        leg = conf.legs.get(leg_id)
        if not leg or not leg.connected:
            raise ProviderError(f"Connected leg {leg_id!r} not found in {provider_conference_id}", status_code=404)
        if self._mute_latency_ms > 0:
            await asyncio.sleep(self._mute_latency_ms / 1000.0)
        leg.muted = muted
        conf.history.append({"action": "mute" if muted else "unmute", "leg_id": leg_id})

    async def hangup_conference(self, provider_conference_id: str) -> None:
        conf = self.conferences.get(provider_conference_id)
        if not conf:
            raise ProviderError(f"Conference {provider_conference_id!r} not found", status_code=404)
        for leg in conf.legs.values():
            leg.connected = False
        conf.active = False
        conf.history.append({"action": "hangup"})

    def _require_active(self, provider_conference_id: str) -> SimulatedConference:
        conf = self.conferences.get(provider_conference_id)
        if not conf or not conf.active:
            raise ProviderError(f"Conference {provider_conference_id!r} is not active", status_code=409)
        return conf
