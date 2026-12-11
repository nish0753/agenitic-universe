"""An offline stand-in for the mock provider, for end-to-end tests on a manual clock.

Independent of solution.domain on purpose: windows, retry waits and every other check
are re-derived here from the raw campaigns.json, with ZERO grace (stricter than the
mock's 120 s). Any rejection it issues is recorded as a violation, exactly like the
mock's reject(). Calls end when the test advances the clock past their end time;
results are then delivered as signed webhooks to our real FastAPI app over ASGI.

Chaos (step 4), all rates x `chaos`, seeded, mirroring the mock's injections:
  503 5%, 504 before registering 2%, 504 AFTER registering 4%, webhook lost 3%,
  webhook duplicated 10%; plus POST timeouts before / after registering 1% each (the
  mock can't produce these, our client must survive them). Lookups by request_id and by
  call_sid answer like the mock's (`state`, and `result` once ended).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import random
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import httpx

from solution.config import DEFAULT_CAMPAIGNS, load_leads

IST = timezone(timedelta(hours=5, minutes=30))
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
TERMINAL = {"interested", "not_interested", "wrong_number", "dnd"}
OUTCOMES = ([("completed", "interested")] * 25 + [("completed", "not_interested")] * 15
            + [("completed", "callback_requested")] * 20 + [("completed", "dnd")] * 5
            + [("completed", "wrong_number")] * 5 + [("no_answer", None)] * 15
            + [("busy", None)] * 10 + [("failed", None)] * 5)


def _hm(s):
    h, m = s.split(":")
    return int(h), int(m)


def _inside(t, start, end, days):
    lt = t.astimezone(IST)
    if days is not None and DAYS[lt.weekday()] not in days:
        return False
    s = lt.replace(hour=_hm(start)[0], minute=_hm(start)[1], second=0, microsecond=0)
    e = lt.replace(hour=_hm(end)[0], minute=_hm(end)[1], second=0, microsecond=0)
    return s <= lt < e


@dataclass
class FakeCall:
    sid: str
    rid: str
    cid: str
    lid: str
    tenant: str
    phone: str
    status: str
    disposition: str | None
    created: datetime
    ends: datetime
    callback_at: datetime | None = None
    ended: bool = False

    def body(self) -> dict:
        return {"event": "call.completed", "call_sid": self.sid, "request_id": self.rid,
                "tenant_id": self.tenant, "campaign_id": self.cid, "lead_id": self.lid,
                "phone": self.phone, "status": self.status, "disposition": self.disposition,
                "callback_at": self.callback_at.isoformat() if self.callback_at else None,
                "started_at": self.created.isoformat(), "ended_at": self.ends.isoformat(),
                "duration_sec": 0}


@dataclass
class FakeProvider:
    clock: object                       # callable -> tz-aware datetime
    cfg: dict = field(default_factory=lambda: json.loads(DEFAULT_CAMPAIGNS.read_text()))
    calls: dict = field(default_factory=dict)       # rid -> FakeCall
    attempts: Counter = field(default_factory=Counter)
    last_end: dict = field(default_factory=dict)
    terminal: dict = field(default_factory=dict)
    dnd: set = field(default_factory=set)
    violations: list = field(default_factory=list)
    max_seen: Counter = field(default_factory=Counter)
    chaos: float = 0.0
    seed: int = 7
    stats: Counter = field(default_factory=Counter)

    def __post_init__(self):
        self.rng = random.Random(self.seed)
        self.campaigns = {c["campaign_id"]: c for c in self.cfg["campaigns"]}
        self.limits = {t["tenant_id"]: t["max_concurrent_calls"] for t in self.cfg["tenants"]}
        self.leads = {(l.campaign_id, l.lead_id): l.phone for l in load_leads()}

    # ------------------------------------------------------------------ helpers
    def active(self):
        return [c for c in self.calls.values() if not c.ended]

    def _roll(self, p: float) -> bool:
        return self.rng.random() < p * self.chaos

    def public(self, c: FakeCall) -> dict:
        d = {"call_sid": c.sid, "request_id": c.rid, "campaign_id": c.cid, "lead_id": c.lid,
             "state": "ended" if c.ended else "active", "created_at": c.created.isoformat()}
        if c.ended:
            d["result"] = c.body()
        return d

    def _reject(self, code, kind, cid, lid, detail):
        self.violations.append({"type": kind, "campaign_id": cid, "lead_id": lid, "detail": detail})
        return httpx.Response(code, json={"error": kind, "detail": detail})

    # ------------------------------------------------------------------ transport
    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/v1/clock":
            return httpx.Response(200, json={"sim_now": self.clock().isoformat(), "speed": 600.0,
                                             "sim_epoch": self.cfg["sim_start"], "real_epoch": 1.0})
        if request.method == "GET" and request.url.path == "/v1/calls":
            c = self.calls.get(request.url.params["request_id"])
            self.stats["lookups"] += 1
            return httpx.Response(200, json=self.public(c)) if c else \
                httpx.Response(404, json={"detail": {"error": "not_found"}})
        if request.method == "GET" and request.url.path.startswith("/v1/calls/"):
            sid = request.url.path.rsplit("/", 1)[1]
            c = next((c for c in self.calls.values() if c.sid == sid), None)
            return httpx.Response(200, json=self.public(c)) if c else httpx.Response(404, json={})
        assert request.method == "POST" and request.url.path == "/v1/calls", request.url
        b = json.loads(request.content)
        rid, cid, lid, phone = b["request_id"], b["campaign_id"], b["lead_id"], b["phone"]
        if rid in self.calls:                                   # idempotent replay
            self.stats["replays"] += 1
            return httpx.Response(200, json=self.public(self.calls[rid]))
        if self._roll(0.05):
            self.stats["503"] += 1
            return httpx.Response(503, json={"error": "service_unavailable", "retryable": True})
        if self._roll(0.02):
            self.stats["504_pre"] += 1
            return httpx.Response(504, json={"error": "upstream_timeout", "detail": "outcome unknown"})
        if self._roll(0.01):
            self.stats["timeout_pre"] += 1
            raise httpx.ReadTimeout("fake: provider never answered (not registered)")
        camp = self.campaigns.get(cid)
        if not camp or self.leads.get((cid, lid)) != phone:
            return httpx.Response(422, json={"detail": {"error": "unknown_lead"}})
        now, key, tenant = self.clock(), (cid, lid), camp["tenant_id"]
        rw, w = self.cfg["regulatory_window"], camp["window"]
        if not (_inside(now, rw["start"], rw["end"], None) and _inside(now, w["start"], w["end"], w["days"])):
            return self._reject(422, "outside_calling_window", cid, lid, now.isoformat())
        if phone in self.dnd:
            return self._reject(422, "dnd_violation", cid, lid, phone)
        if key in self.terminal:
            return self._reject(422, "dial_after_terminal", cid, lid, self.terminal[key])
        if self.attempts[key] >= camp["max_attempts"]:
            return self._reject(422, "max_attempts_exceeded", cid, lid, str(self.attempts[key]))
        if any(c.phone == phone for c in self.active()):
            return self._reject(409, "concurrent_dial_same_phone", cid, lid, phone)
        if sum(c.tenant == tenant for c in self.active()) >= self.limits[tenant]:
            return self._reject(429, "tenant_concurrency_exceeded", cid, lid, tenant)
        last = self.last_end.get(key)
        if last is not None:
            if last.status in ("no_answer", "busy", "failed"):
                earliest = last.ends + timedelta(minutes=self.cfg["retry_policy"][f"{last.status}_minutes"])
                if now < earliest:
                    return self._reject(422, "retry_too_early", cid, lid, earliest.isoformat())
            if last.disposition == "callback_requested" and now < last.callback_at:
                return self._reject(422, "callback_too_early", cid, lid, last.callback_at.isoformat())

        self.attempts[key] += 1
        h = int(hashlib.sha256(rid.encode()).hexdigest(), 16)
        status, disp = OUTCOMES[h % len(OUTCOMES)]
        ends = now + timedelta(minutes=1 + h % 5)
        call = FakeCall(sid=f"CA{h % 10**12:012d}", rid=rid, cid=cid, lid=lid, tenant=tenant, phone=phone,
                        status=status, disposition=disp, created=now, ends=ends)
        if disp == "callback_requested":
            call.callback_at = (ends + timedelta(minutes=30 + h % 211)).replace(second=0, microsecond=0)
        self.calls[rid] = call
        self.max_seen[tenant] = max(self.max_seen[tenant], sum(c.tenant == tenant for c in self.active()))
        if self._roll(0.04):
            self.stats["504_post"] += 1
            return httpx.Response(504, json={"error": "upstream_timeout", "detail": "outcome unknown"})
        if self._roll(0.01):
            self.stats["timeout_post"] += 1
            raise httpx.ReadTimeout("fake: registered, but the reply never arrived")
        return httpx.Response(201, json=self.public(call))

    # ------------------------------------------------------------------ time passes
    async def end_due_calls(self, app, secret: str) -> int:
        """End every call whose end time has passed and deliver its webhook to `app`."""
        due = sorted((c for c in self.active() if c.ends <= self.clock()), key=lambda c: c.ends)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://dispatcher") as http:
            for c in due:
                c.ended = True
                key = (c.cid, c.lid)
                self.last_end[key] = c
                if c.disposition in TERMINAL:
                    self.terminal[key] = c.disposition
                if c.disposition == "dnd":
                    self.dnd.add(c.phone)
                if self._roll(0.03):
                    self.stats["webhook_lost"] += 1
                    continue
                raw = json.dumps(c.body()).encode()
                sig = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
                for _ in range(2 if self._roll(0.10) else 1):
                    r = await http.post("/webhooks/telephony", content=raw,
                                        headers={"Content-Type": "application/json", "X-AU-Signature": sig})
                    assert r.status_code == 200, r.text
                    self.stats["webhook_delivered"] += 1
        return len(due)

    def expected_leads(self) -> list[list]:
        """Same derivation as the mock's /admin/leads, as final_state.csv rows."""
        rows = []
        for (cid, lid), phone in sorted(self.leads.items()):
            key, last = (cid, lid), self.last_end.get((cid, lid))
            if key in self.terminal:
                state = "completed"
            elif self.attempts[key] >= self.campaigns[cid]["max_attempts"]:
                state = "exhausted"
            elif phone in self.dnd:
                state = "dnd_blocked"
            else:
                state = "incomplete"
            rows.append([cid, lid, state, str(self.attempts[key]),
                         last.status if last else "", (last.disposition or "") if last else ""])
        return rows
