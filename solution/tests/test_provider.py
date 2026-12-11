"""Provider client and signatures, against httpx.MockTransport (no network)."""
import json

import httpx
import pytest

from solution.config import load_webhook_secret
from solution.provider.client import ProviderClient, classify_place_response, rejection_error
from solution.provider.outcomes import Accepted, NotPlaced, Rejected, Unknown
from solution.provider.signature import sign, verify

SECRET = "whsec_au_assignment_local"


def test_webhook_secret_loaded_from_fixture():
    assert load_webhook_secret() == SECRET


# ----------------------------------------------------------------- signatures
def test_signature_round_trip_over_raw_bytes():
    raw = b'{"request_id":"c:l:1","status":"busy"}'
    assert verify(SECRET, raw, sign(SECRET, raw))
    assert verify(SECRET, raw, sign(SECRET, raw).upper())


def test_signature_over_differently_formatted_json_is_rejected():
    """Same JSON value, different bytes: proves verification is over raw bytes, not a
    re-serialised parse."""
    signed = json.dumps({"status": "busy", "request_id": "c:l:1"}, separators=(",", ":")).encode()
    sent = json.dumps({"status": "busy", "request_id": "c:l:1"}, indent=2).encode()
    assert json.loads(signed) == json.loads(sent)
    assert not verify(SECRET, sent, sign(SECRET, signed))


@pytest.mark.parametrize("sig", [None, "", "deadbeef"])
def test_missing_or_wrong_signature_is_rejected(sig):
    assert not verify(SECRET, b"{}", sig)


# ----------------------------------------------------------------- classification
@pytest.mark.parametrize("status, body, expected", [
    (201, {"call_sid": "CA1"}, Accepted("CA1", 201)),
    (200, {"call_sid": "CA1"}, Accepted("CA1", 200)),
    (503, {"error": "service_unavailable"}, NotPlaced(503)),
    (504, {"error": "upstream_timeout"}, Unknown(504, "upstream_timeout")),
    (500, "oops", Unknown(500, "http_500")),
])
def test_classify(status, body, expected):
    assert classify_place_response(status, body) == expected


def test_reject_shape_is_a_violation():
    out = classify_place_response(422, {"error": "retry_too_early", "detail": "earliest=x"})
    assert out == Rejected("retry_too_early", "earliest=x", 422,
                           {"error": "retry_too_early", "detail": "earliest=x"})
    assert out.is_violation


@pytest.mark.parametrize("status, error", [(409, "concurrent_dial_same_phone"),
                                           (429, "tenant_concurrency_exceeded")])
def test_409_and_429_are_violations(status, error):
    assert classify_place_response(status, {"error": error, "detail": "d"}).is_violation


def test_http_exception_shape_is_not_a_violation():
    """unknown_lead is a 422 too, but recorded by HTTPException, not reject()."""
    out = classify_place_response(422, {"detail": {"error": "unknown_lead"}})
    assert out.error == "unknown_lead" and not out.is_violation


def test_unparseable_rejection():
    assert rejection_error("<html>") == ("unparseable_rejection", "<html>")


# ----------------------------------------------------------------- client over MockTransport
async def _client(handler):
    return ProviderClient("http://provider", transport=httpx.MockTransport(handler))


@pytest.mark.anyio
async def test_place_call_sends_the_contract_payload():
    seen = {}

    def handler(request):
        seen.update(json.loads(request.content))
        return httpx.Response(201, json={"call_sid": "CA42"})
    client = await _client(handler)
    out = await client.place_call("c:l:1", "c", "l", "+911", "http://cb")
    assert out == Accepted("CA42", 201)
    assert seen == {"request_id": "c:l:1", "campaign_id": "c", "lead_id": "l", "phone": "+911",
                    "callback_url": "http://cb"}
    await client.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("exc", [httpx.ReadTimeout("t"), httpx.ConnectError("c")])
async def test_no_response_is_unknown_with_no_http_status(exc):
    def handler(request):
        raise exc
    client = await _client(handler)
    out = await client.place_call("c:l:1", "c", "l", "+911", "http://cb")
    assert isinstance(out, Unknown) and out.http_status is None
    await client.aclose()


@pytest.mark.anyio
async def test_lookup_404_is_none_and_200_is_the_call():
    def handler(request):
        if request.url.params["request_id"] == "missing":
            return httpx.Response(404, json={"detail": {"error": "not_found"}})
        return httpx.Response(200, json={"call_sid": "CA1", "state": "active"})
    client = await _client(handler)
    assert await client.lookup("missing") is None
    assert (await client.lookup("c:l:1"))["state"] == "active"
    await client.aclose()
