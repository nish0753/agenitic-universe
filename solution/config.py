"""Load campaigns.json and the lead CSVs into domain objects.

The ONLY place that knows the file formats. Everything downstream works on `Rules`
and `LeadRow`, so a requirement changed in campaigns.json flows through untouched.

- Rules are re-read on every start and never stored in the database.
- Phones are kept exactly as written: the provider looks leads up by exact string,
  so normalising could only turn a valid lead into `unknown_lead`.
- `customer_name` is dropped: nothing uses it.
- `window_grace_seconds` is deliberately ignored: it is the provider's skew tolerance,
  not budget for us (see project-overview.md, Ambiguities).
"""
from __future__ import annotations

import csv
import hashlib
import json
from dataclasses import dataclass
from datetime import time
from pathlib import Path
from zoneinfo import ZoneInfo

from solution.domain.models import Campaign, RetryPolicy, Rules, Settings, Tenant, Window

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CAMPAIGNS = REPO_ROOT / "assignment-b-workflow" / "fixtures" / "campaigns.json"

_MINUTES_SUFFIX = "_minutes"


class ConfigError(ValueError):
    """campaigns.json or a lead CSV is not what we expect."""


@dataclass(frozen=True)
class LeadRow:
    campaign_id: str
    lead_id: str
    phone: str  # verbatim from the CSV


# --------------------------------------------------------------------------- rules
def _hhmm(value: str) -> time:
    hours, minutes = value.split(":")
    return time(int(hours), int(minutes))


def _window(raw: dict) -> Window:
    days = raw.get("days")
    return Window(
        start=_hhmm(raw["start"]),
        end=_hhmm(raw["end"]),
        days=None if days is None else frozenset(d.lower() for d in days),
    )


def _retry_policy(raw: dict) -> RetryPolicy:
    """{"no_answer_minutes": 60, ...} -> {"no_answer": 60, ...} (keys are CallStatus values)."""
    waits = {}
    for key, minutes in raw.items():
        if not key.endswith(_MINUTES_SUFFIX):
            raise ConfigError(f"retry_policy key {key!r} must end with {_MINUTES_SUFFIX!r}")
        waits[key.removesuffix(_MINUTES_SUFFIX)] = int(minutes)
    return RetryPolicy(waits)


def _read_json(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load_rules(path: Path = DEFAULT_CAMPAIGNS, settings: Settings | None = None) -> Rules:
    cfg = _read_json(path)
    tenants = {t["tenant_id"]: Tenant(t["tenant_id"], int(t["max_concurrent_calls"]))
               for t in cfg["tenants"]}
    campaigns = {}
    for c in cfg["campaigns"]:
        if c["tenant_id"] not in tenants:
            raise ConfigError(f"campaign {c['campaign_id']} names unknown tenant {c['tenant_id']}")
        campaigns[c["campaign_id"]] = Campaign(
            campaign_id=c["campaign_id"],
            tenant_id=c["tenant_id"],
            window=_window(c["window"]),
            max_attempts=int(c["max_attempts"]),
        )
    return Rules(
        tz=ZoneInfo(cfg["timezone"]),
        regulatory=_window(cfg["regulatory_window"]),
        retry=_retry_policy(cfg["retry_policy"]),
        tenants=tenants,
        campaigns=campaigns,
        settings=settings or Settings(),
    )


def load_webhook_secret(path: Path = DEFAULT_CAMPAIGNS) -> str:
    """HMAC key for X-AU-Signature. A local fixture value, not a real credential."""
    secret = _read_json(path).get("webhook_secret")
    if not secret:
        raise ConfigError("campaigns.json has no webhook_secret")
    return secret


# --------------------------------------------------------------------------- leads
def _leads_files(path: Path) -> list[tuple[str, Path]]:
    """(campaign_id, leads CSV path) in campaign_id order; CSVs resolve next to campaigns.json."""
    cfg = _read_json(path)
    return sorted((c["campaign_id"], path.parent / c["leads_file"]) for c in cfg["campaigns"])


def load_leads(path: Path = DEFAULT_CAMPAIGNS) -> list[LeadRow]:
    rows: list[LeadRow] = []
    for campaign_id, csv_path in _leads_files(path):
        seen: set[str] = set()
        with open(csv_path, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            missing = {"lead_id", "phone"} - set(reader.fieldnames or ())
            if missing:
                raise ConfigError(f"{csv_path.name}: missing columns {sorted(missing)}")
            for line_no, rec in enumerate(reader, start=2):
                lead_id, phone = (rec["lead_id"] or "").strip(), (rec["phone"] or "").strip()
                if not lead_id or not phone:
                    raise ConfigError(f"{csv_path.name}:{line_no}: empty lead_id or phone")
                if lead_id in seen:
                    raise ConfigError(f"{csv_path.name}:{line_no}: duplicate lead_id {lead_id}")
                seen.add(lead_id)
                rows.append(LeadRow(campaign_id, lead_id, phone))
    return rows


def fixtures_hash(path: Path = DEFAULT_CAMPAIGNS) -> str:
    """SHA-256 of the lead data: each campaign_id, its leads filename and the file bytes,
    in campaign_id order. No absolute paths, so moving the repo does not change it.
    Rules are not hashed: they are re-read on every start."""
    digest = hashlib.sha256()
    for campaign_id, csv_path in _leads_files(path):
        for part in (campaign_id.encode(), csv_path.name.encode(), csv_path.read_bytes()):
            digest.update(part)
            digest.update(b"\0")
    return digest.hexdigest()
