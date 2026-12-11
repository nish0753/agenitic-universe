"""Async HTTP client for the provider. Returns typed outcomes, never raw responses.

POST timeout (10 s) is well above the provider's deliberate 2 s sleep before some 504s,
so a slow-but-answered request is classified from its response, not as a timeout.
"""
from __future__ import annotations

from typing import Any

import httpx

from solution.provider.outcomes import Accepted, NotPlaced, PlaceOutcome, Rejected, Unknown

POST_TIMEOUT_S = 10.0
DEFAULT_TIMEOUT_S = 5.0


class ProviderError(RuntimeError):
    """A non-dialling call (clock, lookup) got an unexpected response."""


def _json(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except ValueError:
        return resp.text


def rejection_error(body: Any) -> tuple[str, Any]:
    """(error, detail) from either body shape:
    reject():       {"error": "<kind>", "detail": "<string>"}
    HTTPException:  {"detail": {"error": "<kind>", ...}}"""
    if isinstance(body, dict):
        if isinstance(body.get("error"), str):
            return body["error"], body.get("detail")
        inner = body.get("detail")
        if isinstance(inner, dict) and isinstance(inner.get("error"), str):
            return inner["error"], inner
    return "unparseable_rejection", body


def classify_place_response(status: int, body: Any) -> PlaceOutcome:
    if status in (200, 201):
        return Accepted(call_sid=body["call_sid"], http_status=status)
    if status == 503:
        return NotPlaced(http_status=503)
    if 400 <= status < 500:
        error, detail = rejection_error(body)
        return Rejected(error=error, detail=detail, http_status=status, body=body)
    # 504, and any other 5xx: the handler may have registered the call. Pessimistic.
    return Unknown(http_status=status, reason="upstream_timeout" if status == 504 else f"http_{status}")


class ProviderClient:
    def __init__(self, base_url: str, transport: httpx.AsyncBaseTransport | None = None):
        self._http = httpx.AsyncClient(base_url=base_url, transport=transport, timeout=DEFAULT_TIMEOUT_S)

    async def get_clock(self) -> dict:
        resp = await self._http.get("/v1/clock")
        if resp.status_code != 200:
            raise ProviderError(f"GET /v1/clock -> {resp.status_code}")
        return resp.json()

    async def place_call(self, request_id: str, campaign_id: str, lead_id: str, phone: str,
                         callback_url: str) -> PlaceOutcome:
        payload = {"request_id": request_id, "campaign_id": campaign_id, "lead_id": lead_id,
                   "phone": phone, "callback_url": callback_url}
        try:
            resp = await self._http.post("/v1/calls", json=payload, timeout=POST_TIMEOUT_S)
        except httpx.TimeoutException:
            return Unknown(http_status=None, reason="timeout")
        except httpx.TransportError as exc:
            # Even a connect error is treated as ambiguous: http_status=None makes a later
            # 404 untrusted until a re-POST of the same request_id settles it.
            return Unknown(http_status=None, reason=f"transport:{type(exc).__name__}")
        return classify_place_response(resp.status_code, _json(resp))

    async def lookup(self, request_id: str) -> dict | None:
        """GET /v1/calls?request_id=  ->  the call (dict) or None on 404. (Used from step 4.)"""
        resp = await self._http.get("/v1/calls", params={"request_id": request_id})
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise ProviderError(f"lookup {request_id} -> {resp.status_code}")
        return resp.json()

    async def get_call(self, call_sid: str) -> dict | None:
        """GET /v1/calls/{call_sid} -> the call or None on 404. Only for the
        concurrent_dial_same_phone correction: its detail names the holder by call_sid."""
        resp = await self._http.get(f"/v1/calls/{call_sid}")
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise ProviderError(f"get_call {call_sid} -> {resp.status_code}")
        return resp.json()

    async def aclose(self) -> None:
        await self._http.aclose()
