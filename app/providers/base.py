"""Provider abstraction for telephony conferencing backends."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional

from ..models import ParticipantRole, ProviderCapabilities


class ProviderError(RuntimeError):
    """Raised when a conferencing provider returns an error or invalid response."""

    def __init__(self, message: str, *, status_code: Optional[int] = None, response_body: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.response_body = response_body


class CapabilityNotSupportedError(ProviderError):
    """Raised when an operation (e.g. leg C join or mute) is unsupported by the provider."""


@dataclass
class ProviderCreateParams:
    conference_id: str
    first_party: str
    second_party: str
    callback_url: Optional[str] = None
    confirm_url: Optional[str] = None
    tune_url: Optional[str] = None
    apology_url: Optional[str] = None
    timeout_seconds: Optional[int] = None
    timeout_url: Optional[str] = None
    announcement_time: Optional[int] = None
    announcement_url: Optional[str] = None
    first_party_max_trials: Optional[int] = None
    first_party_retry_delay: Optional[int] = None
    second_party_max_trials: Optional[int] = None
    second_party_retry_delay: Optional[int] = None
    # Attached to leg A when the provider supports per-leg metadata (design doc §3).
    leg_a_metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class ProviderCreateResult:
    provider_conference_id: str
    leg_a_id: str = "leg-a"
    leg_b_id: str = "leg-b"
    initial_connected: bool = False


@dataclass
class ProviderLegResult:
    leg_id: str
    connected: bool = True
    muted: bool = False
    unreachable_reason: Optional[str] = None


class ConferenceProvider(ABC):
    """Unified interface across conferencing providers (Maqsam, simulated, etc.)."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Short lowercase provider identifier."""

    @abstractmethod
    def capabilities(self) -> ProviderCapabilities:
        """Honest capability declaration (mix-minus, metadata, 3rd leg, mute, etc.)."""

    @abstractmethod
    async def create_conference(self, params: ProviderCreateParams) -> ProviderCreateResult:
        """Initiate leg A and leg B and bridge them in a conference."""

    async def add_participant(
        self,
        provider_conference_id: str,
        *,
        phone: str,
        role: ParticipantRole,
        muted: bool = False,
        whisper_url: Optional[str] = None,
    ) -> ProviderLegResult:
        raise CapabilityNotSupportedError(
            f"Provider {self.name!r} does not support joining a 3rd participant mid-conference."
        )

    async def remove_participant(self, provider_conference_id: str, *, leg_id: str) -> None:
        raise CapabilityNotSupportedError(
            f"Provider {self.name!r} does not support removing an individual participant leg."
        )

    async def set_participant_mute(self, provider_conference_id: str, *, leg_id: str, muted: bool) -> None:
        raise CapabilityNotSupportedError(
            f"Provider {self.name!r} does not support muting/unmuting participants via API."
        )

    async def hangup_conference(self, provider_conference_id: str) -> None:
        raise CapabilityNotSupportedError(
            f"Provider {self.name!r} does not expose a conference hangup endpoint."
        )
