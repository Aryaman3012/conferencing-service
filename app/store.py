"""State persistence (in-memory & Redis) and atomic DID pool correlation.

See docs/conferencing-service-design.md §3 ("Correlation"):
  - Providers that cannot attach arbitrary metadata to leg A require a DID pool:
    one distinct DID reserved per concurrent call, mapped to lead context until
    the call finishes (or its safety-net TTL lapses for abandoned calls).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any, Optional

from .models import ConferenceRecord, ConferenceStatus, DidLease

logger = logging.getLogger("conferencing.store")


class DidPoolExhaustedError(RuntimeError):
    """Raised when every DID in the configured pool is currently leased."""


def normalize_digits(phone: str) -> str:
    """Strip everything except digits (E.164 without leading '+')."""
    return re.sub(r"\D", "", (phone or "").strip())


def canonical_did_key(phone: str) -> str:
    """Canonical digits key tolerant of common Indian & international formats.

    Matches voice_backend/app/phone_number_store.py so an inbound webhook
    reporting '08047361551' resolves a lease created for '+918047361551'.
    """
    digits = normalize_digits(phone)
    if not digits:
        return ""
    if len(digits) == 10:
        return f"91{digits}"
    if len(digits) == 11 and digits.startswith("0"):
        return f"91{digits[1:]}"
    if len(digits) == 13 and digits.startswith("091"):
        return digits[1:]
    return digits


# ── Conference Store ─────────────────────────────────────────────────────────

class ConferenceStore:
    """Abstract async store for conference records & webhook dedupe claims."""

    async def save(self, record: ConferenceRecord) -> None:
        raise NotImplementedError

    async def get(self, conference_id: str) -> Optional[ConferenceRecord]:
        raise NotImplementedError

    async def get_by_provider_id(self, provider_conference_id: str) -> Optional[ConferenceRecord]:
        raise NotImplementedError

    async def list_conferences(
        self,
        *,
        status: Optional[ConferenceStatus] = None,
        agent_id: Optional[str] = None,
        lead_phone: Optional[str] = None,
    ) -> list[ConferenceRecord]:
        raise NotImplementedError

    async def try_claim_event(self, conference_id: str, event_key: str, ttl_seconds: int = 600) -> bool:
        """Atomically claim an event key once (returns False on duplicate)."""
        raise NotImplementedError

    async def close(self) -> None:
        pass


class InMemoryConferenceStore(ConferenceStore):
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._by_id: dict[str, ConferenceRecord] = {}
        self._provider_index: dict[str, str] = {}
        self._claims: dict[str, float] = {}

    async def save(self, record: ConferenceRecord) -> None:
        async with self._lock:
            self._by_id[record.conference_id] = record.model_copy(deep=True)
            if record.provider_conference_id:
                self._provider_index[record.provider_conference_id] = record.conference_id

    async def get(self, conference_id: str) -> Optional[ConferenceRecord]:
        async with self._lock:
            rec = self._by_id.get(conference_id)
            return rec.model_copy(deep=True) if rec else None

    async def get_by_provider_id(self, provider_conference_id: str) -> Optional[ConferenceRecord]:
        async with self._lock:
            conf_id = self._provider_index.get(provider_conference_id)
            if not conf_id:
                return None
            rec = self._by_id.get(conf_id)
            return rec.model_copy(deep=True) if rec else None

    async def list_conferences(
        self,
        *,
        status: Optional[ConferenceStatus] = None,
        agent_id: Optional[str] = None,
        lead_phone: Optional[str] = None,
    ) -> list[ConferenceRecord]:
        target_lead = normalize_digits(lead_phone) if lead_phone else ""
        async with self._lock:
            results: list[ConferenceRecord] = []
            for rec in self._by_id.values():
                if status and rec.status != status:
                    continue
                if agent_id and rec.agent_id != agent_id:
                    continue
                if target_lead and normalize_digits(rec.lead_phone) != target_lead:
                    continue
                results.append(rec.model_copy(deep=True))
            results.sort(key=lambda r: r.created_at, reverse=True)
            return results

    async def try_claim_event(self, conference_id: str, event_key: str, ttl_seconds: int = 600) -> bool:
        now = time.monotonic()
        key = f"{conference_id}:{event_key}"
        async with self._lock:
            # Opportunistic expiry cleanup
            expired = [k for k, exp in self._claims.items() if exp <= now]
            for k in expired:
                del self._claims[k]
            if key in self._claims:
                return False
            self._claims[key] = now + ttl_seconds
            return True


class RedisConferenceStore(ConferenceStore):
    """Redis-backed multi-pod store for conferences and dedupe claims."""

    _CONF_KEY = "conf:record:{}"
    _PROV_KEY = "conf:provider_idx:{}"
    _INDEX_SET = "conf:ids"
    _CLAIM_KEY = "conf:claim:{}:{}"
    _RECORD_TTL_SECONDS = 86400 * 7

    def __init__(self, redis_url: str) -> None:
        import redis.asyncio as aioredis

        self._client = aioredis.from_url(redis_url, decode_responses=True)

    async def save(self, record: ConferenceRecord) -> None:
        payload = record.model_dump_json()
        async with self._client.pipeline(transaction=True) as pipe:
            pipe.set(self._CONF_KEY.format(record.conference_id), payload, ex=self._RECORD_TTL_SECONDS)
            pipe.sadd(self._INDEX_SET, record.conference_id)
            if record.provider_conference_id:
                pipe.set(
                    self._PROV_KEY.format(record.provider_conference_id),
                    record.conference_id,
                    ex=self._RECORD_TTL_SECONDS,
                )
            await pipe.execute()

    async def get(self, conference_id: str) -> Optional[ConferenceRecord]:
        raw = await self._client.get(self._CONF_KEY.format(conference_id))
        return ConferenceRecord.model_validate_json(raw) if raw else None

    async def get_by_provider_id(self, provider_conference_id: str) -> Optional[ConferenceRecord]:
        conf_id = await self._client.get(self._PROV_KEY.format(provider_conference_id))
        if not conf_id:
            return None
        return await self.get(conf_id)

    async def list_conferences(
        self,
        *,
        status: Optional[ConferenceStatus] = None,
        agent_id: Optional[str] = None,
        lead_phone: Optional[str] = None,
    ) -> list[ConferenceRecord]:
        target_lead = normalize_digits(lead_phone) if lead_phone else ""
        ids = await self._client.smembers(self._INDEX_SET)
        results: list[ConferenceRecord] = []
        for conf_id in ids:
            rec = await self.get(conf_id)
            if not rec:
                await self._client.srem(self._INDEX_SET, conf_id)
                continue
            if status and rec.status != status:
                continue
            if agent_id and rec.agent_id != agent_id:
                continue
            if target_lead and normalize_digits(rec.lead_phone) != target_lead:
                continue
            results.append(rec)
        results.sort(key=lambda r: r.created_at, reverse=True)
        return results

    async def try_claim_event(self, conference_id: str, event_key: str, ttl_seconds: int = 600) -> bool:
        key = self._CLAIM_KEY.format(conference_id, event_key)
        claimed = await self._client.set(key, "1", ex=ttl_seconds, nx=True)
        return bool(claimed)

    async def close(self) -> None:
        await self._client.aclose()


# ── DID Pool Manager ─────────────────────────────────────────────────────────

class DidPoolManager:
    """Manages atomic DID leases for providers without per-leg metadata.

    Supports both a global pool (`pool_numbers`) and per-agent pools
    (`pool_by_agent`). When `redis_url` is set, reservations use Redis `SET NX EX`
    with owner-verified Lua release so concurrent pods never collide.
    """

    _LEASE_KEY = "conf:did_lease:{}"
    _RELEASE_LUA = """
    local raw = redis.call('GET', KEYS[1])
    if not raw then return 0 end
    if ARGV[1] == '' then
        redis.call('DEL', KEYS[1])
        return 1
    end
    local ok, parsed = pcall(cjson.decode, raw)
    if ok and parsed['conference_id'] == ARGV[1] then
        redis.call('DEL', KEYS[1])
        return 1
    end
    return 0
    """

    def __init__(
        self,
        *,
        pool_numbers: Optional[list[str]] = None,
        pool_by_agent: Optional[dict[str, list[str]]] = None,
        redis_url: str = "",
    ) -> None:
        self._global_pool: list[str] = [n.strip() for n in (pool_numbers or []) if n.strip()]
        self._agent_pools: dict[str, list[str]] = {
            agent: [n.strip() for n in nums if n.strip()]
            for agent, nums in (pool_by_agent or {}).items()
            if nums
        }
        self._lock = asyncio.Lock()
        self._leases: dict[str, DidLease] = {}
        self._redis = None
        if redis_url:
            import redis.asyncio as aioredis

            self._redis = aioredis.from_url(redis_url, decode_responses=True)

    def candidates_for_agent(self, agent_id: str) -> list[str]:
        if agent_id in self._agent_pools:
            return list(self._agent_pools[agent_id])
        return list(self._global_pool)

    def all_configured_dids(self) -> list[str]:
        seen: dict[str, str] = {}
        for num in self._global_pool:
            seen.setdefault(canonical_did_key(num), num)
        for nums in self._agent_pools.values():
            for num in nums:
                seen.setdefault(canonical_did_key(num), num)
        return list(seen.values())

    async def reserve(
        self,
        *,
        conference_id: str,
        agent_id: str,
        lead_phone: str,
        variables: Optional[dict[str, Any]] = None,
        custom_args: Optional[dict[str, Any]] = None,
        preferred_did: Optional[str] = None,
        ttl_seconds: int = 1800,
    ) -> DidLease:
        """Atomically reserve one DID and bind lead context to it."""
        if preferred_did:
            candidates = [preferred_did.strip()]
        else:
            candidates = self.candidates_for_agent(agent_id)
        if not candidates:
            raise DidPoolExhaustedError(
                f"No DID pool numbers configured for agent_id={agent_id!r}. "
                "Set DID_POOL_NUMBERS / DID_POOL_BY_AGENT or pass agent_did explicitly."
            )

        now = time.time()
        expires_at = now + ttl_seconds

        if self._redis is not None:
            for did in candidates:
                key = self._LEASE_KEY.format(canonical_did_key(did))
                lease = DidLease(
                    did=did,
                    conference_id=conference_id,
                    agent_id=agent_id,
                    lead_phone=lead_phone,
                    variables=dict(variables or {}),
                    custom_args=dict(custom_args or {}),
                    expires_at_epoch=expires_at,
                )
                acquired = await self._redis.set(key, lease.model_dump_json(), ex=ttl_seconds, nx=True)
                if acquired:
                    return lease
            raise DidPoolExhaustedError(
                f"All {len(candidates)} DID(s) for agent_id={agent_id!r} are currently leased."
            )

        async with self._lock:
            self._evict_expired_locked(now)
            for did in candidates:
                canon = canonical_did_key(did)
                if canon not in self._leases:
                    lease = DidLease(
                        did=did,
                        conference_id=conference_id,
                        agent_id=agent_id,
                        lead_phone=lead_phone,
                        variables=dict(variables or {}),
                        custom_args=dict(custom_args or {}),
                        expires_at_epoch=expires_at,
                    )
                    self._leases[canon] = lease
                    return lease.model_copy(deep=True)
            raise DidPoolExhaustedError(
                f"All {len(candidates)} DID(s) for agent_id={agent_id!r} are currently leased."
            )

    async def lookup_by_did(self, did: str) -> Optional[DidLease]:
        """Resolve an inbound call's dialled DID to its active conference lease."""
        canon = canonical_did_key(did)
        if not canon:
            return None
        if self._redis is not None:
            raw = await self._redis.get(self._LEASE_KEY.format(canon))
            return DidLease.model_validate_json(raw) if raw else None

        now = time.time()
        async with self._lock:
            self._evict_expired_locked(now)
            lease = self._leases.get(canon)
            return lease.model_copy(deep=True) if lease else None

    async def release(self, did: str, *, conference_id: Optional[str] = None) -> bool:
        """Release a leased DID. When conference_id is given, only release if owned by it."""
        canon = canonical_did_key(did)
        if not canon:
            return False
        if self._redis is not None:
            res = await self._redis.eval(self._RELEASE_LUA, 1, self._LEASE_KEY.format(canon), conference_id or "")
            return bool(res)

        async with self._lock:
            lease = self._leases.get(canon)
            if not lease:
                return False
            if conference_id and lease.conference_id != conference_id:
                logger.warning(
                    "[did_pool] Ignoring stale release of %s by %s (owned by %s)",
                    did,
                    conference_id,
                    lease.conference_id,
                )
                return False
            del self._leases[canon]
            return True

    async def reap_expired(self, *, now_epoch: Optional[float] = None) -> list[DidLease]:
        """Remove expired leases (in-memory backend; Redis expires automatically via EX)."""
        if self._redis is not None:
            return []
        now = time.time() if now_epoch is None else now_epoch
        async with self._lock:
            return self._evict_expired_locked(now)

    def _evict_expired_locked(self, now_epoch: float) -> list[DidLease]:
        expired_keys = [k for k, lease in self._leases.items() if lease.expires_at_epoch <= now_epoch]
        evicted: list[DidLease] = []
        for k in expired_keys:
            evicted.append(self._leases.pop(k))
        return evicted

    async def status(self) -> dict[str, Any]:
        """Snapshot of pool capacity and active leases for health & debugging."""
        configured = self.all_configured_dids()
        active: list[dict[str, Any]] = []
        if self._redis is not None:
            for did in configured:
                lease = await self.lookup_by_did(did)
                if lease:
                    active.append(lease.model_dump())
        else:
            now = time.time()
            async with self._lock:
                self._evict_expired_locked(now)
                active = [lease.model_dump() for lease in self._leases.values()]

        leased_keys = {canonical_did_key(item["did"]) for item in active}
        available = [d for d in configured if canonical_did_key(d) not in leased_keys]
        return {
            "total_configured": len(configured),
            "leased_count": len(active),
            "available_count": len(available),
            "available_dids": available,
            "active_leases": active,
        }

    async def close(self) -> None:
        if self._redis is not None:
            await self._redis.aclose()
