"""POST /webhooks/telephony: the provider's result callback.

Order matters:
  1. read the RAW body and verify X-AU-Signature over those exact bytes  (401 if bad)
  2. parse
  3. under the DB lock, apply_result: one transaction ending the attempt, moving the
     lead, recording DND + fan-out, and journalling -- idempotent on duplicates
  4. reply 2xx -- also for duplicates, unknown request_ids and unrecognised results:
     the delivery was correct; our confusion is not the provider's to retry.

`async def` is required: FastAPI runs plain `def` routes in a worker thread, and the
SQLite connection belongs to the event-loop thread.
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from solution.domain.models import CallResult
from solution.provider.signature import verify
from solution.runtime.context import EXIT_STRICT, Runtime
from solution.runtime.progress import snapshot
from solution.store.db import transaction
from solution.store.queries import append_journal
from solution.store.writes import apply_result

WEBHOOK_PATH = "/webhooks/telephony"
STATUS_PATH = "/status"


def parse_result(body: dict[str, Any]) -> CallResult:
    callback_at = body.get("callback_at")
    return CallResult(
        status=body["status"],
        disposition=body.get("disposition"),
        ended_at=datetime.fromisoformat(body["ended_at"]),
        callback_at=datetime.fromisoformat(callback_at) if callback_at else None,
    )


def create_app(ctx: Runtime) -> FastAPI:
    app = FastAPI(title="Agentic Universe dispatcher", docs_url=None, redoc_url=None)

    @app.post(WEBHOOK_PATH)
    async def telephony(request: Request) -> JSONResponse:
        raw = await request.body()
        now = ctx.sim_now()
        if not verify(ctx.webhook_secret, raw, request.headers.get("X-AU-Signature")):
            async with ctx.lock:
                with transaction(ctx.conn):
                    append_journal(ctx.conn, now, "webhook_bad_signature", detail={"bytes": len(raw)})
            ctx.log.warning("webhook_bad_signature", bytes=len(raw))
            return JSONResponse({"error": "bad_signature"}, status_code=401)

        try:
            body = json.loads(raw)
            request_id = body["request_id"]
            result = parse_result(body)
        except (ValueError, KeyError, TypeError) as exc:
            ctx.log.error("webhook_unparseable", error=repr(exc), body=raw[:500].decode(errors="replace"))
            return JSONResponse({"error": "unparseable"}, status_code=400)

        async with ctx.lock:
            applied = apply_result(ctx.conn, request_id, result, body.get("call_sid"), now, ctx.rules)

        ids = dict(request_id=request_id, campaign_id=applied.campaign_id, lead_id=applied.lead_id)
        if applied.outcome == "unknown_request":
            ctx.log.warning("webhook_unknown_request", **ids, call_sid=body.get("call_sid"))
        elif applied.outcome == "duplicate":
            ctx.log.info("webhook_duplicate", **ids)
        else:
            t = applied.transition
            ctx.log.info("call_ended", **ids, status=result.status, disposition=result.disposition,
                         lead_state=t.state.value, ready_at=t.ready_at)
            for cid, lid in applied.dnd_blocked:
                ctx.log.info("lead_dnd_blocked", campaign_id=cid, lead_id=lid, phone_source=request_id)
            if t.anomaly:
                ctx.log.error("unrecognised_result", **ids, status=result.status,
                              disposition=result.disposition, body=body)
                if ctx.strict:
                    ctx.abort(EXIT_STRICT, "unrecognised_result", **ids, body=body)
        return JSONResponse({"ok": True})

    @app.get(STATUS_PATH)
    async def status() -> JSONResponse:
        # Read-only and synchronous within the loop thread: a consistent view, no lock.
        return JSONResponse(snapshot(ctx.conn, ctx.sim_now(), ctx.rules))

    return app
