"""FastAPI application for the standalone conferencing service."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
from datetime import datetime
from typing import Any, AsyncIterator, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from .config import Settings, settings as default_settings
from .models import (
    AddParticipantRequest,
    ConferenceRecord,
    ConferenceStatus,
    CorrelationLookupResponse,
    CreateConferenceRequest,
    HandoffRequest,
    MuteRequest,
    UaeLeadTriggerRequest,
)
from .providers import (
    CapabilityNotSupportedError,
    ConferenceProvider,
    MaqsamConferenceProvider,
    ProviderError,
    SimulatedConferenceProvider,
)
from .routing import UaeLeadRouter
from .service import (
    ConferenceNotFoundError,
    ConferenceService,
    InvalidConferenceStateError,
    SlackReplySender,
    WebhookSender,
)
from .slack import extract_lead_from_slack_event, verify_slack_signature
from .store import (
    ConferenceStore,
    DidPoolExhaustedError,
    DidPoolManager,
    InMemoryConferenceStore,
    RedisConferenceStore,
)

logger = logging.getLogger("conferencing.app")


def _extract_api_token(request: Request) -> str:
    auth = (request.headers.get("authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return (request.headers.get("x-api-key") or "").strip()


async def _read_webhook_params(request: Request) -> dict[str, Any]:
    params: dict[str, Any] = dict(request.query_params)
    if request.method == "POST":
        with contextlib.suppress(Exception):
            form = await request.form()
            params.update({k: v for k, v in form.items()})
        if not params or set(params) <= {"secret"}:
            with contextlib.suppress(Exception):
                body = await request.json()
                if isinstance(body, dict):
                    params.update(body)
    return params


def create_app(
    *,
    app_settings: Optional[Settings] = None,
    store: Optional[ConferenceStore] = None,
    did_pool: Optional[DidPoolManager] = None,
    providers: Optional[dict[str, ConferenceProvider]] = None,
    webhook_sender: Optional[WebhookSender] = None,
    uae_lead_router: Optional[UaeLeadRouter] = None,
    slack_reply_sender: Optional[SlackReplySender] = None,
    enable_reaper: bool = True,
) -> FastAPI:
    cfg = app_settings or default_settings

    resolved_store = store or (
        RedisConferenceStore(cfg.redis_url) if cfg.redis_url else InMemoryConferenceStore()
    )
    resolved_pool = did_pool or DidPoolManager(
        pool_numbers=cfg.parsed_did_pool(),
        pool_by_agent=cfg.parsed_did_pool_by_agent(),
        redis_url=cfg.redis_url,
    )
    resolved_providers: dict[str, ConferenceProvider] = providers or {
        "maqsam": MaqsamConferenceProvider(
            base_url=cfg.maqsam_base_url,
            access_key_id=cfg.maqsam_access_key_id,
            access_secret=cfg.maqsam_access_secret,
            timeout_seconds=cfg.maqsam_timeout_seconds,
        ),
        "simulated": SimulatedConferenceProvider(),
    }

    service = ConferenceService(
        settings=cfg,
        store=resolved_store,
        did_pool=resolved_pool,
        providers=resolved_providers,
        webhook_sender=webhook_sender,
        uae_lead_router=uae_lead_router,
        slack_reply_sender=slack_reply_sender,
    )

    async def _require_api_auth(request: Request) -> None:
        expected = (cfg.api_token or "").strip()
        if not expected:
            return
        provided = _extract_api_token(request)
        if not provided or not secrets.compare_digest(provided, expected):
            raise HTTPException(status_code=401, detail="Invalid or missing API token")

    def _verify_webhook_secret(params: dict[str, Any], request: Request) -> None:
        expected = cfg.effective_webhook_secret
        if not expected:
            return
        provided = str(params.get("secret") or request.headers.get("x-webhook-secret") or "").strip()
        if not provided or not secrets.compare_digest(provided, expected):
            raise HTTPException(status_code=401, detail="Invalid or missing webhook secret")

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if not (cfg.api_token or "").strip():
            logger.warning("[auth] API_TOKEN not set — control API is unauthenticated (dev mode)")
        reaper_task: Optional[asyncio.Task[None]] = None
        if enable_reaper and cfg.reaper_interval_seconds > 0:
            async def _reaper_loop() -> None:
                while True:
                    await asyncio.sleep(cfg.reaper_interval_seconds)
                    with contextlib.suppress(Exception):
                        swept = await service.reap_abandoned_leases()
                        if swept:
                            logger.warning("[reaper] Swept %d abandoned conference lease(s)", swept)

            reaper_task = asyncio.create_task(_reaper_loop())
        try:
            yield
        finally:
            if reaper_task:
                reaper_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await reaper_task
            await resolved_store.close()
            await resolved_pool.close()

    app = FastAPI(
        title="Conferencing Service",
        version="0.1.0",
        description=(
            "Standalone conferencing bridge dialing leg A (voice agent DID / sales agent), "
            "leg B (lead), and optional leg C (human handoff / muted supervisor)."
        ),
        lifespan=lifespan,
    )
    app.state.service = service
    app.state.did_pool = resolved_pool
    app.state.store = resolved_store
    app.state.settings = cfg

    # ── Exception Handlers ───────────────────────────────────────────────────

    @app.exception_handler(DidPoolExhaustedError)
    async def _handle_pool_exhausted(_req: Request, exc: DidPoolExhaustedError) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": str(exc), "code": "did_pool_exhausted"})

    @app.exception_handler(CapabilityNotSupportedError)
    async def _handle_unsupported(_req: Request, exc: CapabilityNotSupportedError) -> JSONResponse:
        return JSONResponse(status_code=501, content={"detail": str(exc), "code": "capability_not_supported"})

    @app.exception_handler(ConferenceNotFoundError)
    async def _handle_not_found(_req: Request, exc: ConferenceNotFoundError) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @app.exception_handler(InvalidConferenceStateError)
    async def _handle_invalid_state(_req: Request, exc: InvalidConferenceStateError) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(ProviderError)
    async def _handle_provider_error(_req: Request, exc: ProviderError) -> JSONResponse:
        status = exc.status_code if exc.status_code in (400, 401, 404, 409, 503) else 502
        return JSONResponse(
            status_code=status,
            content={"detail": str(exc), "provider_response": exc.response_body},
        )

    @app.exception_handler(ValueError)
    async def _handle_value_error(_req: Request, exc: ValueError) -> JSONResponse:
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    # ── Health & Diagnostics ─────────────────────────────────────────────────

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "default_provider": cfg.default_provider,
            "correlation_mode": cfg.correlation_mode,
            "pacer_lead_target_ms": cfg.conference_pacer_lead_ms,
            "did_pool": await resolved_pool.status(),
            "providers": service.list_capabilities(),
        }

    @app.get("/v1/providers", dependencies=[Depends(_require_api_auth)])
    async def list_providers() -> dict[str, Any]:
        return {"default": cfg.default_provider, "providers": service.list_capabilities()}

    @app.get("/v1/pool", dependencies=[Depends(_require_api_auth)])
    async def pool_status() -> dict[str, Any]:
        return await resolved_pool.status()

    # ── Conference Lifecycle API ─────────────────────────────────────────────

    @app.post("/v1/conferences", status_code=201, response_model=ConferenceRecord, dependencies=[Depends(_require_api_auth)])
    async def create_conference(req: CreateConferenceRequest) -> ConferenceRecord:
        return await service.create_conference(req)

    @app.get("/v1/conferences", response_model=list[ConferenceRecord], dependencies=[Depends(_require_api_auth)])
    async def list_conferences(
        status: Optional[ConferenceStatus] = Query(default=None),
        agent_id: Optional[str] = Query(default=None),
        lead_phone: Optional[str] = Query(default=None),
    ) -> list[ConferenceRecord]:
        return await service.list_conferences(status=status, agent_id=agent_id, lead_phone=lead_phone)

    @app.get(
        "/v1/conferences/lookup",
        response_model=CorrelationLookupResponse,
        dependencies=[Depends(_require_api_auth)],
    )
    async def lookup_by_did(did: str = Query(..., min_length=4)) -> CorrelationLookupResponse:
        """Look up active lead context for an inbound leg A arriving on a pooled DID."""
        return await service.lookup_by_did(did)

    @app.get("/v1/conferences/{conference_id}", response_model=ConferenceRecord, dependencies=[Depends(_require_api_auth)])
    async def get_conference(conference_id: str) -> ConferenceRecord:
        return await service.get_conference(conference_id)

    @app.post("/v1/conferences/{conference_id}/participants", status_code=201, dependencies=[Depends(_require_api_auth)])
    async def add_participant(conference_id: str, req: AddParticipantRequest) -> dict[str, Any]:
        record, leg = await service.add_participant(conference_id, req)
        return {"leg": leg.model_dump(), "conference": record.model_dump()}

    @app.post("/v1/conferences/{conference_id}/handoff", dependencies=[Depends(_require_api_auth)])
    async def handoff_to_human(conference_id: str, req: HandoffRequest) -> dict[str, Any]:
        return await service.handoff_to_human(conference_id, req)

    @app.post(
        "/v1/conferences/{conference_id}/participants/{leg_id}/mute",
        response_model=ConferenceRecord,
        dependencies=[Depends(_require_api_auth)],
    )
    async def set_mute(conference_id: str, leg_id: str, req: MuteRequest) -> ConferenceRecord:
        return await service.set_participant_mute(conference_id, leg_id, muted=req.muted)

    @app.delete(
        "/v1/conferences/{conference_id}/participants/{leg_id}",
        response_model=ConferenceRecord,
        dependencies=[Depends(_require_api_auth)],
    )
    async def remove_participant(conference_id: str, leg_id: str) -> ConferenceRecord:
        return await service.remove_participant(conference_id, leg_id)

    @app.post(
        "/v1/conferences/{conference_id}/hangup",
        response_model=ConferenceRecord,
        dependencies=[Depends(_require_api_auth)],
    )
    async def hangup_conference(
        conference_id: str,
        force_release: bool = Query(default=False, description="Force local termination & DID release if provider lacks hangup API"),
    ) -> ConferenceRecord:
        return await service.hangup_conference(conference_id, force_release=force_release)

    # ── Provider & Slack Webhooks ────────────────────────────────────────────

    @app.api_route("/v1/webhooks/maqsam/conference", methods=["POST", "GET"])
    async def maqsam_conference_webhook(request: Request) -> dict[str, Any]:
        params = await _read_webhook_params(request)
        _verify_webhook_secret(params, request)
        return await service.handle_maqsam_callback(params)

    # ── UAE Meta Leads Trigger & Slack Bot Integration ───────────────────────

    @app.get("/v1/leads/uae/routing-preview", dependencies=[Depends(_require_api_auth)])
    async def preview_uae_routing(at_iso: Optional[str] = Query(default=None)) -> dict[str, Any]:
        eval_dt = datetime.fromisoformat(at_iso) if at_iso else None
        decision = service.preview_uae_lead_routing(now=eval_dt)
        return {
            "should_call": decision.should_call,
            "window": decision.window,
            "local_time_ist": decision.local_time_iso,
            "reason": decision.reason,
            "primary_agent": (
                {"label": decision.primary.label, "phone": decision.primary.phone}
                if decision.primary
                else None
            ),
            "fallback_agent": (
                {"label": decision.fallback.label, "phone": decision.fallback.phone}
                if decision.fallback
                else None
            ),
        }

    @app.post("/v1/leads/uae", dependencies=[Depends(_require_api_auth)])
    async def trigger_uae_lead(req: UaeLeadTriggerRequest) -> JSONResponse:
        result = await service.trigger_uae_meta_lead(req)
        status_code = 201 if result.get("triggered") else 200
        return JSONResponse(status_code=status_code, content=result)

    @app.post("/v1/webhooks/slack/events")
    async def slack_events_webhook(request: Request) -> JSONResponse:
        raw_body = await request.body()
        if cfg.slack_signing_secret:
            ts = request.headers.get("x-slack-request-timestamp", "")
            sig = request.headers.get("x-slack-signature", "")
            if not verify_slack_signature(
                signing_secret=cfg.slack_signing_secret,
                timestamp=ts,
                signature=sig,
                raw_body=raw_body,
            ):
                raise HTTPException(status_code=401, detail="Invalid Slack signature")

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid JSON body: {exc}") from exc

        msg_type = payload.get("type")
        if msg_type == "url_verification":
            return JSONResponse(content={"challenge": payload.get("challenge", "")})

        if msg_type != "event_callback":
            return JSONResponse(content={"ok": True, "ignored": True, "type": msg_type})

        event = payload.get("event") or {}
        extracted = extract_lead_from_slack_event(
            event,
            allowed_channel_id=cfg.slack_uae_leads_channel_id,
            ignore_bot_id=cfg.slack_bot_id,
        )
        if not extracted:
            return JSONResponse(content={"ok": True, "triggered": False, "reason": "no_lead_detected"})

        event_id = str(payload.get("event_id") or "").strip()
        dedupe_key = (
            f"slack:{event_id}"
            if event_id
            else f"slack:{extracted.channel}:{extracted.message_ts}"
        )
        result = await service.trigger_uae_meta_lead(
            UaeLeadTriggerRequest(
                phone=extracted.lead_phone,
                lead_id=event_id or extracted.message_ts or None,
                name=extracted.name,
                clinic=extracted.clinic,
                city=extracted.city,
                source="slack-uae-meta-leads",
                ad_variant="clinica-uae",
                slack_channel=extracted.channel,
                slack_thread_ts=extracted.message_ts,
            ),
            dedupe_key=dedupe_key,
        )
        return JSONResponse(content={"ok": True, **result})

    return app


app = create_app()
