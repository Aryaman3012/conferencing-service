# Conferencing Service

Standalone FastAPI service that dials leg A (voice agent DID or sales agent phone), dials leg B (lead), and bridges them in a conference — with correlation (`metadata` or `did_pool`), Maqsam `/v1/conferences` support (including press-`1` confirmation and next-agent fallback), and 3-party leg-C controls (human handoff, warm transfer, muted supervisor listen-in, and barge-in leg muting).

## Architecture

```text
CRM / Caller ──► POST /v1/conferences
                   ├─ Correlation: metadata on leg A (if supported) OR atomic DID pool lease
                   ├─ Leg A ──► Agent DID (answered as normal inbound call) or sales agent phone
                   ├─ [Optional ConfirmUrl: agent presses '1']
                   ├─ Leg B ──► Lead phone
                   └─ Leg C ──► Human handoff (warm/cold) or muted supervisor listen-in
```

### Provider Capabilities Matrix

| Capability | `maqsam` (`/v1/conferences`) | `simulated` (3-party reference) |
|---|---|---|
| Press-`1` confirmation (`ConfirmUrl`) | Yes (fixed to digit `1`) | Yes |
| Per-leg metadata on leg A | No (auto-uses DID pool) | Yes (single DID, unlimited concurrency) |
| 3rd participant join (leg C) | No (returns HTTP `501`) | Yes (human handoff / supervisor listen-in) |
| Per-participant mute/unmute | No (returns HTTP `501`) | Yes (measures control RTT in ms) |
| Remove single leg (warm transfer) | No (returns HTTP `501`) | Yes (agent exits, lead + human stay bridged) |
| Mix-minus verified | `null` (verify via live probe first!) | `true` |

## Quickstart

```bash
cd /Users/aryaman/Code/conferencing-service
cp .env.example .env
# Edit .env with your Maqsam credentials and DID_POOL_NUMBERS

uvicorn app.main:app --host 0.0.0.0 --port 8130 --reload
```

### Endpoints

- `GET /health` — health, provider capability matrix, DID pool snapshot, pacer lead target
- `GET /v1/providers` — provider capabilities
- `GET /v1/pool` — DID pool capacity & active leases
- `POST /v1/conferences` — create conference (leg A + leg B, optional `confirm_url` & `fallback_agents`)
- `GET /v1/conferences` / `GET /v1/conferences/{id}` — inspect conferences, timeline, latency metrics, `recording_url`
- `GET /v1/conferences/lookup?did=...` — resolve inbound leg-A DID to active lead `variables`
- `POST /v1/conferences/{id}/participants` — join leg C (`human` or muted `supervisor`)
- `POST /v1/conferences/{id}/handoff` — warm or cold human handoff (accepts `voice_backend` `handoff_to_human` payload too)
- `POST /v1/conferences/{id}/participants/{leg_id}/mute` — mute/unmute participant (tracks control RTT)
- `DELETE /v1/conferences/{id}/participants/{leg_id}` — remove leg (agent exit after warm handover)
- `POST /v1/conferences/{id}/hangup` — hang up conference (`?force_release=true` releases stuck DIDs)
- `POST /v1/webhooks/maqsam/conference` — Maqsam `CallbackUrl` receiver (`?secret=...`)

## Testing & Live Probe

```bash
# Run automated test suite
pytest -v

# Dry-run Maqsam payload validation without placing a call
python scripts/verify_maqsam_conference.py \
  --first-party +918047361551 \
  --second-party +919876543210 \
  --confirm-url https://example.com/press1.mp3 \
  --dry-run
```
