"""End-to-end API & orchestration tests covering Maqsam and 3-party conference flows."""

from __future__ import annotations

import time
from unittest.mock import AsyncMock, MagicMock

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.providers.maqsam import MaqsamConferenceProvider
from app.providers.simulated import SimulatedConferenceProvider
from app.store import DidPoolManager, InMemoryConferenceStore


def _make_maqsam_app(
    *,
    maqsam_responses: list[tuple[int, str]],
    pool_numbers: list[str] | None = None,
    api_token: str = "",
    webhook_secret: str = "wh-secret",
    simulated_provider: SimulatedConferenceProvider | None = None,
):
    call_log: list[dict] = []
    idx = {"n": 0}

    async def _post(url, data=None, auth=None):
        i = min(idx["n"], len(maqsam_responses) - 1)
        idx["n"] += 1
        status, text = maqsam_responses[i]
        call_log.append({"url": url, "data": dict(data or {}), "auth": auth})
        resp = MagicMock()
        resp.status_code = status
        resp.text = text
        resp.is_success = 200 <= status < 300
        return resp

    http_client = MagicMock()
    http_client.post = AsyncMock(side_effect=_post)

    webhooks_sent: list[tuple[str, dict]] = []

    async def _capture_webhook(url: str, payload: dict) -> bool:
        webhooks_sent.append((url, payload))
        return True

    cfg = Settings(
        api_token=api_token,
        public_url="https://conf.example.com",
        webhook_secret=webhook_secret,
        default_provider="maqsam",
        maqsam_base_url="mq.maqsam.com",
        maqsam_access_key_id="KEY_ID",
        maqsam_access_secret="KEY_SECRET",
        maqsam_default_confirm_url="https://cdn.example.com/press1.mp3",
        did_lease_ttl_seconds=60,
    )
    maqsam = MaqsamConferenceProvider(
        base_url=cfg.maqsam_base_url,
        access_key_id=cfg.maqsam_access_key_id,
        access_secret=cfg.maqsam_access_secret,
        http_client=http_client,
    )
    sim = simulated_provider or SimulatedConferenceProvider()
    pool = DidPoolManager(pool_numbers=pool_numbers or ["+918047361551", "+918047361552"])
    store = InMemoryConferenceStore()

    app = create_app(
        app_settings=cfg,
        store=store,
        did_pool=pool,
        providers={"maqsam": maqsam, "simulated": sim},
        webhook_sender=_capture_webhook,
        enable_reaper=False,
    )
    return app, call_log, webhooks_sent, sim


# ── Maqsam Conferencing Lifecycle ────────────────────────────────────────────

def test_maqsam_full_lifecycle_press1_bridge_and_did_release():
    app, call_log, webhooks_sent, _ = _make_maqsam_app(maqsam_responses=[(200, "mq-conf-001")])

    with TestClient(app) as client:
        # 1. CRM triggers conference (auto correlation picks did_pool for Maqsam)
        r = client.post(
            "/v1/conferences",
            json={
                "agent_id": "kavya",
                "lead_phone": "+919876543210",
                "variables": {"lead_name": "Rohan", "campaign": "inbound-web"},
                "webhook_url": "https://crm.example.com/hooks/conf",
            },
        )
        assert r.status_code == 201, r.text
        conf = r.json()
        conf_id = conf["conference_id"]
        assert conf["provider"] == "maqsam"
        assert conf["provider_conference_id"] == "mq-conf-001"
        assert conf["correlation_mode"] == "did_pool"
        assert conf["agent_did"] == "+918047361551"

        # Verify exact form payload sent to Maqsam
        assert len(call_log) == 1
        sent = call_log[0]["data"]
        assert sent["FirstParty"] == "918047361551"
        assert sent["SecondParty"] == "919876543210"
        assert sent["ConfirmUrl"] == "https://cdn.example.com/press1.mp3"
        assert sent["CallbackUrl"] == "https://conf.example.com/v1/webhooks/maqsam/conference?secret=wh-secret"

        # 2. Voice backend receives inbound call on DID (STD format) and resolves lead context
        lookup = client.get("/v1/conferences/lookup", params={"did": "08047361551"})
        assert lookup.status_code == 200
        lbody = lookup.json()
        assert lbody["found"] is True
        assert lbody["conference_id"] == conf_id
        assert lbody["variables"]["lead_name"] == "Rohan"

        # 3. Maqsam state machine webhooks arrive
        cb_url = "/v1/webhooks/maqsam/conference?secret=wh-secret"

        # Bad secret rejected
        bad = client.post(
            "/v1/webhooks/maqsam/conference?secret=wrong",
            data={"ConferenceId": "mq-conf-001", "Event": "starting"},
        )
        assert bad.status_code == 401

        transitions = [
            {
                "ConferenceId": "mq-conf-001",
                "Event": "first-party-connected",
                "FromState": "awaiting-first-party",
                "ToState": "awaiting-first-party-confirmation",
                "FirstPartyConnected": "true",
                "SecondPartyConnected": "false",
                "FirstPartyTrials": "1",
                "SecondPartyTrials": "0",
            },
            {
                "ConferenceId": "mq-conf-001",
                "Event": "first_party_confirmed",  # underscore variant from Maqsam diagram
                "FromState": "awaiting_first_party_confirm",
                "ToState": "awaiting_second_party",
                "FirstPartyConnected": "true",
                "SecondPartyConnected": "false",
                "FirstPartyTrials": "1",
                "SecondPartyTrials": "0",
            },
            {
                "ConferenceId": "mq-conf-001",
                "Event": "second-party-connected",
                "FromState": "awaiting-second-party",
                "ToState": "in-conference",
                "FirstPartyConnected": "true",
                "SecondPartyConnected": "true",
                "FirstPartyTrials": "1",
                "SecondPartyTrials": "1",
            },
            {
                "ConferenceId": "mq-conf-001",
                "Event": "second-party-hangup",
                "FromState": "in-conference",
                "ToState": "closing",
                "FirstPartyConnected": "true",
                "SecondPartyConnected": "true",
                "FirstPartyTrials": "1",
                "SecondPartyTrials": "1",
                "RecordingUrl": "https://rec.maqsam.com/001.mp3",
                "ConferenceLength": "95.5",
            },
            {
                "ConferenceId": "mq-conf-001",
                "Event": "closed",
                "FromState": "closing",
                "ToState": "terminated",
                "FirstPartyConnected": "true",
                "SecondPartyConnected": "true",
                "FirstPartyTrials": "1",
                "SecondPartyTrials": "1",
                "RecordingUrl": "https://rec.maqsam.com/001.mp3",
                "ConferenceLength": "95.5",
            },
        ]
        for payload in transitions:
            cb_res = client.post(cb_url, data=payload)
            assert cb_res.status_code == 200
            assert cb_res.json()["ok"] is True

        # Duplicate terminal callback is idempotently ignored
        dup = client.post(cb_url, data=transitions[-1])
        assert dup.status_code == 200
        assert dup.json()["duplicate"] is True

        # 4. Inspect final conference state, latency metrics, recording, and DID release
        final = client.get(f"/v1/conferences/{conf_id}").json()
        assert final["status"] == "terminated"
        assert final["recording_url"] == "https://rec.maqsam.com/001.mp3"
        assert final["conference_length_seconds"] == 95.5
        assert final["metrics"]["dial_to_leg_a_connect_ms"] is not None
        assert final["metrics"]["leg_a_connect_to_confirm_ms"] is not None
        assert final["metrics"]["confirm_to_leg_b_connect_ms"] is not None
        assert final["metrics"]["dial_to_in_conference_ms"] is not None

        # DID released automatically on terminal callback
        after_lookup = client.get("/v1/conferences/lookup", params={"did": "+918047361551"}).json()
        assert after_lookup["found"] is False

        # Outbound webhooks forwarded (5 non-duplicate transitions)
        assert len(webhooks_sent) == 5
        assert webhooks_sent[-1][0] == "https://crm.example.com/hooks/conf"
        assert webhooks_sent[-1][1]["recording_url"] == "https://rec.maqsam.com/001.mp3"


def test_maqsam_agent_declines_press1_triggers_fallback_agent():
    app, call_log, _, _ = _make_maqsam_app(
        maqsam_responses=[(200, "mq-attempt-1"), (200, "mq-attempt-2")],
        pool_numbers=["+918047361551", "+918047361552"],
    )
    with TestClient(app) as client:
        r = client.post(
            "/v1/conferences",
            json={
                "agent_id": "sales-team",
                "agent_did": "+919000000001",
                "lead_phone": "+919876543210",
                "fallback_agents": ["+919000000002"],
            },
        )
        assert r.status_code == 201
        first_id = r.json()["conference_id"]

        # Agent #1 does not press 1
        cb = client.post(
            "/v1/webhooks/maqsam/conference?secret=wh-secret",
            data={
                "ConferenceId": "mq-attempt-1",
                "Event": "first-party-not-confirmed",
                "FromState": "awaiting-first-party-confirmation",
                "ToState": "terminated",
                "FirstPartyConnected": "true",
                "SecondPartyConnected": "false",
                "FirstPartyTrials": "1",
                "SecondPartyTrials": "0",
            },
        )
        assert cb.status_code == 200
        fb_id = cb.json()["fallback_conference_id"]
        assert fb_id is not None

        # Second Maqsam POST dialed fallback agent #2
        assert len(call_log) == 2
        assert call_log[1]["data"]["FirstParty"] == "919000000002"
        assert call_log[1]["data"]["SecondParty"] == "919876543210"

        first_rec = client.get(f"/v1/conferences/{first_id}").json()
        second_rec = client.get(f"/v1/conferences/{fb_id}").json()
        assert first_rec["fallback_conference_id"] == fb_id
        assert second_rec["parent_conference_id"] == first_id
        assert second_rec["fallback_index"] == 1


def test_maqsam_provider_error_rolls_back_did_and_pool_exhaustion_returns_503():
    app, _, _, _ = _make_maqsam_app(
        maqsam_responses=[(500, "Upstream error"), (200, "mq-ok-1")],
        pool_numbers=["+918047361551"],
    )
    with TestClient(app) as client:
        # First call fails on Maqsam -> DID MUST be returned to pool
        r1 = client.post("/v1/conferences", json={"agent_id": "a1", "lead_phone": "+919111111111"})
        assert r1.status_code == 502
        pool = client.get("/v1/pool").json()
        assert pool["available_count"] == 1

        # Second call succeeds and claims the sole DID
        r2 = client.post("/v1/conferences", json={"agent_id": "a1", "lead_phone": "+919222222222"})
        assert r2.status_code == 201
        conf_id = r2.json()["conference_id"]

        # Third concurrent call hits pool exhaustion -> 503 back-pressure
        r3 = client.post("/v1/conferences", json={"agent_id": "a1", "lead_phone": "+919333333333"})
        assert r3.status_code == 503
        assert r3.json()["code"] == "did_pool_exhausted"

        # Unsupported 3-party join & mute on Maqsam return explicit 501
        r_join = client.post(
            f"/v1/conferences/{conf_id}/participants",
            json={"phone": "+919444444444", "role": "human"},
        )
        assert r_join.status_code == 501
        assert r_join.json()["code"] == "capability_not_supported"

        r_mute = client.post(
            f"/v1/conferences/{conf_id}/participants/first-party/mute",
            json={"muted": True},
        )
        assert r_mute.status_code == 501

        # Regular hangup returns 501; force_release=true releases stuck DID cleanly
        assert client.post(f"/v1/conferences/{conf_id}/hangup").status_code == 501
        r_force = client.post(f"/v1/conferences/{conf_id}/hangup?force_release=true")
        assert r_force.status_code == 200
        assert r_force.json()["status"] == "terminated"
        assert client.get("/v1/pool").json()["available_count"] == 1


# ── 3-Party Conference Flows (Design Doc: Metadata, Warm Transfer, Supervisor, Barge-in Mute) ──

def test_simulated_metadata_correlation_unlimited_concurrency_on_single_did():
    sim = SimulatedConferenceProvider(supports_metadata=True)
    app, _, _, _ = _make_maqsam_app(maqsam_responses=[], pool_numbers=["+918047361551"], simulated_provider=sim)

    with TestClient(app) as client:
        # Three concurrent calls share the SAME single DID with metadata correlation
        confs = []
        for i in range(3):
            r = client.post(
                "/v1/conferences",
                json={
                    "provider": "simulated",
                    "agent_id": "kavya",
                    "agent_did": "+918047361551",
                    "lead_phone": f"+91987654320{i}",
                    "variables": {"lead_name": f"Lead-{i}"},
                },
            )
            assert r.status_code == 201
            body = r.json()
            assert body["correlation_mode"] == "metadata"
            assert body["status"] == "in_conference"
            confs.append(body)

        # Zero DID pool contention
        assert client.get("/v1/pool").json()["leased_count"] == 0
        # Leg A received lead metadata directly
        prov_conf = sim.conferences[confs[0]["provider_conference_id"]]
        assert prov_conf.legs["leg-a"].metadata["variables"] == {"lead_name": "Lead-0"}
        assert prov_conf.legs["leg-a"].metadata["pacer_lead_target_ms"] == 250


def test_warm_transfer_supervisor_listen_in_and_barge_in_mute():
    sim = SimulatedConferenceProvider(supports_metadata=True, mute_latency_ms=5.0)
    app, _, _, _ = _make_maqsam_app(maqsam_responses=[], simulated_provider=sim)

    with TestClient(app) as client:
        r = client.post(
            "/v1/conferences",
            json={
                "provider": "simulated",
                "agent_id": "kavya",
                "agent_did": "+918047361551",
                "lead_phone": "+919876543210",
            },
        )
        assert r.status_code == 201
        conf_id = r.json()["conference_id"]

        # 1. Barge-in mute on leg A records control RTT
        m1 = client.post(f"/v1/conferences/{conf_id}/participants/leg-a/mute", json={"muted": True})
        assert m1.status_code == 200
        assert m1.json()["metrics"]["last_mute_control_rtt_ms"] >= 4.0
        assert m1.json()["legs"][0]["muted"] is True

        m2 = client.post(f"/v1/conferences/{conf_id}/participants/leg-a/mute", json={"muted": False})
        assert m2.status_code == 200
        assert m2.json()["legs"][0]["muted"] is False

        # 2. Supervisor silent listen-in joins muted by default
        sup = client.post(
            f"/v1/conferences/{conf_id}/participants",
            json={"phone": "+919100000001", "role": "supervisor"},
        )
        assert sup.status_code == 201
        assert sup.json()["leg"]["role"] == "supervisor"
        assert sup.json()["leg"]["muted"] is True

        # 3. Warm human handoff (using voice_backend's streaming action payload shape!)
        ho = client.post(
            f"/v1/conferences/{conf_id}/handoff",
            json={
                "mode": "warm",
                "data": {"to_number": "+919200000002", "reason": "caller asked for manager"},
            },
        )
        assert ho.status_code == 200
        ho_body = ho.json()
        assert ho_body["handed_off"] is True
        assert ho_body["agent_removed"] is False  # warm: agent still present to brief human
        assert ho_body["leg_c"]["role"] == "human"
        assert ho_body["leg_c"]["muted"] is False

        # 4. Agent exits after warm handover — conference remains active for lead + human!
        rem = client.delete(f"/v1/conferences/{conf_id}/participants/leg-a")
        assert rem.status_code == 200
        rec = rem.json()
        assert rec["status"] == "in_conference"
        active_roles = {leg["role"] for leg in rec["legs"] if leg["connected"]}
        assert active_roles == {"lead", "human", "supervisor"}


def test_handoff_failure_preserves_agent_and_lead_call():
    sim = SimulatedConferenceProvider(unreachable_phones={"+919999999999"})
    app, _, _, _ = _make_maqsam_app(maqsam_responses=[], simulated_provider=sim)

    with TestClient(app) as client:
        r = client.post(
            "/v1/conferences",
            json={
                "provider": "simulated",
                "agent_id": "kavya",
                "agent_did": "+918047361551",
                "lead_phone": "+919876543210",
            },
        )
        conf_id = r.json()["conference_id"]

        ho = client.post(
            f"/v1/conferences/{conf_id}/handoff",
            json={"target_phone": "+919999999999", "mode": "cold", "reason": "escalation"},
        )
        assert ho.status_code == 200
        body = ho.json()
        assert body["handed_off"] is False
        assert body["conference_preserved"] is True

        # Neither agent nor lead was dropped
        rec = client.get(f"/v1/conferences/{conf_id}").json()
        assert rec["status"] == "in_conference"
        connected_ids = [leg["leg_id"] for leg in rec["legs"] if leg["connected"]]
        assert "leg-a" in connected_ids
        assert "leg-b" in connected_ids


def test_api_token_auth_and_abandoned_lease_reaper():
    app, _, webhooks_sent, _ = _make_maqsam_app(
        maqsam_responses=[(200, "mq-orphan-1")],
        pool_numbers=["+918047361551"],
        api_token="top-secret-token",
    )
    with TestClient(app) as client:
        # Health stays open; control API requires Bearer or X-API-Key
        assert client.get("/health").status_code == 200
        assert client.get("/v1/pool").status_code == 401
        assert client.get("/v1/pool", headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert client.get("/v1/pool", headers={"X-API-Key": "top-secret-token"}).status_code == 200

        headers = {"Authorization": "Bearer top-secret-token"}
        r = client.post(
            "/v1/conferences",
            headers=headers,
            json={
                "agent_id": "kavya",
                "lead_phone": "+919876543210",
                "webhook_url": "https://crm.example.com/hooks/conf",
            },
        )
        assert r.status_code == 201
        conf_id = r.json()["conference_id"]

        # Simulate abandoned call whose terminal webhook never arrives
        import asyncio

        swept = asyncio.run(app.state.service.reap_abandoned_leases(now_epoch=time.time() + 120))
        assert swept == 1

        rec = client.get(f"/v1/conferences/{conf_id}", headers=headers).json()
        assert rec["status"] == "failed"
        assert client.get("/v1/pool", headers=headers).json()["available_count"] == 1
        assert webhooks_sent[-1][1]["event"] == "conference.lease_expired_abandoned"
