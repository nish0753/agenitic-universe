"""Loader tests against the LITERAL fixture files (read-only, offline)."""
import json
import shutil
from collections import Counter
from datetime import time, timedelta

import pytest

from solution.config import DEFAULT_CAMPAIGNS, ConfigError, fixtures_hash, load_leads, load_rules
from solution.tests.conftest import ist, make_rules

FIXTURES = DEFAULT_CAMPAIGNS.parent


# ----------------------------------------------------------------- rules from the real file
def test_retry_policy_keys_are_stripped_to_call_statuses():
    rules = load_rules()
    assert rules.retry.minutes_after("no_answer") == 60
    assert rules.retry.minutes_after("busy") == 60
    assert rules.retry.minutes_after("failed") == 15
    assert rules.retry.minutes_after("no_answer_minutes") is None


def test_windows_limits_and_attempts():
    rules = load_rules()
    renewals = rules.campaign("c_acme_renewals")
    assert (renewals.window.start, renewals.window.end) == (time(10, 0), time(19, 0))
    assert renewals.window.days == {"mon", "tue", "wed", "thu", "fri", "sat"}
    assert rules.campaign("c_zen_winback").window.days == {"mon", "tue", "wed", "thu", "fri"}
    assert rules.regulatory.days is None
    assert (rules.regulatory.start, rules.regulatory.end) == (time(9, 0), time(21, 0))
    assert rules.tenants["acme_insurance"].max_concurrent_calls == 4
    assert rules.tenants["zen_retail"].max_concurrent_calls == 3
    assert {c.max_attempts for c in rules.campaigns.values()} == {3}


def test_timezone_is_ist():
    rules = load_rules()
    assert ist(12, 17, 30).astimezone(rules.tz).utcoffset() == timedelta(hours=5, minutes=30)


def test_hand_built_test_rules_mirror_the_real_file():
    """conftest.make_rules is used by every domain test; it must not drift from the file."""
    real, hand = load_rules(), make_rules()
    assert real.campaigns == hand.campaigns
    assert real.tenants == hand.tenants
    assert real.regulatory == hand.regulatory
    assert dict(real.retry.wait_minutes) == dict(hand.retry.wait_minutes)


# ----------------------------------------------------------------- leads from the real files
def test_two_hundred_leads_in_the_expected_split():
    leads = load_leads()
    assert len(leads) == 200
    assert Counter(l.campaign_id for l in leads) == {
        "c_acme_renewals": 70, "c_acme_feedback": 60, "c_zen_winback": 70}


def test_fifteen_phones_shared_by_the_acme_campaigns_and_none_across_tenants():
    leads = load_leads()
    phones = lambda cid: {l.phone for l in leads if l.campaign_id == cid}
    assert len(phones("c_acme_renewals") & phones("c_acme_feedback")) == 15
    assert not phones("c_zen_winback") & (phones("c_acme_renewals") | phones("c_acme_feedback"))


def test_phones_are_verbatim():
    first = next(l for l in load_leads() if l.lead_id == "ren_0001")
    assert first.phone == "+916588139986"


# ----------------------------------------------------------------- hash
def _copy_fixtures(dest):
    shutil.copytree(FIXTURES, dest)
    return dest / "campaigns.json"


def test_hash_is_stable_and_independent_of_location(tmp_path):
    a, b = _copy_fixtures(tmp_path / "a"), _copy_fixtures(tmp_path / "b")
    assert fixtures_hash() == fixtures_hash(a) == fixtures_hash(b)


def test_hash_changes_when_a_lead_changes(tmp_path):
    path = _copy_fixtures(tmp_path / "f")
    before = fixtures_hash(path)
    csv_path = path.parent / "leads_c_zen_winback.csv"
    csv_path.write_text(csv_path.read_text().replace("+917401376156", "+917401376157"))
    assert fixtures_hash(path) != before


def test_hash_ignores_rule_changes(tmp_path):
    path = _copy_fixtures(tmp_path / "f")
    before = fixtures_hash(path)
    cfg = json.loads(path.read_text())
    cfg["campaigns"][0]["window"]["end"] = "18:00"
    path.write_text(json.dumps(cfg))
    assert fixtures_hash(path) == before


# ----------------------------------------------------------------- bad input
def test_unknown_tenant_is_rejected(tmp_path):
    path = _copy_fixtures(tmp_path / "f")
    cfg = json.loads(path.read_text())
    cfg["campaigns"][0]["tenant_id"] = "nobody"
    path.write_text(json.dumps(cfg))
    with pytest.raises(ConfigError, match="unknown tenant"):
        load_rules(path)


def test_retry_key_without_suffix_is_rejected(tmp_path):
    path = _copy_fixtures(tmp_path / "f")
    cfg = json.loads(path.read_text())
    cfg["retry_policy"] = {"no_answer": 60}
    path.write_text(json.dumps(cfg))
    with pytest.raises(ConfigError, match="_minutes"):
        load_rules(path)


def test_duplicate_lead_id_is_rejected(tmp_path):
    path = _copy_fixtures(tmp_path / "f")
    csv_path = path.parent / "leads_c_acme_feedback.csv"
    lines = csv_path.read_text().splitlines()
    csv_path.write_text("\n".join(lines + [lines[1]]) + "\n")
    with pytest.raises(ConfigError, match="duplicate lead_id"):
        load_leads(path)


def test_missing_phone_column_is_rejected(tmp_path):
    path = _copy_fixtures(tmp_path / "f")
    (path.parent / "leads_c_acme_feedback.csv").write_text("lead_id,customer_name\nfb_1,X\n")
    with pytest.raises(ConfigError, match="missing columns"):
        load_leads(path)
