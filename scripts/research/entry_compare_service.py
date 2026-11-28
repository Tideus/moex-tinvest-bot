"""Autonomous OFFLINE sidecar: verified source SQLite -> immutable paired scenarios.

No credentials and no network. A source cursor is bound to an enrollment hash;
restarts cannot re-enroll, duplicate results, or accept a rolled-back source.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from entry_compare import (  # noqa: E402
    PROTOCOL,
    canonical,
    digest,
    evaluate,
    number,
    plan,
    policy,
)
from forward_diagnostics import MSK, calendar_intervals, stamp  # noqa: E402

FIELDS = "seq,kind,logical_key,day,recorded_at,payload,previous,digest"


def read_source(path):
    db = sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True, timeout=10)
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    return db


def checked_row(row, previous, sequence):
    seq, kind, key, day, recorded, raw, prior, checksum = row
    if seq != sequence + 1 or prior != previous or checksum != digest(
            [prior, kind, key, day, recorded, raw]):
        raise ValueError("source_hash_chain_invalid")
    value = json.loads(raw)
    if value.get("execution_allowed") is not False or value.get(
            "protocol") != "prospective-market-shadow-v1":
        raise ValueError("source_protocol_invalid")
    stamp(recorded)
    return value


def register(source, bundle, at):
    cfg = policy(json.loads((bundle / "entry_compare.json").read_bytes()))
    if cfg["not_before_date"] <= str(at.astimezone(MSK).date()):
        raise ValueError("registration_requires_future_session_date")
    path = bundle / "registration.json"
    if path.exists():
        raise ValueError("already_registered_no_reset")
    seq, previous = 0, "0"*64
    db = read_source(source)
    try:
        for row in db.execute(f"SELECT {FIELDS} FROM events ORDER BY seq"):
            checked_row(row, previous, seq)
            if stamp(row[4]) > at + timedelta(seconds=5):
                raise ValueError("source_clock_in_future")
            seq, previous = row[0], row[-1]
    finally:
        db.close()
    if not seq:
        raise ValueError("empty_source_denied")
    result = dict(protocol=PROTOCOL, registered_at=at.isoformat(), config=cfg,
                  config_sha256=digest(cfg), source_anchor_seq=seq, source_anchor_digest=previous,
                  execution_allowed=False)
    with path.open("x", encoding="utf-8") as out:
        out.write(canonical(result))
        out.flush()
        os.fsync(out.fileno())
    return result


def validate_bundle(bundle):
    names = set()
    for line in (bundle / "MANIFEST.sha256").read_text().splitlines():
        checksum, name = line.split(maxsplit=1)
        name = name.lstrip("*")
        if Path(name).name != name or name in names:
            raise ValueError("invalid_bundle_manifest")
        names.add(name)
        if hashlib.sha256((bundle/name).read_bytes()).hexdigest() != checksum:
            raise ValueError("bundle_hash_mismatch")
    if names != {"entry_compare.py", "entry_compare_service.py", "entry_compare.json",
                 "forward_diagnostics.py", "registration.json", "BUILD_INFO"}:
        raise ValueError("bundle_manifest_incomplete")
    registration = json.loads((bundle / "registration.json").read_bytes())
    cfg = policy(json.loads((bundle / "entry_compare.json").read_bytes()))
    if registration["config"] != cfg or registration["config_sha256"] != digest(cfg):
        raise ValueError("registered_policy_changed")
    return registration


def state_db(path, registration):
    db = sqlite3.connect(path, timeout=10)
    db.executescript("""
        PRAGMA journal_mode=WAL;
        PRAGMA synchronous=FULL;
        CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS cursor(id INTEGER PRIMARY KEY CHECK(id=1),seq,digest);
        CREATE TABLE IF NOT EXISTS source(seq INTEGER PRIMARY KEY,kind,key UNIQUE,day,
                                         recorded_at,payload,digest UNIQUE);
        CREATE INDEX IF NOT EXISTS source_day_kind ON source(day,kind);
        CREATE TABLE IF NOT EXISTS sessions(day TEXT PRIMARY KEY,ordinal UNIQUE,calendar_digest);
        CREATE TABLE IF NOT EXISTS plans(key TEXT PRIMARY KEY,day,payload,digest);
        CREATE TABLE IF NOT EXISTS results(key TEXT PRIMARY KEY,day,payload,digest);
        CREATE TABLE IF NOT EXISTS reports(day TEXT PRIMARY KEY,payload,digest);
    """)
    for table in ("metadata", "source", "sessions", "plans", "results", "reports"):
        for operation in ("UPDATE", "DELETE"):
            db.execute(f"CREATE TRIGGER IF NOT EXISTS immutable_{table}_{operation} "
                       f"BEFORE {operation} ON {table} BEGIN "
                       "SELECT RAISE(ABORT,'immutable shadow evidence'); END")
    with db:
        db.execute("INSERT OR IGNORE INTO metadata VALUES('registration',?)",
                   (canonical(registration),))
        if json.loads(db.execute("SELECT value FROM metadata WHERE key='registration'").fetchone()[
                0]) != registration:
            raise ValueError("state_registration_mismatch")
        db.execute("INSERT OR IGNORE INTO cursor VALUES(1,?,?)",
                   (registration["source_anchor_seq"], registration["source_anchor_digest"]))
    return db


def event(row):
    seq, kind, key, day, recorded, raw, checksum = row
    return dict(seq=seq, kind=kind, key=key, day=day, recorded_at=recorded,
                value=json.loads(raw), digest=checksum)


def lookup(db, *, checksum=None, key=None):
    field, value = ("digest", checksum) if checksum is not None else ("key", key)
    row = db.execute(f"SELECT * FROM source WHERE {field}=?", (value,)).fetchone()
    return event(row) if row else None


def sync(db, source, cfg, at):
    cursor, previous = db.execute("SELECT seq,digest FROM cursor WHERE id=1").fetchone()
    remote = read_source(source)
    count = 0
    try:
        bound = remote.execute("SELECT digest FROM events WHERE seq=?", (cursor,)).fetchone()
        if bound != (previous,):
            raise ValueError("source_rollback_or_replacement")
        maximum = remote.execute("SELECT max(seq) FROM events").fetchone()[0]
        for row in remote.execute(f"SELECT {FIELDS} FROM events WHERE seq>? "
                                  "ORDER BY seq LIMIT 5000",
                                  (cursor,)):
            value = checked_row(row, previous, cursor)
            if stamp(row[4]) > at + timedelta(seconds=5):
                raise ValueError("source_clock_in_future")
            seq, kind, key, day, recorded, raw, _, checksum = row
            if day >= cfg["not_before_date"] and (
                    kind in {"quote", "decision", "missed_slot", "source_error"}
                    or kind == "preflight" and key == "calendar:" + day):
                # Do not grow a second market-data archive beyond the registered 20 sessions.
                sessions = [r[0] for r in db.execute("SELECT day FROM sessions ORDER BY ordinal")]
                if len(sessions) < cfg["review_after_sessions"] or day in sessions:
                    db.execute("INSERT INTO source VALUES(?,?,?,?,?,?,?)",
                               (seq, kind, key, day, recorded, raw, checksum))
                    if kind == "preflight" and day not in sessions:
                        try:
                            calendar_intervals(value, day, cfg["symbols"][0], at)
                        except (KeyError, TypeError, ValueError):
                            pass  # Closed or unconfirmed date does not count as a trading session.
                        else:
                            if sessions and day <= sessions[-1]:
                                raise ValueError("late_calendar_would_reorder_sessions")
                            db.execute("INSERT INTO sessions VALUES(?,?,?)",
                                       (day, len(sessions)+1, checksum))
            cursor, previous = seq, checksum
            count += 1
        db.execute("UPDATE cursor SET seq=?,digest=? WHERE id=1", (cursor, previous))
        return dict(cursor=cursor, source_tip=maximum, caught_up=cursor == maximum,
                    rows_verified=count)
    finally:
        remote.close()


def save_row(db, table, key, day, value):
    db.execute(f"INSERT INTO {table} VALUES(?,?,?,?)", (key, day, canonical(value), digest(value)))


def process(db, cfg, at):
    sessions = [r[0] for r in db.execute("SELECT day FROM sessions ORDER BY ordinal")]
    for day in sessions:
        for raw in db.execute("SELECT * FROM source WHERE kind='decision' AND day=? "
                              "AND key NOT IN (SELECT key FROM plans) ORDER BY seq",
                              (day,)).fetchall():
            e = event(raw)
            if e["value"].get("symbol") not in cfg["symbols"] or e["value"].get(
                    "strategy") not in cfg["strategies"]:
                continue
            if db.execute("SELECT 1 FROM plans WHERE key=?", (e["key"],)).fetchone():
                continue
            quote = lookup(db, checksum=e["value"].get("quote_digest", ""))
            calendar = lookup(db, key="calendar:" + day)
            p = plan(e, quote, calendar, cfg)
            save_row(db, "plans", e["key"], day, p)
        pending = db.execute("SELECT key,payload FROM plans WHERE day=? AND key NOT IN "
                             "(SELECT key FROM results)", (day,)).fetchall()
        if not pending:
            continue
        quotes = [event(r) for r in db.execute("SELECT * FROM source WHERE day=? AND kind='quote'",
                                               (day,))]
        for key, raw in pending:
            result = evaluate(json.loads(raw), quotes, cfg, at)
            if result["status"] != "PENDING":
                save_row(db, "results", key, day, result)


def summarize(rows, cfg):
    groups = {}
    for name in cfg["strategies"]:
        selected = [r for r in rows if r["strategy"] == name]
        paired = [r for r in selected if r.get("paired_usable") is True]
        groups[name] = dict(role="primary" if name in cfg["primary_strategies"] else "exploratory",
                            decisions=len(selected), statuses=dict(Counter(r["status"] for r in
                                                                          selected)),
                            paired_usable=len(paired), arms={})
        for arm in ("passive", "marketable"):
            values = [r["arms"][arm] for r in paired]
            groups[name]["arms"][arm] = dict(
                filled_scenarios=sum(v["filled_lots"] > 0 for v in values),
                partial_entries=sum(0 < v["filled_lots"] < v["requested_lots"] for v in values),
                filled_lots=sum(v["filled_lots"] for v in values),
                requested_lots=sum(v["requested_lots"] for v in values),
                **{f"mean_trial_net_{m}x_rub": str(sum((number(v[f"net_{m}x_rub"])
                    for v in values), number(0))/len(values)) if values else None for m in (1, 2)})
        for m in (1, 2):
            groups[name][f"mean_paired_delta_{m}x_rub"] = (str(sum((number(
                r[f"paired_delta_{m}x_rub"]) for r in paired), number(0))/len(paired))
                if paired else None)
    return groups


def finalize_reports(db, cfg, at):
    for (day,) in db.execute("SELECT day FROM sessions ORDER BY ordinal").fetchall():
        if db.execute("SELECT 1 FROM reports WHERE day=?", (day,)).fetchone():
            continue
        calendar = lookup(db, key="calendar:" + day)
        intervals = calendar_intervals(calendar["value"], day, cfg["symbols"][0], at)
        if at < max(b for _, b in intervals) + timedelta(minutes=5):
            continue
        rows = [json.loads(r[0]) for r in db.execute("SELECT payload FROM results WHERE day=?",
                                                    (day,))]
        expected = len(cfg["symbols"]) * (3 + 99*4)
        pending = db.execute("SELECT count(*) FROM plans WHERE day=? AND key NOT IN "
                             "(SELECT key FROM results)", (day,)).fetchone()[0]
        missed = db.execute("SELECT count(*) FROM source WHERE day=? AND kind='missed_slot'",
                            (day,)).fetchone()[0]
        data_bad = sum(r["original_state"] == "data_missing" or r["status"] == "DATA_MISSING"
                       or r["status"] == "EVALUATED" and not r["paired_usable"] for r in rows)
        report = dict(protocol=PROTOCOL, day=day, generated_at=at.isoformat(),
                      execution_allowed=False, actual_fills=False, portfolio_pnl=False,
                      calendar_digest=calendar["digest"], config_sha256=digest(cfg),
                      expected_decisions=expected, observed_decisions=len(rows)+pending,
                      pending=pending, missed_slots=missed, data_missing_decisions=data_bad,
                      complete=(len(rows) == expected and not pending
                                and not missed and not data_bad),
                      strategies=summarize(rows, cfg), trial_rows=rows,
                      limitations=["sampled_books_no_queue_or_trade_tape", "overlapping_trials",
                                   "short_borrow_not_validated",
                                   "60min_common_exit_not_long_strategy",
                                   "commission_assumption_not_verified_production_tariff"],
                      promotion_allowed=False)
        db.execute("INSERT INTO reports VALUES(?,?,?)", (day, canonical(report), digest(report)))


def atomic(path, value):
    fd, name = tempfile.mkstemp(prefix=".publish-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(value)
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def publish(db, state, cfg, health):
    directory = state / "reports"
    directory.mkdir(exist_ok=True)
    all_rows = []
    days = []
    for day, raw, checksum in db.execute("SELECT * FROM reports ORDER BY day"):
        if digest(json.loads(raw)) != checksum:
            raise ValueError("derived_report_digest_mismatch")
        report = json.loads(raw)
        path = directory / (day + ".json")
        if path.exists():
            if path.read_text() != raw:
                raise ValueError("published_report_changed")
        else:
            atomic(path, raw)
        lines = [f"# Сравнение входов · {day}", "", "SHADOW — заявок нет; исполнения модельные.",
                 f"Полнота: {report['complete']}. Решений {report['observed_decisions']}/"
                 f"{report['expected_decisions']}; "
                 f"недостаточно данных: {report['data_missing_decisions']}.",
                 "", "| Стратегия | Пар | Лимит 1x / 2x, ₽ | Встречная 1x / 2x, ₽ |",
                 "|---|---:|---:|---:|"]
        for name, v in report["strategies"].items():
            arms = v["arms"]
            lines.append(f"| {name} | {v['paired_usable']} | " + " | ".join(
                f"{arms[a]['mean_trial_net_1x_rub']} / {arms[a]['mean_trial_net_2x_rub']}"
                for a in ("passive", "marketable")) + " |")
        lines += ["", "Средние модельные результаты на одну пару, НЕ P&L портфеля.",
                  "Касание не означает исполнение. Очередь неизвестна; пропуски не заменены нулём.",
                  "Контроль: SBER, ROSN, CHMF. Расширение 21 бумаги сюда не включено."]
        md = directory / (day + ".md")
        text = "\n".join(lines)+"\n"
        if not md.exists():
            atomic(md, text)
        all_rows.extend(report["trial_rows"])
        days.append(dict(day=day, complete=report["complete"],
                         strategies=report["strategies"]))
    summary = dict(protocol=PROTOCOL, execution_allowed=False, promotion_allowed=False,
                   sessions=len(days), complete_sessions=sum(d["complete"] for d in days),
                   review_due=len(days) >= cfg["review_after_sessions"],
                   days=days, strategies=summarize(all_rows, cfg),
                   profitability="NOT_ESTABLISHED", portfolio_drawdown=None,
                   evidence_note="Correlated signal trials, not deployable portfolio returns")
    atomic(directory / "summary.json", canonical(summary))
    atomic(state / "health.json", canonical({**health, "sessions_reported": len(days),
        "review_due": summary["review_due"], "last_report_complete": days[-1]["complete"]
        if days else None}))


def tick(bundle, state, source, at):
    started = time.monotonic()
    registration = validate_bundle(bundle)
    cfg = registration["config"]
    state.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(state).free < 1024**3:
        raise ValueError("research_storage_floor")
    db = state_db(state / "comparison.sqlite3", registration)
    try:
        db.execute("BEGIN IMMEDIATE")
        progress = sync(db, source, cfg, at)
        if progress["caught_up"]:
            process(db, cfg, at)
            finalize_reports(db, cfg, at)
        db.commit()
        calendar_days = db.execute("SELECT count(*) FROM sessions").fetchone()[0]
        health = dict(protocol=PROTOCOL, at=at.isoformat(), execution_allowed=False,
                      status="WAITING_NEW_SESSION" if not calendar_days else "OBSERVING",
                      calendar_sessions=calendar_days, **progress)
        if not progress["caught_up"]:
            health["status"] = "CATCHING_UP_NO_FINALIZATION"
        try:
            source_health = json.loads((source.parent / "health.json").read_bytes())
            health_at = at + timedelta(seconds=time.monotonic()-started)
            age = (health_at-stamp(source_health["observed_at"])).total_seconds()
            health["source_health"] = dict(age_seconds=age, state=source_health["status"])
            if not -5 <= age <= 180:
                health["status"] = "SOURCE_HEARTBEAT_STALE"
        except (OSError, KeyError, TypeError, ValueError):
            health["source_health"] = dict(state="UNKNOWN")
            health["status"] = "SOURCE_HEARTBEAT_UNAVAILABLE"
        publish(db, state, cfg, health)
        return health
    finally:
        db.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("register", "tick"))
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--state", type=Path)
    args = parser.parse_args()
    at = datetime.now(UTC)
    if args.command == "register":
        result = register(args.source, args.bundle, at)
        print(json.dumps({k: result[k] for k in
                          ("protocol", "registered_at", "source_anchor_seq")}))
        return
    if args.state is None:
        parser.error("--state required for tick")
    try:
        result = tick(args.bundle, args.state, args.source, at)
    except Exception as exc:
        # Class only: do not print raw data, paths, IDs or exception messages.
        result = dict(protocol=PROTOCOL, execution_allowed=False, status="FAILED",
                      at=at.isoformat(), stage="verified_source_or_paired_analysis",
                      error_type=type(exc).__name__)
        safe_reasons = {"source_rollback_or_replacement", "source_hash_chain_invalid",
                        "source_protocol_invalid", "source_clock_in_future",
                        "state_registration_mismatch", "registered_policy_changed",
                        "bundle_hash_mismatch", "bundle_manifest_incomplete",
                        "research_storage_floor", "published_report_changed",
                        "late_calendar_would_reorder_sessions"}
        if isinstance(exc, ValueError) and str(exc) in safe_reasons:
            result["reason"] = str(exc)
        if args.state.is_dir():
            atomic(args.state / "health.json", canonical(result))
        print(canonical(result))
        raise SystemExit(2) from None
    print(canonical(result))
    if result["status"].startswith("SOURCE_HEARTBEAT_"):
        raise SystemExit(2)


if __name__ == "__main__":
    main()
