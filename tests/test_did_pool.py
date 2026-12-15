"""Tests for DidPoolManager: atomic leases, format tolerance, owner checks, and reaping."""

from __future__ import annotations

import asyncio
import time

import pytest

from app.store import DidPoolExhaustedError, DidPoolManager


async def test_reserve_and_format_tolerant_lookup():
    pool = DidPoolManager(pool_numbers=["+918047361551", "+918047361552"])
    lease = await pool.reserve(
        conference_id="conf_1",
        agent_id="kavya",
        lead_phone="+919876543210",
        variables={"lead_name": "Asha", "loan_id": "L-42"},
    )
    assert lease.did == "+918047361551"

    # Inbound webhooks may deliver STD leading-0, 10-digit, or bare 91-prefixed forms
    for variant in ("+918047361551", "918047361551", "08047361551", "8047361551"):
        found = await pool.lookup_by_did(variant)
        assert found is not None
        assert found.conference_id == "conf_1"
        assert found.variables["lead_name"] == "Asha"

    assert await pool.lookup_by_did("+918047361552") is None


async def test_per_agent_pool_isolation_and_exhaustion():
    pool = DidPoolManager(
        pool_numbers=["+918000000001"],
        pool_by_agent={"sales-a": ["+918011111111"]},
    )
    lease = await pool.reserve(conference_id="c1", agent_id="sales-a", lead_phone="+919999999999")
    assert lease.did == "+918011111111"

    with pytest.raises(DidPoolExhaustedError):
        await pool.reserve(conference_id="c2", agent_id="sales-a", lead_phone="+919999999998")

    # Different agent falls back to global pool cleanly
    other = await pool.reserve(conference_id="c3", agent_id="other", lead_phone="+919999999997")
    assert other.did == "+918000000001"


async def test_owner_checked_release_prevents_stale_release():
    pool = DidPoolManager(pool_numbers=["+918047361551"])
    await pool.reserve(conference_id="old_call", agent_id="a1", lead_phone="+91111")
    assert await pool.release("+918047361551", conference_id="old_call") is True

    # New call acquires the same DID
    await pool.reserve(conference_id="new_call", agent_id="a1", lead_phone="+91222")

    # Late callback from old_call must NOT release new_call's lease
    assert await pool.release("+918047361551", conference_id="old_call") is False
    still_leased = await pool.lookup_by_did("08047361551")
    assert still_leased is not None
    assert still_leased.conference_id == "new_call"


async def test_concurrent_reservations_never_double_lease():
    pool = DidPoolManager(pool_numbers=["+918047361551", "+918047361552", "+918047361553"])

    async def _try_reserve(i: int):
        try:
            lease = await pool.reserve(
                conference_id=f"c_{i}",
                agent_id="a1",
                lead_phone=f"+91999999000{i}",
            )
            return lease.did
        except DidPoolExhaustedError:
            return None

    results = await asyncio.gather(*[_try_reserve(i) for i in range(8)])
    acquired = [r for r in results if r is not None]
    assert len(acquired) == 3
    assert len(set(acquired)) == 3


async def test_reap_expired_releases_abandoned_leases():
    pool = DidPoolManager(pool_numbers=["+918047361551"])
    await pool.reserve(conference_id="abandoned", agent_id="a1", lead_phone="+91111", ttl_seconds=10)

    evicted = await pool.reap_expired(now_epoch=time.time() + 20)
    assert len(evicted) == 1
    assert evicted[0].conference_id == "abandoned"

    # DID is immediately reusable
    reacquired = await pool.reserve(conference_id="fresh", agent_id="a1", lead_phone="+91222")
    assert reacquired.did == "+918047361551"
