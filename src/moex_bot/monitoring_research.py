"""Separate completeness/freshness of the non-trading research night report."""
from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

UNIT = "moex-research-forward-report"
KEY = "data:research-report"
RECEIPT = Path("/var/lib/moex-research-report-status/completion.json")
DETAIL_PATTERN = (r"day=(\d{4}-\d{2}-\d{2}) gap_empty=(\d{1,6}) open_empty=(\d{1,6}) "
                  r"request_errors=(\d{1,6}) unclassified=(\d{1,6}) missed_slots=(\d{1,6})")


def persistent_check(path: Path, now: datetime) -> str:
    """The producer exports a small public receipt, never its private database/report."""
    base = "FAIL: research report "
    try:
        if path.is_symlink():
            raise ValueError("symlink")
        with path.open("rb") as stream:
            raw = stream.read(8193)
        if len(raw) > 8192:
            raise ValueError("size")
        item = json.loads(raw)
        if (item["protocol"] != "research-report-completion-v1"
                or item["execution_allowed"] is not False):
            raise ValueError("protocol")
        started = datetime.fromisoformat(item["started_at"])
        if started.utcoffset() is None or started > now:
            raise ValueError("start")
        status = item["status"]
        if status == "RUNNING":
            return base + "run unfinished"
        finished = datetime.fromisoformat(item["finished_at"])
        if finished.utcoffset() is None or not started <= finished <= now:
            raise ValueError("finish")
        if status == "FAILED":
            return base + "generation failed"
        if status not in {"COMPLETE", "INCOMPLETE"}:
            raise ValueError("status")
        local = now.astimezone(ZoneInfo("Europe/Moscow"))
        day = datetime.strptime(item["day"], "%Y-%m-%d").date()
        if day > finished.astimezone(local.tzinfo).date():
            raise ValueError("future day")
        if not re.fullmatch(r"[0-9a-f]{64}", item["report_sha256"]):
            raise ValueError("digest")
        due_date = (local - timedelta(minutes=12)).date() - timedelta(days=1)
        due = datetime.combine(due_date, time(23, 57), local.tzinfo)
        # Fresh generation != fresh observations; always preserve frozen completeness.
        if status == "INCOMPLETE":
            detail = item.get("detail", "")
            match = re.fullmatch("RESEARCH_REPORT_V1 " + DETAIL_PATTERN, detail)
            answer = base + "incomplete evidence"
            if match and match[1] == item["day"]:
                answer += "; " + detail.removeprefix("RESEARCH_REPORT_V1 ")
            if finished < due:
                answer += "; report stale"
            return answer
        return base + "stale" if finished < due else "OK"
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return base + "completion unknown"


def report_check(show: Callable[[str, str], str], now: datetime, uptime: float,
                 receipt_path: Path | None = None) -> str:
    if show(UNIT + ".timer", "ActiveState") != "active":
        return "FAIL: research report timer inactive"
    result = show(UNIT + ".service", "Result")
    if result == "timeout":
        return "FAIL: research report timeout"
    if result != "success":
        return "FAIL: research report generation failed"
    status = show(UNIT + ".service", "ExecMainStatus")
    if receipt_path is not None:
        if status not in {"0", "3"}:
            return "FAIL: research report generation failed"
        value = persistent_check(receipt_path, now)
        if status == "3" and value == "OK":
            return "FAIL: research report incomplete evidence"
        return value
    if status == "3":
        # Counts explain a frozen failure; no category turns an incomplete report green.
        detail = show(UNIT + ".service", "StatusText")
        match = re.fullmatch("RESEARCH_REPORT_V1 " + DETAIL_PATTERN, detail)
        base = "FAIL: research report incomplete evidence"
        if match:
            local = now.astimezone(ZoneInfo("Europe/Moscow"))
            due = (local - timedelta(minutes=12)).date() - timedelta(days=1)
            if match[1] == due.isoformat():
                return base + "; " + detail.removeprefix("RESEARCH_REPORT_V1 ")
        return base
    if status != "0":
        return "FAIL: research report generation failed"
    try:
        stamp = int(show(UNIT + ".service", "ExecMainExitTimestampMonotonic")) / 1_000_000
    except ValueError:
        return "FAIL: research report completion unknown"
    if stamp <= 0 or uptime < stamp:
        return "FAIL: research report completion unknown"
    local = now.astimezone(ZoneInfo("Europe/Moscow"))
    # Allow the 23:57 run 15 minutes to finish. This is generator freshness,
    # not an assumption that every calendar day is an exchange trading day.
    due_date = (local - timedelta(minutes=12)).date() - timedelta(days=1)
    due = datetime.combine(due_date, time(23, 57), local.tzinfo)
    finished = local - timedelta(seconds=uptime - stamp)
    if finished < due:
        return "FAIL: research report stale"
    return "OK"
