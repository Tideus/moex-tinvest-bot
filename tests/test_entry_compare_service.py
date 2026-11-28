import copy
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
from datetime import UTC, datetime, timedelta

import pytest
from entry_compare import canonical, digest
from entry_compare_service import (
    checked_row,
    register,
    state_db,
    sync,
    tick,
    validate_bundle,
)
from test_entry_compare import AT, ROOT, observations
from test_entry_compare import cfg as cfg
from test_entry_compare import evidence as evidence


def source_db(path):
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE events(seq INTEGER PRIMARY KEY, kind,logical_key,day,"
                   "recorded_at,payload,previous,digest)")
    return path


def append(path, kind, key, day, at, payload):
    with sqlite3.connect(path) as db:
        last = db.execute("SELECT seq,digest FROM events ORDER BY seq DESC LIMIT 1").fetchone()
        seq, prev = (last[0]+1, last[1]) if last else (1, "0"*64)
        value = dict(payload, protocol="prospective-market-shadow-v1", execution_allowed=False)
        raw = canonical(value)
        checksum = digest([prev, kind, key, day, at, raw])
        db.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?,?)",
                   (seq, kind, key, day, at, raw, prev, checksum))
    return dict(seq=seq, digest=checksum, value=value, key=key, recorded_at=at)


def manifest(bundle):
    names = ["entry_compare.py", "entry_compare_service.py", "entry_compare.json",
             "forward_diagnostics.py", "registration.json", "BUILD_INFO"]
    (bundle/"MANIFEST.sha256").write_text("\n".join(
        hashlib.sha256((bundle/n).read_bytes()).hexdigest()+"  "+n for n in names)+"\n")


@pytest.fixture
def deployment(tmp_path, cfg):
    source = source_db(tmp_path/"source.sqlite3")
    append(source, "registry", "original", "2026-11-28", "2026-11-28T10:00:00Z", {})
    bundle = tmp_path/"bundle"
    bundle.mkdir()
    for name in ("entry_compare.py", "entry_compare_service.py", "forward_diagnostics.py"):
        shutil.copyfile(ROOT/"scripts/research"/name, bundle/name)
    (bundle/"entry_compare.json").write_text(json.dumps(cfg))
    (bundle/"BUILD_INFO").write_text("execution_allowed=false\n")
    registry = register(source, bundle, datetime(2026, 11, 28, 11, tzinfo=UTC))
    manifest(bundle)
    return bundle, tmp_path/"state", source, registry


def new_session(source, evidence):
    d, q, calendar = copy.deepcopy(evidence)
    append(source, "preflight", "calendar:2026-11-30", "2026-11-30",
           "2026-11-30T09:00:01+03:00", calendar["value"])
    q = append(source, "quote", q["key"], "2026-11-30", q["recorded_at"], q["value"])
    d["value"]["quote_digest"] = q["digest"]
    d["value"]["quote"] = copy.deepcopy(q["value"])
    append(source, "decision", d["key"], "2026-11-30", d["recorded_at"], d["value"])
    for quote in observations():
        append(source, "quote", quote["key"], "2026-11-30", quote["recorded_at"], quote["value"])
    (source.parent/"health.json").write_text(json.dumps(dict(
        observed_at="2026-11-30T20:56:00Z", status="outside_window")))


def test_full_readonly_restart_idempotence_and_daily_report(deployment, evidence):
    bundle, state, source, _ = deployment
    new_session(source, evidence)
    before = source.read_bytes()
    at = datetime(2026, 11, 30, 20, 56, tzinfo=UTC)
    result = tick(bundle, state, source, at)
    assert result["caught_up"] is True and result["status"] == "OBSERVING"
    report = json.loads((state/"reports/2026-11-30.json").read_bytes())
    assert report["expected_decisions"] == 1197
    assert report["observed_decisions"] == 1 and report["complete"] is False
    assert report["execution_allowed"] is False and report["promotion_allowed"] is False
    assert report["trial_rows"][0]["status"] == "EVALUATED"
    original = (state/"reports/2026-11-30.json").read_bytes()
    tick(bundle, state, source, at+timedelta(seconds=60))
    assert source.read_bytes() == before
    assert (state/"reports/2026-11-30.json").read_bytes() == original
    with sqlite3.connect(state/"comparison.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM plans").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM results").fetchone()[0] == 1
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            db.execute("DELETE FROM results")


def test_registration_cannot_be_reset_or_started_in_old_period(deployment):
    bundle, _, source, _ = deployment
    with pytest.raises(ValueError, match="already_registered"):
        register(source, bundle, datetime(2026, 11, 28, 11, tzinfo=UTC))
    with pytest.raises(ValueError, match="future_session_date"):
        register(source, bundle, datetime(2026, 11, 30, 11, tzinfo=UTC))


def test_chain_mutation_and_rollback_do_not_advance_local_cursor(deployment, evidence):
    bundle, state, source, _ = deployment
    new_session(source, evidence)
    at = datetime(2026, 11, 30, 20, 56, tzinfo=UTC)
    with sqlite3.connect(source) as remote:
        remote.execute("UPDATE events SET payload='{}' WHERE seq=2")
    with pytest.raises(ValueError, match="hash_chain"):
        tick(bundle, state, source, at)
    with sqlite3.connect(state/"comparison.sqlite3") as db:
        assert db.execute("SELECT seq FROM cursor").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM source").fetchone()[0] == 0
    with sqlite3.connect(source) as remote:
        remote.execute("DELETE FROM events")
    with pytest.raises(ValueError, match="rollback_or_replacement"):
        tick(bundle, state, source, at)


def test_bundle_and_registration_binding(deployment):
    bundle, _, _, registration = deployment
    assert validate_bundle(bundle) == registration
    (bundle/"entry_compare.py").write_text("modified")
    with pytest.raises(ValueError, match="bundle_hash"):
        validate_bundle(bundle)


def test_manifest_cannot_omit_code(deployment):
    bundle = deployment[0]
    (bundle/"MANIFEST.sha256").write_text("")
    with pytest.raises(ValueError, match="manifest_incomplete"):
        validate_bundle(bundle)


def test_state_cannot_accept_other_registry(tmp_path, deployment):
    registration = deployment[-1]
    path = tmp_path/"journal.db"
    state_db(path, registration).close()
    other = dict(registration, source_anchor_seq=123)
    with pytest.raises(ValueError, match="registration_mismatch"):
        state_db(path, other)


def test_only_new_period_and_future_source_rejected(deployment):
    bundle, state, source, _ = deployment
    append(source, "quote", "old", "2026-11-28", "2026-11-28T11:00:00Z", {})
    tick(bundle, state, source, datetime(2026, 11, 28, 12, tzinfo=UTC))
    with sqlite3.connect(state/"comparison.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM source").fetchone()[0] == 0
    append(source, "quote", "future", "2026-11-30", "2026-11-30T11:00:00Z", {})
    with pytest.raises(ValueError, match="clock_in_future"):
        tick(bundle, state, source, datetime(2026, 11, 28, 12, tzinfo=UTC))


def test_corrupt_protocol_denied_even_if_hash_matches():
    raw = canonical(dict(protocol="other", execution_allowed=False))
    parts = ["0"*64, "quote", "q", "2026-11-30", AT.isoformat(), raw]
    row = [1, "quote", "q", "2026-11-30", AT.isoformat(), raw, "0"*64, digest(parts)]
    with pytest.raises(ValueError, match="protocol_invalid"):
        checked_row(row, "0"*64, 0)


def test_stale_source_health_not_green(deployment):
    bundle, state, source, _ = deployment
    at = datetime(2026, 11, 28, 12, tzinfo=UTC)
    (source.parent/"health.json").write_text(json.dumps(dict(
        observed_at=(at-timedelta(minutes=4)).isoformat(), status="collecting")))
    assert tick(bundle, state, source, at)["status"] == "SOURCE_HEARTBEAT_STALE"


def test_service_is_offline_and_separate():
    text = (ROOT/"deploy/entry-compare/moex-entry-compare.service").read_text()
    assert "PrivateNetwork=yes" in text and "RestrictAddressFamilies=AF_UNIX" in text
    assert "EnvironmentFile=" not in text
    assert "BindReadOnlyPaths=" in text and "StateDirectory=moex-entry-compare-v1" in text
    assert "/etc/moex-tinvest-bot" in text and "ProtectSystem=strict" in text


@pytest.mark.skipif(os.name == "nt", reason="Linux deployment script")
def test_staging_does_not_register_start_or_touch_source(tmp_path):
    process = subprocess.run(["bash", str(ROOT/"deploy/entry-compare/install.sh"),
                              "--staging", str(tmp_path)], capture_output=True, text=True)
    assert process.returncode == 0, process.stdout+process.stderr
    bundle = tmp_path/"opt/moex-entry-compare-20261128-v1"
    assert (bundle/"entry_compare.py").exists()
    assert not (bundle/"registration.json").exists()
    assert not (tmp_path/"var/lib").exists()
    again = subprocess.run(["bash", str(ROOT/"deploy/entry-compare/install.sh"),
                            "--staging", str(tmp_path)], capture_output=True, text=True)
    assert again.returncode != 0


def test_incremental_scan_not_full_replay(deployment):
    _, state, source, registration = deployment
    state.mkdir()
    db = state_db(state/"comparison.sqlite3", registration)
    try:
        with db:
            first = sync(db, source, registration["config"], datetime(2026, 11, 28, 12, tzinfo=UTC))
        assert first["rows_verified"] == 0
        append(source, "health", "next", "2026-11-28", "2026-11-28T11:00:00Z", {})
        with db:
            second = sync(db, source, registration["config"],
                          datetime(2026, 11, 28, 12, tzinfo=UTC))
        assert second["rows_verified"] == 1 and second["caught_up"] is True
    finally:
        db.close()


def test_final_model_results_not_changed_by_later_records(deployment, evidence):
    bundle, state, source, _ = deployment
    new_session(source, evidence)
    noon = datetime(2026, 11, 30, 9, tzinfo=UTC)
    tick(bundle, state, source, noon)
    assert not (state/"reports/2026-11-30.json").exists()  # evening session not complete
    with sqlite3.connect(state/"comparison.sqlite3") as db:
        first = db.execute("SELECT * FROM results").fetchall()
    append(source, "quote", "late_unrelated", "2026-11-30", "2026-11-30T10:00:00Z", {})
    tick(bundle, state, source, datetime(2026, 11, 30, 20, 56, tzinfo=UTC))
    with sqlite3.connect(state/"comparison.sqlite3") as db:
        assert db.execute("SELECT * FROM results").fetchall() == first


def test_altered_published_report_is_not_overwritten(deployment, evidence):
    bundle, state, source, _ = deployment
    new_session(source, evidence)
    at = datetime(2026, 11, 30, 20, 56, tzinfo=UTC)
    tick(bundle, state, source, at)
    path = state/"reports/2026-11-30.json"
    path.write_text("modified")
    with pytest.raises(ValueError, match="published_report_changed"):
        tick(bundle, state, source, at)
    assert path.read_text() == "modified"


def test_healthy_probe_written_during_tick_not_false_future_alarm(deployment):
    bundle, state, source, _ = deployment
    at = datetime(2026, 11, 28, 12, tzinfo=UTC)
    (source.parent/"health.json").write_text(json.dumps(dict(
        observed_at=(at+timedelta(seconds=1)).isoformat(), status="outside_window")))
    assert tick(bundle, state, source, at)["status"] == "WAITING_NEW_SESSION"
