"""Time-of-day IST lead router for UAE Meta leads.

Schedule (Asia/Kolkata / IST):
  - 09:00–12:00 IST : India agent first, fallback to UAE agent
  - 12:00–20:00 IST : Random 50/50 split between India and UAE agents, fallback to the other
  - 20:00–23:00 IST : UAE agent first (+971588245540), fallback to India agent
  - 23:00–09:00 IST : Configurable via `off_hours_policy` ("skip" | "uae_first" | "india_first")
"""

from __future__ import annotations

import random
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Literal, Optional
from zoneinfo import ZoneInfo

OffHoursPolicy = Literal["skip", "uae_first", "india_first"]


@dataclass(frozen=True)
class AgentTarget:
    label: str
    phone: str


@dataclass(frozen=True)
class RoutingDecision:
    should_call: bool
    window: str
    local_time_iso: str
    primary: Optional[AgentTarget] = None
    fallback: Optional[AgentTarget] = None
    reason: str = ""

    @property
    def fallback_phones(self) -> list[str]:
        return [self.fallback.phone] if self.fallback else []


def normalize_uae_lead_phone(raw: str) -> str:
    """Normalize a UAE (or international) lead phone number to E.164 with leading '+'.

    Handles:
      - '+971 58 824 5540' / '971588245540' -> '+971588245540'
      - '058 824 5540' (10-digit UAE local) -> '+971588245540'
      - '58 824 5540'  (9-digit UAE mobile) -> '+971588245540'
      - '+91 82873 23455' / '918287323455'  -> '+918287323455'
    """
    cleaned = (raw or "").strip()
    if not cleaned:
        return ""
    has_plus = cleaned.startswith("+")
    digits = re.sub(r"\D", "", cleaned)
    if not digits:
        return ""
    if has_plus:
        return f"+{digits}"
    if digits.startswith("00") and len(digits) > 4:
        return f"+{digits[2:]}"
    if digits.startswith("971") and len(digits) >= 11:
        return f"+{digits}"
    if digits.startswith("0") and len(digits) == 10 and digits[1] == "5":
        return f"+971{digits[1:]}"
    if len(digits) == 9 and digits.startswith("5"):
        return f"+971{digits}"
    if digits.startswith("91") and len(digits) == 12:
        return f"+{digits}"
    if len(digits) == 10 and digits[0] in "6789":
        # 10-digit Indian mobile without country code
        return f"+91{digits}"
    return f"+{digits}"


class UaeLeadRouter:
    """Selects primary + fallback sales agent numbers based on IST time of day."""

    def __init__(
        self,
        *,
        india_agent_phone: str,
        uae_agent_phone: str,
        india_agent_label: str = "india",
        uae_agent_label: str = "srijan_uae",
        timezone_name: str = "Asia/Kolkata",
        off_hours_policy: OffHoursPolicy = "skip",
        rng: Optional[Callable[[], float]] = None,
    ) -> None:
        self._india = (
            AgentTarget(label=india_agent_label, phone=india_agent_phone.strip())
            if (india_agent_phone or "").strip()
            else None
        )
        self._uae = (
            AgentTarget(label=uae_agent_label, phone=uae_agent_phone.strip())
            if (uae_agent_phone or "").strip()
            else None
        )
        self._tz = ZoneInfo(timezone_name)
        self._off_hours_policy: OffHoursPolicy = off_hours_policy
        self._rng = rng or random.random

    def select_agents(self, now: Optional[datetime] = None) -> RoutingDecision:
        if now is None:
            dt = datetime.now(timezone.utc).astimezone(self._tz)
        elif now.tzinfo is None:
            dt = now.replace(tzinfo=self._tz)
        else:
            dt = now.astimezone(self._tz)

        local_iso = dt.isoformat()
        hour = dt.hour

        if 9 <= hour < 12:
            window = "morning_india_priority"
            order = self._ordered(first=self._india, second=self._uae)
        elif 12 <= hour < 20:
            window = "daytime_random_split"
            if self._india and self._uae:
                if self._rng() < 0.5:
                    order = (self._india, self._uae)
                else:
                    order = (self._uae, self._india)
            else:
                order = self._ordered(first=self._india, second=self._uae)
        elif 20 <= hour < 23:
            window = "evening_uae_priority"
            order = self._ordered(first=self._uae, second=self._india)
        else:
            window = "outside_hours"
            if self._off_hours_policy == "skip":
                return RoutingDecision(
                    should_call=False,
                    window=window,
                    local_time_iso=local_iso,
                    reason="Outside calling window (09:00–23:00 IST)",
                )
            if self._off_hours_policy == "india_first":
                order = self._ordered(first=self._india, second=self._uae)
            else:
                order = self._ordered(first=self._uae, second=self._india)

        primary, fallback = order
        if not primary:
            raise ValueError(
                "No sales agent phone configured (set UAE_LEAD_UAE_AGENT_PHONE and/or UAE_LEAD_INDIA_AGENT_PHONE)"
            )

        return RoutingDecision(
            should_call=True,
            window=window,
            local_time_iso=local_iso,
            primary=primary,
            fallback=fallback,
        )

    @staticmethod
    def _ordered(
        *,
        first: Optional[AgentTarget],
        second: Optional[AgentTarget],
    ) -> tuple[Optional[AgentTarget], Optional[AgentTarget]]:
        if first and second:
            return first, second
        if first:
            return first, None
        return second, None
