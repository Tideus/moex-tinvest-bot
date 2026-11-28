import copy
import json
from datetime import datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest
from entry_compare import book, evaluate, plan, policy

AT = datetime.fromisoformat("2026-11-30T10:05:30+03:00")
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def cfg():
    return policy(json.loads((ROOT/"scripts/research/entry_compare.json").read_bytes()))


def quote(second, bid=100, ask=101, size=100, seq=None):
    at = AT + timedelta(seconds=second)
    return dict(seq=seq if seq is not None else int(second)+100, key=f"quote:{second}",
                kind="quote",
                digest=f"quote-hash:{second}", recorded_at=(at+timedelta(seconds=.2)).isoformat(),
                value=dict(symbol="SBER", source="T-Invest/read-only/REST", quality=[],
                           exchange_at=at.isoformat(), received_at=(at+timedelta(seconds=.1)
                                                                    ).isoformat(),
                           lot_size=10, tick_size="1", levels={
                               "bids": [dict(price=str(bid), lots=size)],
                               "asks": [dict(price=str(ask), lots=size)]}))


@pytest.fixture
def evidence():
    q = quote(-1, seq=2)
    calendar = dict(seq=1, digest="calendar-hash", kind="preflight", key="calendar:2026-11-30",
                    value={"receipts": [{
        "request": dict(host="apim.moex.com", path="/iss/calendars/stock/session.json",
                        method="GET", query={"date": ["2026-11-30"]}),
        "request_started_at": "2026-11-30T09:00:00+03:00",
        "received_at": "2026-11-30T09:00:01+03:00",
        "payload": {"session_schedule": {
            "columns": ["tradedate", "boardid", "secid", "type", "time_from", "time_till"],
            "data": [["2026-11-30", "TQBR", "", "system", "09:10:00", "18:54:59"],
                     ["2026-11-30", "TQBR", "", "system", "19:00:01", "23:49:59"]]}}}]})
    d = dict(seq=3, key="decision:test", digest="decision-hash", recorded_at=AT.isoformat(),
             value=dict(strategy="long:current", symbol="SBER", decision_at=AT.isoformat(),
                        state="passed", side="buy", commissioning=False,
                        quote_digest=q["digest"], quote=copy.deepcopy(q["value"]), reasons=[]))
    return d, q, calendar


def observations(*, bid=100, ask=101, size=100):
    return [quote(s, bid=bid, ask=ask, size=size) for s in range(12, 303, 10)] + [
        quote(3612, bid=105, ask=106)]


def result(cfg, evidence, quotes):
    return evaluate(plan(*evidence, cfg), quotes, cfg, AT+timedelta(seconds=4000))


def test_common_request_and_exit_costs(cfg, evidence):
    rows = observations()
    rows[1] = quote(22, bid=98, ask=99)
    r = result(cfg, evidence, rows)
    a, b = r["arms"]["marketable"], r["arms"]["passive"]
    assert a["requested_lots"] == b["requested_lots"] == 9
    assert a["exit_at"] == b["exit_at"]
    assert a["net_1x_rub"] == "350.7300"
    assert a["net_2x_rub"] == "251.4600"
    assert D(b["net_1x_rub"]) > D(a["net_1x_rub"])
    assert r["actual_fill"] is False and r["portfolio_pnl"] is False
    assert r["paired_usable"] is True


@pytest.mark.parametrize("ask", [100, 101, 105])
def test_touch_or_gap_away_not_passive_fill(cfg, evidence, ask):
    r = result(cfg, evidence, observations(bid=99, ask=ask))
    assert r["arms"]["passive"]["status"] == "UNFILLED_MODEL"
    assert r["arms"]["passive"]["net_1x_rub"] == "0"
    assert r["arms"]["marketable"]["filled_lots"] > 0


def test_exact_expiry_cannot_fill(cfg, evidence):
    rows = observations()
    rows[-2] = quote(302, bid=98, ask=99)
    assert result(cfg, evidence, rows)["arms"]["passive"]["filled_lots"] == 0


def test_partial_depth_not_added_again_on_repeated_snapshots(cfg, evidence):
    rows = observations(bid=98, ask=99, size=20)
    rows[5] = quote(62, bid=98, ask=99, size=30)
    r = result(cfg, evidence, rows)
    assert r["arms"]["marketable"]["filled_lots"] == 2  # IOC, remainder cancelled
    assert r["arms"]["passive"]["filled_lots"] == 3
    assert len(r["arms"]["passive"]["fills"]) == 2
    assert r["arms"]["passive"]["expired_or_cancelled_lots"] == 6


def test_gap_and_missing_exit_never_zero(cfg, evidence):
    rows = observations()
    rows = [q for q in rows if not 40 < q["seq"]-100 < 100]
    r = result(cfg, evidence, rows)
    assert r["arms"]["passive"]["status"] == "DATA_MISSING"
    assert r["arms"]["passive"]["net_1x_rub"] is None
    assert r["paired_usable"] is False
    r = result(cfg, evidence, observations()[:-1])
    assert r["arms"]["marketable"]["reason"] == "common_exit_quote_missing"


def test_later_records_cannot_rescue_old_windows(cfg, evidence):
    quotes = observations()[:-1]
    before = result(cfg, evidence, quotes)
    late = quote(3612, bid=105, ask=106)
    late["recorded_at"] = (AT+timedelta(seconds=4000)).isoformat()
    after = result(cfg, evidence, quotes+[late, quote(7000, bid=200, ask=201)])
    assert before == after


def test_short_and_entry_price_limit(cfg, evidence):
    evidence[0]["value"]["side"] = "sell"
    r = result(cfg, evidence, observations(bid=102, ask=103))
    p = r["arms"]["passive"]
    assert p["fills"][0]["price"] == "101"  # never invent better gap price
    assert D(p["net_2x_rub"]) <= D(p["net_1x_rub"])
    assert r["borrow_validated"] is False


def test_gap_up_caps_budget_with_stress_entry_fee(cfg, evidence):
    r = result(cfg, evidence, observations(bid=199, ask=200))
    m = r["arms"]["marketable"]
    assert m["filled_lots"] == 4
    assert D(m["entry_notional_rub"])*D("1.001") <= 10000


def test_depth_insufficient_at_exit_is_unknown(cfg, evidence):
    rows = observations()
    rows[-1] = quote(3612, bid=105, ask=106, size=10)
    r = result(cfg, evidence, rows)
    assert r["arms"]["marketable"]["reason"] == "exit_depth_insufficient"
    assert r["arms"]["marketable"]["net_1x_rub"] is None


@pytest.mark.parametrize("kind", ["nan", "future", "lot", "tick", "crossed", "quality"])
def test_invalid_books_fail_closed(cfg, kind):
    q = quote(12)
    if kind == "nan":
        q["value"]["levels"]["asks"][0]["price"] = "NaN"
    elif kind == "future":
        q["value"]["exchange_at"] = (AT+timedelta(seconds=100)).isoformat()
    elif kind == "lot":
        q["value"]["lot_size"] = "1.5"
    elif kind == "tick":
        q["value"]["tick_size"] = "3"
    elif kind == "crossed":
        q["value"]["levels"]["bids"][0]["price"] = "102"
    else:
        q["value"]["quality"] = ["stale_or_future_book"]
    with pytest.raises((ValueError, ArithmeticError)):
        book(q, cfg)


@pytest.mark.parametrize("kind", ["quote_digest", "embedded", "future_calendar", "source_order"])
def test_decision_binding_and_no_lookahead(cfg, evidence, kind):
    if kind == "quote_digest":
        evidence[0]["value"]["quote_digest"] = "other"
    elif kind == "embedded":
        evidence[0]["value"]["quote"]["lot_size"] = 100
    elif kind == "future_calendar":
        evidence[2]["value"]["receipts"][0]["received_at"] = "2026-11-30T12:00:00+03:00"
    else:
        evidence[1]["seq"] = 100
    assert plan(*evidence, cfg)["status"] == "DATA_MISSING"


def test_no_rejected_signals_or_cross_session_rescue(cfg, evidence):
    evidence[0]["value"].update(state="rejected", reasons=["cost_edge"])
    assert plan(*evidence, cfg)["status"] == "NOT_PASSED"
    evidence[0]["value"]["state"] = "passed"
    # Move whole reference to 17:55 MSK: 60-minute target lands in the break.
    for obj, key in ((evidence[0]["value"], "decision_at"),
                     (evidence[0], "recorded_at"), (evidence[1], "recorded_at")):
        obj[key] = (datetime.fromisoformat(obj[key])+timedelta(hours=7, minutes=50)).isoformat()
    for key in ("exchange_at", "received_at"):
        evidence[1]["value"][key] = (datetime.fromisoformat(evidence[1]["value"][key])+
                                    timedelta(hours=7, minutes=50)).isoformat()
    evidence[0]["value"]["quote"] = copy.deepcopy(evidence[1]["value"])
    assert plan(*evidence, cfg)["reason"] == "not_one_continuous_session"


def test_pending_cannot_emit_result_and_old_period_excluded(cfg, evidence):
    p = plan(*evidence, cfg)
    assert evaluate(p, observations(), cfg, AT+timedelta(seconds=3610))["status"] == "PENDING"
    cfg["not_before_date"] = "2026-12-01"
    assert plan(*evidence, cfg)["reason"] == "before_registration_period"


@pytest.mark.parametrize("key,value", [("execution_allowed", True), ("promotion_allowed", True),
                                      ("entry_delay_seconds", False),
                                      ("commission_bps_per_side", "NaN"),
                                      ("budget_rub_per_signal", "10001"),
                                      ("top_book_participation", "1.01")])
def test_policy_cannot_enable_orders(cfg, key, value):
    cfg[key] = value
    with pytest.raises((ValueError, ArithmeticError)):
        policy(cfg)
