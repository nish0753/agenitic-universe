"""The webhook route, driven in-loop over httpx.ASGITransport (never TestClient)."""
import io
import json

import httpx
import pytest

from solution.config import fixtures_hash, load_leads, load_rules, load_webhook_secret
from solution.provider.client import ProviderClient
from solution.provider.signature import sign
from solution.runtime.context import EXIT_STRICT, Runtime
from solution.runtime.log import JsonLogger
from solution.runtime.progress import snapshot
from solution.runtime.webhook import STATUS_PATH, WEBHOOK_PATH, create_app
from solution.store.db import connect
from solution.store.loader import load_fixtures
from solution.store.queries import journal_counts
from solution.store.writes import claim_attempt
from solution.tests.conftest import ist

pytestmark = pytest.mark.anyio
RULES = load_rules()
SECRET = load_webhook_secret()
NOW = ist(12, 17, 30)


@pytest.fixture
def ctx(tmp_path):
    conn = connect(tmp_path / "d.sqlite")
    load_fixtures(conn, load_leads(), fixtures_hash())
    out = io.StringIO()
    rt = Runtime(conn=conn, rules=RULES,
                 client=ProviderClient("http://p", transport=httpx.MockTransport(lambda r: httpx.Response(500))),
                 log=JsonLogger(out, sim_now=lambda: NOW), sim_now=lambda: NOW,
                 webhook_secret=SECRET, callback_url="http://cb")
    rt.out = out
    yield rt
    conn.close()


def _body(rid, status="busy", disposition=None, callback_at=None):
    return {"event": "call.completed", "call_sid": "CA1", "request_id": rid,
            "campaign_id": rid.split(":")[0], "lead_id": rid.split(":")[1], "phone": "+91",
            "status": status, "disposition": disposition, "callback_at": callback_at,
            "started_at": "2026-11-12T17:30:00+05:30", "ended_at": "2026-11-12T17:31:00+05:30",
            "duration_sec": 0}


async def _post(ctx, raw: bytes, sig: str | None):
    headers = {"Content-Type": "application/json"} | ({"X-AU-Signature": sig} if sig else {})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(create_app(ctx)), base_url="http://t") as c:
        return await c.post(WEBHOOK_PATH, content=raw, headers=headers)


def _signed(body):
    raw = json.dumps(body).encode()
    return raw, sign(SECRET, raw)


def _lead_state(ctx, cid, lid):
    return ctx.conn.execute("SELECT state FROM leads WHERE campaign_id=? AND lead_id=?", (cid, lid)).fetchone()[0]


async def test_valid_webhook_applies_the_result(ctx):
    rid = claim_attempt(ctx.conn, "c_acme_renewals", "ren_0001", RULES, NOW).request_id
    resp = await _post(ctx, *_signed(_body(rid)))
    assert resp.status_code == 200
    assert _lead_state(ctx, "c_acme_renewals", "ren_0001") == "retry_wait"
    assert journal_counts(ctx.conn)["webhook_applied"] == 1


async def test_duplicate_delivery_replies_200_and_changes_nothing(ctx):
    rid = claim_attempt(ctx.conn, "c_acme_renewals", "ren_0001", RULES, NOW).request_id
    raw, sig = _signed(_body(rid))
    await _post(ctx, raw, sig)
    resp = await _post(ctx, raw, sig)
    assert resp.status_code == 200
    counts = journal_counts(ctx.conn)
    assert (counts["webhook_applied"], counts["webhook_duplicate"]) == (1, 1)


async def test_body_signed_over_different_formatting_is_rejected(ctx):
    rid = claim_attempt(ctx.conn, "c_acme_renewals", "ren_0001", RULES, NOW).request_id
    body = _body(rid)
    compact = json.dumps(body, separators=(",", ":")).encode()
    pretty = json.dumps(body, indent=2).encode()
    resp = await _post(ctx, pretty, sign(SECRET, compact))
    assert resp.status_code == 401
    assert _lead_state(ctx, "c_acme_renewals", "ren_0001") == "pending"
    assert journal_counts(ctx.conn)["webhook_bad_signature"] == 1


async def test_missing_signature_is_rejected(ctx):
    raw, _ = _signed(_body("c_acme_renewals:ren_0001:1"))
    assert (await _post(ctx, raw, None)).status_code == 401


async def test_unknown_request_id_replies_200(ctx):
    resp = await _post(ctx, *_signed(_body("c_acme_renewals:ren_0001:7")))
    assert resp.status_code == 200
    assert journal_counts(ctx.conn)["webhook_unknown_request"] == 1


async def test_unparseable_signed_body_is_400(ctx):
    raw = b'{"request_id": "x"}'
    assert (await _post(ctx, raw, sign(SECRET, raw))).status_code == 400


async def test_unrecognised_result_replies_200_and_aborts_only_under_strict(ctx):
    rid = claim_attempt(ctx.conn, "c_acme_renewals", "ren_0001", RULES, NOW).request_id
    resp = await _post(ctx, *_signed(_body(rid, "completed", "voicemail")))
    assert resp.status_code == 200 and not ctx.stop.is_set()
    assert _lead_state(ctx, "c_acme_renewals", "ren_0001") == "completed"

    ctx.strict = True
    rid2 = claim_attempt(ctx.conn, "c_acme_renewals", "ren_0002", RULES, NOW).request_id
    resp = await _post(ctx, *_signed(_body(rid2, "completed", "voicemail")))
    assert resp.status_code == 200
    assert ctx.stop.is_set() and ctx.exit_code == EXIT_STRICT


async def test_status_endpoint_matches_progress_snapshot(ctx):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(create_app(ctx)), base_url="http://t"
    ) as client:
        response = await client.get(STATUS_PATH)

    assert response.status_code == 200
    assert response.json() == snapshot(ctx.conn, NOW, RULES)


async def test_log_lines_carry_ids(ctx):
    rid = claim_attempt(ctx.conn, "c_acme_renewals", "ren_0001", RULES, NOW).request_id
    await _post(ctx, *_signed(_body(rid)))
    line = [json.loads(l) for l in ctx.out.getvalue().splitlines() if '"call_ended"' in l][0]
    assert (line["request_id"], line["campaign_id"], line["lead_id"]) == (rid, "c_acme_renewals", "ren_0001")
    assert line["lead_state"] == "retry_wait" and line["sim_now"].startswith("2026-11-12T17:30")


async def test_status_endpoint_returns_the_snapshot(ctx):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(create_app(ctx)), base_url="http://t") as c:
        r = await c.get("/status")
    assert r.status_code == 200
    assert {"campaigns", "journal", "blocked_by", "live_attempts"} <= set(r.json())
