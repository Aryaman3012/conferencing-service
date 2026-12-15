"""Tests for UAE Meta leads IST routing, exact agent-only fallback, and Slack bot webhook."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.providers.maqsam import MaqsamConferenceProvider
from app.routing import UaeLeadRouter, normalize_uae_lead_phone
from app.slack import extract_lead_from_slack_event, verify_slack_signature
from app.store import DidPoolManager, InMemoryConferenceStore

IST = ZoneInfo("Asia/Kolkata")
INDIA_NUM = "+919876540001"
UAE_NUM = "+971588245540"


def _ist(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 14, hour, minute, 0, tzinfo=IST)


# ── IST Time-Window Routing Unit Tests ───────────────────────────────────────

def test_morning_09_to_12_ist_gives_india_priority_and_uae_fallback():
    router = UaeLeadRouter(india_agent_phone=INDIA_NUM, uae_agent_phone=UAE_NUM)
    for dt in (_ist(9, 0), _ist(10, 30), _ist(11, 59)):
        dec = router.select_agents(now=dt)
        assert dec.should_call is True
        assert dec.window == "morning_india_priority"
        assert dec.primary is not None and dec.primary.phone == INDIA_NUM
        assert dec.fallback is not None and dec.fallback.phone == UAE_NUM


def test_daytime_12_to_20_ist_randomly_splits_and_sets_opposite_fallback():
    router_india = UaeLeadRouter(india_agent_phone=INDIA_NUM, uae_agent_phone=UAE_NUM, rng=lambda: 0.25)
    router_uae = UaeLeadRouter(india_agent_phone=INDIA_NUM, uae_agent_phone=UAE_NUM, rng=lambda: 0.75)

    for dt in (_ist(12, 0), _ist(15, 45), _ist(19, 59)):
        d1 = router_india.select_agents(now=dt)
        assert d1.window == "daytime_random_split"
        assert d1.primary.phone == INDIA_NUM
        assert d1.fallback.phone == UAE_NUM

        d2 = router_uae.select_agents(now=dt)
        assert d2.window == "daytime_random_split"
        assert d2.primary.phone == UAE_NUM
        assert d2.fallback.phone == INDIA_NUM


def test_evening_20_to_23_ist_gives_uae_priority_and_india_fallback():
    router = UaeLeadRouter(india_agent_phone=INDIA_NUM, uae_agent_phone=UAE_NUM)
    for dt in (_ist(20, 0), _ist(21, 30), _ist(22, 59)):
        dec = router.select_agents(now=dt)
        assert dec.should_call is True
        assert dec.window == "evening_uae_priority"
        assert dec.primary is not None and dec.primary.phone == UAE_NUM
        assert dec.fallback is not None and dec.fallback.phone == INDIA_NUM


def test_outside_hours_23_to_09_ist_respects_policy():
    skip_router = UaeLeadRouter(india_agent_phone=INDIA_NUM, uae_agent_phone=UAE_NUM, off_hours_policy="skip")
    for dt in (_ist(23, 0), _ist(2, 15), _ist(8, 59)):
        dec = skip_router.select_agents(now=dt)
        assert dec.should_call is False
        assert dec.window == "outside_hours"

    uae_router = UaeLeadRouter(india_agent_phone=INDIA_NUM, uae_agent_phone=UAE_NUM, off_hours_policy="uae_first")
    dec = uae_router.select_agents(now=_ist(23, 30))
    assert dec.should_call is True
    assert dec.primary.phone == UAE_NUM
    assert dec.fallback.phone == INDIA_NUM


def test_single_agent_configured_degrades_gracefully():
    router = UaeLeadRouter(india_agent_phone="", uae_agent_phone=UAE_NUM)
    dec = router.select_agents(now=_ist(10, 0))
    assert dec.should_call is True
    assert dec.primary.phone == UAE_NUM
    assert dec.fallback is None


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("+971 58 824 5540", "+971588245540"),
        ("971588245540", "+971588245540"),
        ("058 824 5540", "+971588245540"),
        ("588245540", "+971588245540"),
        ("00971501234567", "+971501234567"),
        ("8287323455", "+918287323455"),
    ],
)
def test_normalize_uae_lead_phone(raw, expected):
    assert normalize_uae_lead_phone(raw) == expected


# ── Slack Parsing & Signature Tests ──────────────────────────────────────────

def test_slack_signature_verification():
    secret = "slack-test-secret"
    body = b'{"type":"url_verification","challenge":"abc"}'
    ts = str(int(time.time()))
    sig = "v0=" + hmac.new(secret.encode(), f"v0:{ts}:".encode() + body, hashlib.sha256).hexdigest()

    assert verify_slack_signature(signing_secret=secret, timestamp=ts, signature=sig, raw_body=body) is True
    assert verify_slack_signature(signing_secret=secret, timestamp=ts, signature="v0=bad", raw_body=body) is False
    assert (
        verify_slack_signature(
            signing_secret=secret,
            timestamp=str(int(time.time()) - 1000),
            signature=sig,
            raw_body=body,
        )
        is False
    )


def test_extract_lead_from_slack_message_and_ignore_thread_replies():
    event = {
        "type": "message",
        "channel": "C_UAE_LEADS",
        "ts": "1734160000.000100",
        "text": (
            "New UAE Meta Lead\n"
            "*Name*: Dr. Amina Al-Mansoori\n"
            "*Clinic*: Pearl Dental Dubai\n"
            "*City*: Dubai\n"
            "*Phone*: 050 987 6543\n"
            "WhatsApp: https://wa.me/971509876543"
        ),
    }
    lead = extract_lead_from_slack_event(event, allowed_channel_id="C_UAE_LEADS")
    assert lead is not None
    assert lead.lead_phone == "+971509876543"
    assert lead.name == "Dr. Amina Al-Mansoori"
    assert lead.clinic == "Pearl Dental Dubai"
    assert lead.city == "Dubai"

    # Thread replies (such as our own status updates) must NOT re-trigger calls
    reply = {**event, "thread_ts": "1734160000.000100", "ts": "1734160005.000200"}
    assert extract_lead_from_slack_event(reply, allowed_channel_id="C_UAE_LEADS") is None

    # Wrong channel ignored
    assert extract_lead_from_slack_event(event, allowed_channel_id="C_OTHER") is None


# ── End-to-End Integration Tests: Exact Fallback & Slack Events API ──────────

def _make_uae_app(
    *,
    maqsam_ids: list[str],
    rng_val: float = 0.2,
    slack_signing_secret: str = "slack-secret-123",
    slack_channel: str = "C_UAE_LEADS",
):
    call_log: list[dict] = []
    idx = {"n": 0}

    async def _post(url, data=None, auth=None):
        cid = maqsam_ids[min(idx["n"], len(maqsam_ids) - 1)]
        idx["n"] += 1
        call_log.append({"url": url, "data": dict(data or {})})
        resp = MagicMock()
        resp.status_code = 200
        resp.text = cid
        resp.is_success = True
        return resp

    http_client = MagicMock()
    http_client.post = AsyncMock(side_effect=_post)

    slack_replies: list[tuple[str, str, str]] = []

    async def _capture_slack_reply(channel: str, thread_ts: str, text: str) -> bool:
        slack_replies.append((channel, thread_ts, text))
        return True

    cfg = Settings(
        public_url="https://conf.example.com",
        webhook_secret="mq-sec",
        default_provider="maqsam",
        maqsam_base_url="mq.maqsam.com",
        maqsam_access_key_id="KEY",
        maqsam_access_secret="SEC",
        uae_lead_india_agent_phone=INDIA_NUM,
        uae_lead_uae_agent_phone=UAE_NUM,
        uae_lead_off_hours_policy="skip",
        slack_signing_secret=slack_signing_secret,
        slack_uae_leads_channel_id=slack_channel,
        slack_notify_thread_updates=True,
    )
    maqsam = MaqsamConferenceProvider(
        base_url=cfg.maqsam_base_url,
        access_key_id=cfg.maqsam_access_key_id,
        access_secret=cfg.maqsam_access_secret,
        http_client=http_client,
    )
    router = UaeLeadRouter(
        india_agent_phone=INDIA_NUM,
        uae_agent_phone=UAE_NUM,
        rng=lambda: rng_val,
    )
    app = create_app(
        app_settings=cfg,
        store=InMemoryConferenceStore(),
        did_pool=DidPoolManager(),  # Empty DID pool! Direct mode needs no DID pool.
        providers={"maqsam": maqsam},
        uae_lead_router=router,
        slack_reply_sender=_capture_slack_reply,
        enable_reaper=False,
    )
    return app, call_log, slack_replies


def test_agent1_no_answer_falls_back_to_agent2_and_stops_if_agent2_also_misses():
    app, call_log, slack_replies = _make_uae_app(maqsam_ids=["mq-1", "mq-2"])

    with TestClient(app) as client:
        # 10:00 IST -> India first, fallback UAE (+971588245540)
        r = client.post(
            "/v1/leads/uae",
            json={
                "lead_id": "lead-100",
                "name": "Dr. Tariq",
                "phone": "050 111 2233",
                "at_iso": _ist(10, 0).isoformat(),
                "slack_channel": "C_UAE_LEADS",
                "slack_thread_ts": "1734160000.1",
            },
        )
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["triggered"] is True
        assert body["window"] == "morning_india_priority"
        assert body["primary_agent"]["phone"] == INDIA_NUM
        assert body["fallback_agent"]["phone"] == UAE_NUM
        assert call_log[0]["data"]["FirstParty"] == "919876540001"
        assert call_log[0]["data"]["SecondParty"] == "971501112233"

        # Agent #1 (India) does NOT pick up -> Maqsam sends first-party-unreachable
        cb1 = client.post(
            "/v1/webhooks/maqsam/conference?secret=mq-sec",
            data={
                "ConferenceId": "mq-1",
                "Event": "first-party-unreachable",
                "FromState": "awaiting-first-party",
                "ToState": "terminated",
                "FirstPartyConnected": "false",
                "SecondPartyConnected": "false",
                "FirstPartyTrials": "1",
                "SecondPartyTrials": "0",
                "FirstPartyUnreachableReason": "no-answer",
            },
        )
        assert cb1.status_code == 200
        assert cb1.json()["fallback_conference_id"] is not None

        # Verify fallback automatically dialed UAE agent (Srijan) -> same lead
        assert len(call_log) == 2
        assert call_log[1]["data"]["FirstParty"] == "971588245540"
        assert call_log[1]["data"]["SecondParty"] == "971501112233"

        # Agent #2 (UAE) also does NOT pick up -> must STOP (no 3rd call / no loop!)
        cb2 = client.post(
            "/v1/webhooks/maqsam/conference?secret=mq-sec",
            data={
                "ConferenceId": "mq-2",
                "Event": "first-party-unreachable",
                "FromState": "awaiting-first-party",
                "ToState": "terminated",
                "FirstPartyConnected": "false",
                "SecondPartyConnected": "false",
                "FirstPartyTrials": "1",
                "SecondPartyTrials": "0",
            },
        )
        assert cb2.status_code == 200
        assert cb2.json()["fallback_conference_id"] is None
        assert len(call_log) == 2
        assert len(slack_replies) >= 2


def test_agent1_picks_up_but_lead_does_not_answer_stops_with_no_fallback():
    """Exact requirement: if ANY agent picks up and the lead doesn't pick up -> no more calls."""
    app, call_log, slack_replies = _make_uae_app(maqsam_ids=["mq-1", "mq-should-never-fire"])

    with TestClient(app) as client:
        # 21:00 IST -> UAE first (+971588245540), fallback India
        r = client.post(
            "/v1/leads/uae",
            json={
                "lead_id": "lead-200",
                "phone": "+971509998877",
                "at_iso": _ist(21, 0).isoformat(),
                "slack_channel": "C_UAE_LEADS",
                "slack_thread_ts": "1734160000.2",
            },
        )
        assert r.status_code == 201
        assert call_log[0]["data"]["FirstParty"] == "971588245540"

        # Agent #1 answers
        client.post(
            "/v1/webhooks/maqsam/conference?secret=mq-sec",
            data={
                "ConferenceId": "mq-1",
                "Event": "first-party-connected",
                "FromState": "awaiting-first-party",
                "ToState": "awaiting-second-party",
                "FirstPartyConnected": "true",
                "SecondPartyConnected": "false",
                "FirstPartyTrials": "1",
                "SecondPartyTrials": "0",
            },
        )

        # Lead (SecondParty) does NOT pick up -> second-party-unreachable + terminated
        cb_unreach = client.post(
            "/v1/webhooks/maqsam/conference?secret=mq-sec",
            data={
                "ConferenceId": "mq-1",
                "Event": "second-party-unreachable",
                "FromState": "awaiting-second-party",
                "ToState": "closing",
                "FirstPartyConnected": "true",
                "SecondPartyConnected": "false",
                "FirstPartyTrials": "1",
                "SecondPartyTrials": "1",
                "SecondPartyUnreachableReason": "no-answer",
            },
        )
        assert cb_unreach.status_code == 200
        assert cb_unreach.json()["fallback_conference_id"] is None

        cb_closed = client.post(
            "/v1/webhooks/maqsam/conference?secret=mq-sec",
            data={
                "ConferenceId": "mq-1",
                "Event": "closed",
                "FromState": "closing",
                "ToState": "terminated",
                "FirstPartyConnected": "true",
                "SecondPartyConnected": "false",
                "FirstPartyTrials": "1",
                "SecondPartyTrials": "1",
            },
        )
        assert cb_closed.status_code == 200
        assert cb_closed.json()["fallback_conference_id"] is None

        # Only the initial call was ever placed — NO fallback to India agent!
        assert len(call_log) == 1
        assert any("no further calls" in msg.lower() for _, _, msg in slack_replies)


def test_slack_events_webhook_challenge_signature_trigger_and_dedupe():
    app, call_log, slack_replies = _make_uae_app(maqsam_ids=["mq-slack-1"], rng_val=0.8)
    secret = "slack-secret-123"

    def _signed_headers(raw: bytes) -> dict[str, str]:
        ts = str(int(time.time()))
        sig = "v0=" + hmac.new(secret.encode(), f"v0:{ts}:".encode() + raw, hashlib.sha256).hexdigest()
        return {
            "Content-Type": "application/json",
            "X-Slack-Request-Timestamp": ts,
            "X-Slack-Signature": sig,
        }

    with TestClient(app) as client:
        # 1. Slack URL verification challenge
        challenge_body = json.dumps({"type": "url_verification", "challenge": "xyz-challenge"}).encode()
        r_ch = client.post("/v1/webhooks/slack/events", content=challenge_body, headers=_signed_headers(challenge_body))
        assert r_ch.status_code == 200
        assert r_ch.json() == {"challenge": "xyz-challenge"}

        # 2. Invalid signature rejected with 401
        assert client.post("/v1/webhooks/slack/events", content=challenge_body).status_code == 401

        # 3. Signed Slack message with a UAE Meta lead triggers call (if within hours; let's force via off-hours router check)
        # Override app's router to always be in daytime window for deterministic wall-clock test
        app.state.service._uae_lead_router = UaeLeadRouter(
            india_agent_phone=INDIA_NUM,
            uae_agent_phone=UAE_NUM,
            off_hours_policy="uae_first",
            rng=lambda: 0.8,
        )
        msg_payload = {
            "type": "event_callback",
            "event_id": "Ev0123456789",
            "event": {
                "type": "message",
                "channel": "C_UAE_LEADS",
                "ts": "1734160123.000100",
                "text": "New UAE Meta Lead\nName: Sara\nClinic: Glow Aesthetics\nWhatsApp: https://wa.me/971521234567",
            },
        }
        raw_msg = json.dumps(msg_payload).encode()
        r_ev = client.post("/v1/webhooks/slack/events", content=raw_msg, headers=_signed_headers(raw_msg))
        assert r_ev.status_code == 200, r_ev.text
        assert r_ev.json()["triggered"] is True
        assert len(call_log) == 1
        assert call_log[0]["data"]["SecondParty"] == "971521234567"
        assert len(slack_replies) == 1

        # 4. Duplicate Slack retry (same event_id) is deduped — no second call!
        r_dup = client.post("/v1/webhooks/slack/events", content=raw_msg, headers=_signed_headers(raw_msg))
        assert r_dup.status_code == 200
        assert r_dup.json()["duplicate"] is True
        assert len(call_log) == 1
