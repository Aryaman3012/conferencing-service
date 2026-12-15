"""Configuration for the standalone conferencing service."""

from __future__ import annotations

import json
from typing import Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # ── Service ──
    service_host: str = "0.0.0.0"
    service_port: int = 8130
    api_token: str = ""
    public_url: str = ""
    webhook_secret: str = ""
    default_provider: Literal["maqsam", "simulated"] = "maqsam"

    # ── Maqsam Conferencing API ──
    maqsam_base_url: str = ""
    maqsam_access_key_id: str = ""
    maqsam_access_secret: str = ""
    maqsam_public_url: str = ""
    maqsam_webhook_secret: str = ""
    maqsam_default_agent: str = ""
    maqsam_timeout_seconds: float = 20.0
    maqsam_default_confirm_url: str = ""
    maqsam_default_tune_url: str = ""
    maqsam_default_apology_url: str = ""
    maqsam_default_timeout_url: str = ""
    maqsam_default_conference_timeout: int = 3600
    maqsam_default_max_trials: int = 3
    maqsam_default_retry_delay: int = 0

    # ── Correlation (design doc §3) ──
    # "auto": attach metadata on leg A if provider supports it; otherwise lease from DID pool.
    correlation_mode: Literal["auto", "metadata", "did_pool"] = "auto"
    did_pool_numbers: str = ""
    did_pool_by_agent: str = ""
    did_lease_ttl_seconds: int = 1800
    reaper_interval_seconds: int = 60

    # ── Barge-in & Latency Budget (design doc §2) ──
    barge_in_mute_enabled: bool = True
    # Tight pacer lead recommended by design doc (vs 2000ms on direct streaming).
    conference_pacer_lead_ms: int = 250

    # ── State Store ──
    redis_url: str = ""

    # ── UAE Meta Leads Routing (IST / Asia/Kolkata) ──
    # 09:00–12:00 IST: India priority | 12:00–20:00 IST: 50/50 split | 20:00–23:00 IST: UAE priority
    uae_lead_uae_agent_phone: str = "+971588245540"
    uae_lead_india_agent_phone: str = ""
    uae_lead_uae_agent_label: str = "srijan_uae"
    uae_lead_india_agent_label: str = "india_sales"
    uae_lead_timezone: str = "Asia/Kolkata"
    uae_lead_off_hours_policy: Literal["skip", "uae_first", "india_first"] = "skip"
    uae_lead_dedupe_ttl_seconds: int = 300
    uae_lead_first_party_max_trials: int = 1
    uae_lead_second_party_max_trials: int = 1

    # ── Slack Bot Integration (UAE Meta Leads) ──
    slack_signing_secret: str = ""
    slack_bot_token: str = ""
    slack_uae_leads_channel_id: str = ""
    slack_bot_id: str = ""
    slack_notify_thread_updates: bool = True

    @field_validator("public_url", "maqsam_public_url")
    @classmethod
    def _strip_trailing_slash(cls, v: str) -> str:
        return (v or "").strip().rstrip("/")

    @property
    def effective_public_url(self) -> str:
        return (self.public_url or self.maqsam_public_url or "").strip().rstrip("/")

    @property
    def effective_webhook_secret(self) -> str:
        return (self.webhook_secret or self.maqsam_webhook_secret or "").strip()

    def parsed_did_pool(self) -> list[str]:
        """Global DID pool parsed from comma-separated DID_POOL_NUMBERS."""
        return [n.strip() for n in (self.did_pool_numbers or "").split(",") if n.strip()]

    def parsed_did_pool_by_agent(self) -> dict[str, list[str]]:
        """Per-agent DID pools parsed from JSON DID_POOL_BY_AGENT."""
        raw = (self.did_pool_by_agent or "").strip()
        if not raw:
            return {}
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("DID_POOL_BY_AGENT must be a JSON object mapping agent_id -> list[str]")
        result: dict[str, list[str]] = {}
        for agent_id, nums in data.items():
            if isinstance(nums, list):
                cleaned = [str(n).strip() for n in nums if str(n).strip()]
                if cleaned:
                    result[str(agent_id)] = cleaned
        return result


settings = Settings()
