"""Pure paired entry scenarios. No network, accounts, orders or trading imports."""
from __future__ import annotations

import hashlib
import json
from datetime import date, timedelta
from decimal import Decimal

from forward_diagnostics import calendar_intervals, stamp

D = Decimal
PROTOCOL = "paired-entry-shadow-v1"


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def number(value):
    if isinstance(value, bool):
        raise ValueError("boolean_number")
    result = D(str(value))
    if not result.is_finite():
        raise ValueError("nonfinite_number")
    return result


def policy(cfg):
    if (cfg["protocol"] != PROTOCOL or cfg["execution_allowed"] is not False
            or cfg["promotion_allowed"] is not False or cfg["cost_multipliers"] != [1, 2]
            or cfg["symbols"] != ["SBER", "ROSN", "CHMF"]
            or cfg["primary_strategies"] != ["long:current", "intraday:current"]):
        raise ValueError("shadow_policy_invalid")
    expected = {"long:current", "intraday:current", "long:channel_20_10",
                "long:ensemble_20_60_120", "intraday:hour_trend",
                "intraday:normalized_trend", "intraday:range_quantile"}
    if set(cfg["strategies"]) != expected or len(cfg["strategies"]) != len(expected):
        raise ValueError("strategy_set_invalid")
    date.fromisoformat(cfg["not_before_date"])
    for key in ("entry_delay_seconds", "passive_ttl_seconds", "exit_after_seconds",
                "quote_window_seconds", "receipt_grace_seconds", "quote_max_age_seconds",
                "max_sampling_gap_seconds", "review_after_sessions"):
        if type(cfg[key]) is not int or not 0 < cfg[key] <= 86400:
            raise ValueError("invalid_timing_policy")
    if not cfg["entry_delay_seconds"] < cfg["passive_ttl_seconds"] < cfg["exit_after_seconds"]:
        raise ValueError("invalid_observation_order")
    if (not 0 < number(cfg["budget_rub_per_signal"]) <= 10000
            or not 0 <= number(cfg["commission_bps_per_side"]) <= 100
            or not 0 < number(cfg["top_book_participation"]) <= 1):
        raise ValueError("invalid_cost_or_capacity")
    return cfg


def book(event, cfg):
    q = event["value"]
    exchange, received, recorded = (stamp(q["exchange_at"]), stamp(q["received_at"]),
                                    stamp(event["recorded_at"]))
    if (q.get("source") != "T-Invest/read-only/REST" or q["quality"]
            or not exchange <= received <= recorded
            or (received-exchange).total_seconds() > cfg["quote_max_age_seconds"]):
        raise ValueError("quote_unavailable_or_stale")
    lot, tick = number(q["lot_size"]), number(q["tick_size"])
    if lot <= 0 or lot != int(lot) or tick <= 0:
        raise ValueError("instrument_units_invalid")
    levels = []
    for side in ("bids", "asks"):
        level = q["levels"][side][0]
        price, size = number(level["price"]), number(level["lots"])
        if price <= 0 or price % tick or size <= 0 or size != int(size):
            raise ValueError("book_level_invalid")
        levels.append((price, int(size)))
    if levels[0][0] >= levels[1][0]:
        raise ValueError("locked_or_crossed_book")
    return dict(exchange=exchange, received=received, recorded=recorded,
                bid=levels[0][0], ask=levels[1][0], bid_lots=levels[0][1],
                ask_lots=levels[1][1], lot=int(lot), tick=tick,
                mid=(levels[0][0]+levels[1][0])/2, digest=event["digest"])


def plan(event, quote, calendar, cfg):
    v = event["value"]
    base = dict(protocol=PROTOCOL, execution_allowed=False, actual_fill=False,
                decision_key=event["key"], decision_digest=event["digest"],
                strategy=v["strategy"], symbol=v["symbol"], decision_at=v["decision_at"],
                original_state=v["state"], original_reasons=v.get("reasons", []))
    at = stamp(v["decision_at"])
    if str(at.date()) < cfg["not_before_date"]:
        return dict(base, status="EXCLUDED", reason="before_registration_period")
    if v["state"] != "passed":
        return dict(base, status="NOT_PASSED", reason="original_signal_not_passed")
    try:
        if v["side"] not in ("buy", "sell") or v.get("commissioning") is not False:
            raise ValueError("invalid_signal")
        if (event["seq"] <= quote["seq"] or quote["digest"] != v["quote_digest"]
                or quote["value"]["symbol"] != v["symbol"]
                or quote["kind"] != "quote" or calendar["kind"] != "preflight"
                or calendar["key"] != "calendar:" + str(at.date())
                or calendar["seq"] >= event["seq"]):
            raise ValueError("unbound_evidence")
        q = book(quote, cfg)
        # Embedded signal quote must match the referenced recorded quote.
        for key in ("symbol", "levels", "lot_size", "tick_size", "exchange_at", "received_at"):
            if v["quote"][key] != quote["value"][key]:
                raise ValueError("embedded_quote_mismatch")
        if (not q["received"] <= q["recorded"] <= at <= stamp(event["recorded_at"])
                or (at-q["exchange"]).total_seconds() > cfg["quote_max_age_seconds"]):
            raise ValueError("decision_quote_unavailable")
        arrival = at + timedelta(seconds=cfg["entry_delay_seconds"])
        expiry = arrival + timedelta(seconds=cfg["passive_ttl_seconds"])
        exit_at = arrival + timedelta(seconds=cfg["exit_after_seconds"])
        end = exit_at + timedelta(seconds=cfg["quote_window_seconds"])
        intervals = calendar_intervals(calendar["value"], str(at.date()), v["symbol"], at)
        if not any(a <= at < arrival < expiry < exit_at <= end < b for a, b in intervals):
            return dict(base, status="EXCLUDED", reason="not_one_continuous_session")
        budget, fee = number(cfg["budget_rub_per_signal"]), number(
            cfg["commission_bps_per_side"])/10000
        # Equal requested lots in both arms; reserve entry commission at 2x.
        lots = int(budget / (q["ask"] * q["lot"] * (1 + 2*fee)))
        if lots <= 0:
            return dict(base, status="EXCLUDED", reason="below_one_lot_with_cost_reserve")
        return dict(base, status="PLANNED", side=v["side"], lot_size=q["lot"],
                    tick_size=str(q["tick"]), requested_lots=lots,
                    passive_limit=str(q["bid"] if v["side"] == "buy" else q["ask"]),
                    arrival_at=arrival.isoformat(), expiry_at=expiry.isoformat(),
                    exit_target_at=exit_at.isoformat(), exit_window_end=end.isoformat(),
                    calendar_digest=calendar["digest"], quote_digest=quote["digest"],
                    budget_rub=str(budget), borrow_validated=False,
                    portfolio_pnl=False, queue_model="strict_cross_no_replenishment")
    except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError, IndexError):
        return dict(base, status="DATA_MISSING", reason="invalid_signal_quote_or_calendar_binding")


def evaluate(p, quote_events, cfg, as_of):
    """Use only observations recorded inside their windows; never use later rescue data."""
    if p["status"] != "PLANNED":
        return dict(p)
    arrival, expiry, target, end = (stamp(p[k]) for k in
        ("arrival_at", "expiry_at", "exit_target_at", "exit_window_end"))
    if as_of <= end + timedelta(seconds=cfg["receipt_grace_seconds"]):
        return dict(p, status="PENDING")
    quotes, seen = [], set()
    for event in sorted(quote_events, key=lambda e: (stamp(e["recorded_at"]), e["seq"])):
        try:
            q = book(event, cfg)
            if (event["value"]["symbol"] != p["symbol"] or q["lot"] != p["lot_size"]
                    or q["tick"] != number(p["tick_size"]) or q["exchange"] in seen
                    or not arrival <= q["exchange"] <= end
                    or not q["recorded"] <= end + timedelta(seconds=cfg["receipt_grace_seconds"])):
                continue
            seen.add(q["exchange"])
            quotes.append(q)
        except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError, IndexError):
            continue
    quotes.sort(key=lambda q: q["exchange"])
    direction = 1 if p["side"] == "buy" else -1
    opposite = "ask" if direction == 1 else "bid"
    requested, lot = p["requested_lots"], p["lot_size"]
    limit, fee = number(p["passive_limit"]), number(cfg["commission_bps_per_side"])/10000
    participation = number(cfg["top_book_participation"])
    budget = number(p["budget_rub"])

    def capacity(q):
        return int(q[opposite+"_lots"]*participation)

    def fresh_before(q, deadline):
        return q["recorded"] <= deadline + timedelta(seconds=cfg["receipt_grace_seconds"])

    market = [q for q in quotes if q["exchange"] <= arrival + timedelta(
        seconds=cfg["quote_window_seconds"]) and fresh_before(q, arrival + timedelta(
            seconds=cfg["quote_window_seconds"]))]
    rest = [q for q in quotes if q["exchange"] < expiry and fresh_before(q, expiry)]
    exits = [q for q in quotes if target <= q["exchange"] <= end]
    max_gap = cfg["max_sampling_gap_seconds"]

    def filled(q, quantity, price):
        return dict(lots=quantity, price=str(price), mid=str(q["mid"]),
                    at=q["exchange"].isoformat(), received_at=q["received"].isoformat(),
                    recorded_at=q["recorded"].isoformat(), quote_digest=q["digest"])

    crossing_fills = []
    if market:
        q = market[0]
        qty = min(requested, capacity(q), int(budget/(q[opposite]*lot*(1+2*fee))))
        if qty:
            crossing_fills.append(filled(q, qty, q[opposite]))
    passive_fills, used = [], 0
    # Depth observed repeatedly is NOT cumulative traded volume or replenishment.
    for q in rest:
        if direction * (q[opposite]-limit) >= 0:  # exact touch never fills
            continue
        qty = min(requested-used, max(0, capacity(q)-used))
        if qty:
            passive_fills.append(filled(q, qty, limit))
            used += qty
        if used == requested:
            break
    coverage_end = stamp(passive_fills[-1]["at"]) if used == requested else expiry
    points = [arrival, *(q["exchange"] for q in rest if q["exchange"] <= coverage_end),
              coverage_end]
    continuous = all((b-a).total_seconds() <= max_gap
                     for a, b in zip(points, points[1:], strict=False))
    market_known = bool(market) and (market[0]["exchange"]-arrival).total_seconds() <= max_gap
    arms = {}
    for name, fills, covered in (("marketable", crossing_fills, market_known),
                                  ("passive", passive_fills, continuous)):
        quantity = sum(f["lots"] for f in fills)
        arm = dict(requested_lots=requested, filled_lots=quantity, expired_or_cancelled_lots=(
            requested-quantity), fills=fills, sampled_coverage_ok=covered,
            net_1x_rub=None, net_2x_rub=None, return_1x_pct=None, return_2x_pct=None)
        if not covered:
            arm.update(status="DATA_MISSING", reason="entry_sampling_gap")
        elif not quantity:
            arm.update(status="UNFILLED_MODEL", reason="no_eligible_sampled_capacity",
                       net_1x_rub="0", net_2x_rub="0", return_1x_pct="0", return_2x_pct="0")
        elif not exits:
            arm.update(status="DATA_MISSING", reason="common_exit_quote_missing")
        else:
            q = exits[0]
            closing_side = "bid" if direction == 1 else "ask"
            exit_capacity = int(q[closing_side+"_lots"]*participation)
            arm["exit_available_lots"] = min(quantity, exit_capacity)
            arm["exit_quote_digest"] = q["digest"]
            if exit_capacity < quantity:
                arm.update(status="DATA_MISSING", reason="exit_depth_insufficient")
            else:
                entry_value = sum((number(f["price"])*f["lots"]*lot for f in fills), D(0))
                exit_value = q[closing_side]*quantity*lot
                gross = direction*(exit_value-entry_value)
                commission = (entry_value+exit_value)*fee
                friction = sum((max(D(0), direction*(number(f["price"])-number(f["mid"])))
                                *f["lots"]*lot for f in fills), D(0))
                friction += max(D(0), -direction*(q[closing_side]-q["mid"]))*quantity*lot
                net1, net2 = gross-commission, gross-2*commission-friction
                arm.update(status="CLOSED_MODEL", gross_rub=str(gross),
                           commission_1x_rub=str(commission), spread_friction_rub=str(friction),
                           net_1x_rub=str(net1), net_2x_rub=str(net2),
                           return_1x_pct=str(net1/budget*100),
                           return_2x_pct=str(net2/budget*100),
                           exit_at=q["exchange"].isoformat(), exit_price=str(q[closing_side]),
                           entry_notional_rub=str(entry_value))
        arms[name] = arm
    usable = all(a["net_1x_rub"] is not None for a in arms.values())
    return dict(p, status="EVALUATED", arms=arms, paired_usable=usable,
                paired_delta_1x_rub=(str(number(arms["passive"]["net_1x_rub"])
                    -number(arms["marketable"]["net_1x_rub"])) if usable else None),
                paired_delta_2x_rub=(str(number(arms["passive"]["net_2x_rub"])
                    -number(arms["marketable"]["net_2x_rub"])) if usable else None),
                cost_stress="double_commission_and_nonnegative_observed_spread_friction",
                missing_queue_and_between_poll_events=True, actual_fill=False)
