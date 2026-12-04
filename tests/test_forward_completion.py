import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from forward_completion import publish

from moex_bot.monitoring_labels import safe_reason
from moex_bot.monitoring_research import persistent_check, report_check

NOW = datetime(2026, 12, 4, 1, tzinfo=UTC)
START = NOW - timedelta(hours=4)


@pytest.fixture
def completed(tmp_path, monkeypatch):
    import forward_completion

    monkeypatch.setattr(forward_completion, "datetime", SimpleNamespace(now=lambda tz: NOW))
    path = tmp_path / "completion.json"
    report = tmp_path / "2026-12-03.json"
    report.write_text(json.dumps({"incomplete": False, "chain": {"head": "private"},
                                  "day": "2026-12-03", "execution_allowed": False}))
    result = {"status": "COMPLETE", "execution_allowed": False, "day": "2026-12-03",
              "report": str(report), "chain": {"head": "private"}}
    publish(path, START, result)
    return path, result


def test_complete_survives_reboot_and_contains_no_private_payload(completed):
    path, _ = completed
    props = {"ActiveState": "active", "Result": "success", "ExecMainStatus": "0",
             "ExecMainExitTimestampMonotonic": ""}
    assert report_check(lambda unit, prop: props.get(prop, ""), NOW, 20, path) == "OK"
    assert "private" not in path.read_text() and "report\"" not in path.read_text()
    assert persistent_check(path, NOW + timedelta(days=1)).endswith("stale")
    props["ExecMainStatus"] = "3"
    assert "incomplete evidence" in report_check(
        lambda unit, prop: props.get(prop, ""), NOW, 20, path)
    props["Result"] = "timeout"
    assert report_check(lambda unit, prop: props.get(prop, ""), NOW, 20, path).endswith("timeout")
    props["Result"] = "success"
    props["ExecMainStatus"] = "2"
    assert "generation failed" in report_check(
        lambda unit, prop: props.get(prop, ""), NOW, 20, path)
    props["ActiveState"] = "inactive"
    assert "timer inactive" in report_check(lambda unit, prop: props.get(prop, ""), NOW, 20, path)


def test_incomplete_survives_reboot_and_staleness_never_erases_it(completed):
    path, result = completed
    result["status"] = "INCOMPLETE"
    report = Path(result["report"])
    report.write_text(json.dumps({"incomplete": True, "chain": result["chain"],
                                  "day": result["day"], "execution_allowed": False}))
    result["diagnostics"] = {"source_classification": {
        "available": True, "gap_empty": 12, "open_empty": 0, "request_errors": 1,
        "unclassified": 0, "missed_slots": 0}}
    publish(path, START, result)
    props = {"ActiveState": "active", "Result": "success", "ExecMainStatus": "0"}
    value = report_check(lambda unit, prop: props.get(prop, ""), NOW, 20, path)
    assert "incomplete evidence; day=2026-12-03 gap_empty=12" in value
    assert "наблюдения неполны" in safe_reason(value)
    assert "incomplete evidence" in persistent_check(path, NOW + timedelta(days=2))
    assert "report stale" in persistent_check(path, NOW + timedelta(days=2))
    assert "также устарел" in safe_reason(persistent_check(path, NOW + timedelta(days=2)))


@pytest.mark.parametrize("mutation", [
    {"protocol": "wrong"}, {"execution_allowed": True}, {"status": "secret"},
    {"started_at": "2026-12-04"}, {"started_at": "2026-12-05T00:00:00+00:00"},
    {"finished_at": "2026-12-04"}, {"finished_at": "2026-12-01T00:00:00+00:00"},
    {"finished_at": "2026-12-05T00:00:00+00:00"}, {"day": "2026-12-07"},
    {"day": "bad"}, {"report_sha256": "bad"}, {"report_sha256": None},
])
def test_invalid_receipt_never_green(completed, mutation):
    path, _ = completed
    item = json.loads(path.read_text()) | mutation
    path.write_text(json.dumps(item))
    assert persistent_check(path, NOW).endswith("completion unknown")


@pytest.mark.parametrize("raw", ["null", "[]", "{}", "bad", "x" * 8193])
def test_corrupt_receipt(completed, raw):
    path, _ = completed
    path.write_text(raw)
    assert persistent_check(path, NOW).endswith("completion unknown")


def test_interrupted_or_failed_run_overwrites_old_success(completed):
    path, _ = completed
    publish(path, NOW)
    assert persistent_check(path, NOW).endswith("run unfinished")
    assert persistent_check(path, NOW + timedelta(days=3)).endswith("run unfinished")
    publish(path, NOW, {"status": "FAILED", "execution_allowed": False})
    assert persistent_check(path, NOW).endswith("generation failed")
    path.unlink()
    assert persistent_check(path, NOW).endswith("completion unknown")


@pytest.mark.parametrize("change", [{"status": "COMPLETE"}, {"chain": {}},
                                    {"execution_allowed": True}, {"status": "unknown"}])
def test_publisher_rejects_mismatch_and_keeps_running(completed, change):
    path, result = completed
    Path(result["report"]).write_text(json.dumps({"incomplete": True, "chain": result["chain"]}))
    publish(path, START)
    with pytest.raises(ValueError):
        publish(path, START, result | change)
    assert persistent_check(path, NOW).endswith("run unfinished")


def test_atomic_replace_failure_keeps_unfinished_and_cleans_temp(completed, monkeypatch):
    path, result = completed
    publish(path, START)
    def fail(*args):
        raise OSError("disk error")
    monkeypatch.setattr("forward_completion.os.replace", fail)
    with pytest.raises(OSError):
        publish(path, START, result)
    assert persistent_check(path, NOW).endswith("run unfinished")
    assert not list(path.parent.glob(".completion-*"))


@pytest.mark.parametrize("field,value", [("day", "2026-12-01"),
                                         ("execution_allowed", True), ("chain", {})])
def test_publisher_matches_report_identity(completed, field, value):
    path, result = completed
    report = Path(result["report"])
    report.write_text(json.dumps(json.loads(report.read_text()) | {field: value}))
    publish(path, START)
    with pytest.raises(ValueError, match="report_receipt_mismatch"):
        publish(path, START, result)
    assert persistent_check(path, NOW).endswith("run unfinished")


@pytest.mark.parametrize("code", [0, 3, 2])
def test_main_normal_and_no_observations(completed, monkeypatch, code):
    import forward_report

    path, result = completed
    bundle = path.parent / "bundle"
    bundle.mkdir()
    if code == 3:
        result["status"] = "INCOMPLETE"
        report = Path(result["report"])
        report.write_text(json.dumps(json.loads(report.read_text()) | {"incomplete": True}))
    if code == 2:
        result = {"status": "no_completed_observations", "execution_allowed": False}
    monkeypatch.setattr("sys.argv", ["forward_report", "--bundle", str(bundle), "--state",
                                     str(path.parent), "--completion-file", str(path)])
    monkeypatch.setattr(forward_report, "datetime", SimpleNamespace(now=lambda tz: START))
    monkeypatch.setattr(forward_report, "importlib",
                        SimpleNamespace(import_module=lambda _: object()))
    monkeypatch.setattr(forward_report, "generate", lambda *args: (result, code))
    monkeypatch.setattr(forward_report, "save_diagnostics", lambda *args: None)
    monkeypatch.setattr(forward_report, "notify_status", lambda *args: False)
    assert forward_report.main() == code
    assert json.loads(path.read_text())["status"] == (
        "COMPLETE" if code == 0 else "INCOMPLETE" if code == 3 else "FAILED")


def test_main_publishes_failure_before_reraising_and_rejects_explicit_day(
    completed, monkeypatch,
):
    import forward_report

    path, _ = completed
    bundle = path.parent / "bundle"
    bundle.mkdir()
    argv = ["forward_report", "--bundle", str(bundle), "--state", str(path.parent),
            "--completion-file", str(path)]
    monkeypatch.setattr("sys.argv", argv)
    def fail(*args):
        raise ValueError("private error")
    # Patch the consumer, not global importlib used by pytest's own monkeypatch resolver.
    monkeypatch.setattr(forward_report, "importlib", SimpleNamespace(import_module=fail))
    with pytest.raises(ValueError, match="private error"):
        forward_report.main()
    assert json.loads(path.read_text())["status"] == "FAILED"
    assert "private error" not in path.read_text()
    monkeypatch.setattr("sys.argv", argv + ["--day", "2026-12-02"])
    with pytest.raises(SystemExit) as exc:
        forward_report.main()
    assert exc.value.code == 2


def test_production_probe_uses_persistent_receipt():
    root = Path(__file__).resolve().parents[1]
    assert "receipt_path=RECEIPT" in (root / "src/moex_bot/monitoring_probes.py").read_text()
    dropin = (root / "deploy/research-report/report.conf").read_text()
    installer = (root / "scripts/ubuntu/install-research-report.sh").read_text()
    assert "--completion-file /var/lib/moex-research-report-status/completion.json" in dropin
    assert "SupplementaryGroups=moexresearchstatus" in dropin
    assert "-m 2775" in installer
    assert "forward_completion.py" in installer


def test_symlink_and_unreadable_receipt_denied(completed, monkeypatch):
    path, result = completed
    original = path.read_bytes()
    monkeypatch.setattr(Path, "is_symlink", lambda self: True)
    assert persistent_check(path, NOW).endswith("completion unknown")
    with pytest.raises(ValueError, match="symlink_denied"):
        publish(path, START, result)
    assert path.read_bytes() == original
    monkeypatch.setattr(Path, "is_symlink", lambda self: False)
    def denied(*args, **kwargs):
        raise PermissionError("private path")
    monkeypatch.setattr(Path, "open", denied)
    assert persistent_check(path, NOW).endswith("completion unknown")
