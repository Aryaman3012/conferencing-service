"""Tests for MaqsamConferenceProvider payload validation, parsing, and wire contract."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.models import ConferenceStatus, ParticipantRole
from app.providers.base import CapabilityNotSupportedError, ProviderCreateParams, ProviderError
from app.providers.maqsam import (
    MaqsamConferenceProvider,
    parse_conference_id,
    parse_maqsam_callback,
)


def _mock_http_client(status_code: int = 200, text: str = "conf-abc-123"):
    captured: dict = {}
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    resp.is_success = 200 <= status_code < 300

    async def _post(url, data=None, auth=None):
        captured["url"] = url
        captured["data"] = data
        captured["auth"] = auth
        return resp

    client = MagicMock()
    client.post = AsyncMock(side_effect=_post)
    return client, captured


def test_build_form_payload_minimal_and_normalized():
    provider = MaqsamConferenceProvider(
        base_url="https://api.mq.maqsam.com/",
        access_key_id="KEY",
        access_secret="SEC",
    )
    assert provider.endpoint_url == "https://api.mq.maqsam.com/v1/conferences"

    payload = provider.build_form_payload(
        ProviderCreateParams(
            conference_id="conf_1",
            first_party="+91 8047-361551",
            second_party="+971-50-123-4567",
        )
    )
    assert payload == {
        "FirstParty": "918047361551",
        "SecondParty": "971501234567",
    }


def test_build_form_payload_full_documented_fields():
    provider = MaqsamConferenceProvider(base_url="mq.maqsam.com", access_key_id="K", access_secret="S")
    payload = provider.build_form_payload(
        ProviderCreateParams(
            conference_id="conf_1",
            first_party="+918047361551",
            second_party="+919876543210",
            first_party_max_trials=2,
            first_party_retry_delay=15,
            second_party_max_trials=3,
            second_party_retry_delay=30,
            callback_url="https://conf.example.com/v1/webhooks/maqsam/conference?secret=abc",
            confirm_url="https://cdn.example.com/press1.mp3",
            tune_url="https://cdn.example.com/ring.mp3",
            apology_url="https://cdn.example.com/sorry.mp3",
            timeout_seconds=600,
            timeout_url="https://cdn.example.com/bye.mp3",
            announcement_time=540,
            announcement_url="https://cdn.example.com/1min.mp3",
        )
    )
    assert payload == {
        "FirstParty": "918047361551",
        "SecondParty": "919876543210",
        "FirstPartyMaxTrials": "2",
        "FirstPartyRetryDelay": "15",
        "SecondPartyMaxTrials": "3",
        "SecondPartyRetryDelay": "30",
        "Timeout": "600",
        "AnnouncementTime": "540",
        "AnnouncementUrl": "https://cdn.example.com/1min.mp3",
        "CallbackUrl": "https://conf.example.com/v1/webhooks/maqsam/conference?secret=abc",
        "TuneUrl": "https://cdn.example.com/ring.mp3",
        "ApologyUrl": "https://cdn.example.com/sorry.mp3",
        "ConfirmUrl": "https://cdn.example.com/press1.mp3",
        "TimeoutUrl": "https://cdn.example.com/bye.mp3",
    }


@pytest.mark.parametrize(
    "kwargs,match",
    [
        ({"first_party": "not-a-phone"}, "FirstParty"),
        ({"second_party": ""}, "SecondParty"),
        ({"first_party_max_trials": -1}, "FirstPartyMaxTrials"),
        ({"second_party_max_trials": 11}, "SecondPartyMaxTrials"),
        ({"first_party_retry_delay": 601}, "FirstPartyRetryDelay"),
        ({"timeout_seconds": 0}, "Timeout"),
        ({"timeout_seconds": 22000}, "Timeout"),
        ({"announcement_time": 60}, "provided together"),
        ({"announcement_url": "https://x.test/a.mp3"}, "provided together"),
        ({"timeout_seconds": 100, "announcement_time": 100, "announcement_url": "https://x.test/a.mp3"}, "< Timeout"),
        ({"confirm_url": "ftp://bad-scheme.test/a.mp3"}, "valid http"),
        ({"callback_url": "/relative/path"}, "valid http"),
    ],
)
def test_build_form_payload_rejects_invalid_inputs(kwargs, match):
    provider = MaqsamConferenceProvider(base_url="mq.maqsam.com", access_key_id="K", access_secret="S")
    base = {"conference_id": "c1", "first_party": "+918047361551", "second_party": "+919876543210"}
    base.update(kwargs)
    with pytest.raises(ValueError, match=match):
        provider.build_form_payload(ProviderCreateParams(**base))


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("conf-plain-123\n", "conf-plain-123"),
        ('"conf-quoted-456"', "conf-quoted-456"),
        ('{"ConferenceId": "conf-json-789"}', "conf-json-789"),
        ('{"result": {"ConferenceId": "conf-nested-1"}}', "conf-nested-1"),
    ],
)
def test_parse_conference_id_variants(raw, expected):
    assert parse_conference_id(raw) == expected


def test_parse_conference_id_rejects_empty_and_overlong():
    with pytest.raises(ProviderError):
        parse_conference_id("   ")
    with pytest.raises(ProviderError):
        parse_conference_id("x" * 256)


def test_parse_maqsam_callback_normalizes_hyphens_and_underscores():
    hyphenated = parse_maqsam_callback(
        {
            "ConferenceId": "mq-1",
            "Event": "first-party-confirmed",
            "FromState": "awaiting-first-party-confirmation",
            "ToState": "awaiting-second-party",
            "FirstPartyConnected": "true",
            "SecondPartyConnected": "false",
            "FirstPartyTrials": "1",
            "SecondPartyTrials": "0",
        }
    )
    assert hyphenated.event == "first-party-confirmed"
    assert hyphenated.from_state == ConferenceStatus.AWAITING_FIRST_PARTY_CONFIRMATION
    assert hyphenated.to_state == ConferenceStatus.AWAITING_SECOND_PARTY
    assert hyphenated.first_party_connected is True
    assert hyphenated.second_party_connected is False

    # Graphviz diagram uses underscores and `awaiting_first_party_confirm`
    underscored = parse_maqsam_callback(
        {
            "ConferenceId": "mq-1",
            "Event": "first_party_confirmed",
            "FromState": "awaiting_first_party_confirm",
            "ToState": "in_conference",
            "FirstPartyConnected": "1",
            "SecondPartyConnected": "1",
            "FirstPartyTrials": "1",
            "SecondPartyTrials": "2",
            "RecordingUrl": "https://recordings.maqsam.com/r1.mp3",
            "ConferenceLength": "142.5",
        }
    )
    assert underscored.event == "first-party-confirmed"
    assert underscored.from_state == ConferenceStatus.AWAITING_FIRST_PARTY_CONFIRMATION
    assert underscored.to_state == ConferenceStatus.IN_CONFERENCE
    assert underscored.second_party_connected is True
    assert underscored.second_party_trials == 2
    assert underscored.recording_url == "https://recordings.maqsam.com/r1.mp3"
    assert underscored.conference_length == 142.5


async def test_create_conference_posts_basic_auth_form_data():
    client, captured = _mock_http_client(200, "mq-conf-999")
    provider = MaqsamConferenceProvider(
        base_url="mq.maqsam.com",
        access_key_id="AK_TEST",
        access_secret="SK_TEST",
        http_client=client,
    )
    res = await provider.create_conference(
        ProviderCreateParams(
            conference_id="conf_local",
            first_party="+918047361551",
            second_party="+919876543210",
            confirm_url="https://cdn.example.com/press1.mp3",
        )
    )
    assert res.provider_conference_id == "mq-conf-999"
    assert captured["url"] == "https://api.mq.maqsam.com/v1/conferences"
    assert captured["auth"] == ("AK_TEST", "SK_TEST")
    assert captured["data"] == {
        "FirstParty": "918047361551",
        "SecondParty": "919876543210",
        "ConfirmUrl": "https://cdn.example.com/press1.mp3",
    }


async def test_create_conference_surfaces_provider_http_errors():
    client, _ = _mock_http_client(401, "Unauthorized")
    provider = MaqsamConferenceProvider(
        base_url="mq.maqsam.com",
        access_key_id="BAD",
        access_secret="BAD",
        http_client=client,
    )
    with pytest.raises(ProviderError) as exc_info:
        await provider.create_conference(
            ProviderCreateParams(conference_id="c", first_party="+91111", second_party="+91222")
        )
    assert exc_info.value.status_code == 401


async def test_maqsam_capabilities_and_unsupported_operations():
    provider = MaqsamConferenceProvider(base_url="mq.maqsam.com", access_key_id="K", access_secret="S")
    caps = provider.capabilities()
    assert caps.mix_minus_verified is None
    assert caps.supports_metadata is False
    assert caps.supports_third_party_join is False
    assert caps.supports_participant_mute is False
    assert caps.supports_confirm_prompt is True
    assert caps.confirm_digit == "1"

    with pytest.raises(CapabilityNotSupportedError):
        await provider.add_participant("mq-1", phone="+919999999999", role=ParticipantRole.HUMAN)
    with pytest.raises(CapabilityNotSupportedError):
        await provider.set_participant_mute("mq-1", leg_id="first-party", muted=True)
    with pytest.raises(CapabilityNotSupportedError):
        await provider.remove_participant("mq-1", leg_id="first-party")
    with pytest.raises(CapabilityNotSupportedError):
        await provider.hangup_conference("mq-1")
