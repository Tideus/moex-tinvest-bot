from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

from . import monitoring_long_once
from .monitoring_labels import intraday_read_failure
from .probe_errors import failure_kind, is_feed_root


def read_calendar_health(path: Path, now: datetime) -> str:
    try:
        path.stat()
    except FileNotFoundError:
        return "FAIL: calendar database missing"
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        last = db.execute("SELECT received_at, failures FROM refreshes "
                          "ORDER BY rowid DESC LIMIT 1").fetchone()
    if not last:
        return "FAIL: no refresh"
    age = (now - datetime.fromisoformat(last[0])).total_seconds()
    return "OK" if 0 <= age < 26 * 3600 and last[1] == 0 else "FAIL: stale/incomplete"


def read_outbox_health(path: Path, now: datetime) -> dict[str, int]:
    if now.tzinfo is None:
        raise ValueError("timezone required")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        pending = db.execute("SELECT count(*) FROM notification_outbox "
                             "WHERE status='pending' AND available_at<=?",
                             (now.astimezone(UTC).isoformat(),)).fetchone()[0]
        dead = db.execute("SELECT count(*) FROM notification_outbox "
                          "WHERE status='dead'").fetchone()[0]
    return {"pending_due": pending, "dead": dead}


def disk_status(total: int, free: int, settings: dict[str, Any]) -> str:
    pct = 100 * free / total if total else 0
    if pct < settings["disk_critical_pct"] or free < settings["disk_min_free_gib"] * 2**30:
        return f"CRITICAL: free={free / 2**30:.2f} GiB ({pct:.1f}%)"
    if pct < settings["disk_warn_pct"]:
        return f"WARNING: free={free / 2**30:.2f} GiB ({pct:.1f}%)"
    return "OK"


def request_probe(url: str, *, token: str = "", payload: dict[str, object] | None = None,
                  timeout: float = 10, block: str = "", xml: bool = False,
                  method_context: str = "") -> str:
    if method_context not in {"", "UsersService/GetAccounts", "SandboxService/GetSandboxAccounts"}:
        raise ValueError("unsupported probe method context")
    headers = {"Content-Type": "application/json", "User-Agent": "moex-tinvest-shadow/0.1"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(url, headers=headers,
                      data=None if payload is None else json.dumps(payload).encode())
    started = monotonic()
    stage = "request"  # DNS/TCP/TLS and waiting for response headers; not just TCP.

    def failure(message: str) -> str:
        return (message + f"; method={method_context}; stage={stage}"
                if method_context else message)

    try:
        with urlopen(request, timeout=timeout) as response:  # noqa: S310
            stage = "response_body"
            data = response.read(4 * 1024 * 1024)
        stage = "response_schema"
        if xml:
            root = ElementTree.fromstring(data)
            return "OK" if is_feed_root(root.tag) else failure("FAIL: RSS schema")
        raw = json.loads(data)
        if not isinstance(raw, dict) or (block and block not in raw):
            return failure("FAIL: response schema")
        if raw.get("ok") is False:
            return failure("FAIL: API rejected request")
        return "OK"
    except HTTPError as exc:
        return failure(f"FAIL: HTTP {exc.code}")
    except Exception as exc:
        # Never include URL/exception: Telegram URL contains a secret.
        return failure(f"FAIL: probe {failure_kind(exc)} ({monotonic() - started:.1f}s)")


def systemd(unit: str, property_name: str) -> str:
    try:
        result = subprocess.run(["systemctl", "show", unit, f"--property={property_name}",
                                 "--value"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return "unavailable"
    if result.returncode:
        return "unavailable"
    return result.stdout.strip()


def collect_resources(app: Path, state: Path, settings: dict[str, Any],
                    now: datetime) -> dict[str, str]:
    checks: dict[str, str] = {}
    memory = dict(line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())
    available = int(memory["MemAvailable"].split()[0])
    total_memory = int(memory["MemTotal"].split()[0])
    checks["memory:available"] = (
        "OK" if available / total_memory >= .05 else "WARNING: available memory <5%")
    for path in ("/", "/var/lib/moex-tinvest-bot", "/var/log/moex-tinvest-bot"):
        usage = shutil.disk_usage(path)
        checks[f"disk:{path}"] = disk_status(usage.total, usage.free, settings)
        statvfs = getattr(os, "statvfs", None)
        if not callable(statvfs):
            raise RuntimeError("inode monitoring requires POSIX statvfs")
        stats = statvfs(path)
        inode_pct = 100 * stats.f_favail / stats.f_files if stats.f_files else 100
        checks[f"inodes:{path}"] = "OK" if inode_pct >= 5 else f"CRITICAL: {inode_pct:.1f}% free"
    return checks


def collect_services(app: Path, state: Path, settings: dict[str, Any],
                    now: datetime) -> dict[str, str]:
    checks: dict[str, str] = {}
    once = monitoring_long_once.enrolled(state)
    units = ["long-once-sandbox" if once else "shadow", "intraday", "health",
             "daily-report", "maintenance", "prod-long-observer"]
    prod_settings = Path("/etc/moex-tinvest-bot/prod-long-once.json")
    try:
        if prod_settings.exists():
            from .prod_long_once_operator import load_settings

            if load_settings(prod_settings)["enabled"]:
                units.append("long-once-prod")
    except (OSError, ValueError):
        # Preserve all other service checks, but never silently declare PROD disabled.
        checks["timer:long-once-prod"] = "FAIL: PROD evidence or read-only API unavailable"
    if once:
        units.append("long-sandbox-verifier")
        active = systemd("moex-tinvest-shadow.timer", "ActiveState")
        enabled = systemd("moex-tinvest-shadow.timer", "UnitFileState")
        checks["timer:legacy-long-excluded"] = (
            "OK" if active == "inactive" and enabled in {"disabled", "masked"}
            else "FAIL: legacy LONG writer not disabled")
    if settings["calendar_required"]:
        units.append("calendar")
    for name in units:
        unit = f"moex-tinvest-{name}"
        active = systemd(unit + ".timer", "ActiveState")
        enabled = systemd(unit + ".timer", "UnitFileState")
        following = systemd(unit + ".timer", "NextElapseUSecRealtime")
        monotonic_next = systemd(unit + ".timer", "NextElapseUSecMonotonic")
        checks[f"timer:{name}"] = (
            "OK" if active == "active" and enabled in {"enabled", "enabled-runtime"} and any(
                value not in {"", "0", "n/a", "unavailable"}
                for value in (following, monotonic_next)) else f"FAIL: active={active}, no schedule"
        )
        if name != "health":
            result = systemd(unit + ".service", "Result")
            checks[f"service:{name}"] = "OK" if result == "success" else f"FAIL: result={result}"
        if name != "health" and systemd(unit + ".service", "ActiveState") == "activating":
            entered = systemd(unit + ".service", "StateChangeTimestampMonotonic")
            try:
                uptime = float(Path("/proc/uptime").read_text().split()[0])
                if uptime - int(entered) / 1_000_000 > 600:
                    checks[f"service:{name}"] = "FAIL: stuck activating >600s"
            except (ValueError, OSError):
                checks[f"service:{name}"] = "FAIL: cannot determine run duration"
    from .monitoring_research import KEY, RECEIPT, UNIT, report_check

    if systemd(UNIT + ".service", "LoadState") == "loaded":
        try:
            uptime = float(Path("/proc/uptime").read_text().split()[0])
            checks[KEY] = report_check(systemd, now, uptime, receipt_path=RECEIPT)
        except (ValueError, OSError):
            checks[KEY] = "FAIL: research report completion unknown"
    return checks


def collect_integrations(app: Path, state: Path, settings: dict[str, Any],
                    now: datetime) -> dict[str, str]:
    checks: dict[str, str] = {}
    services = json.loads((app / "config/services.json").read_text())
    timeout = settings["timeout_seconds"]
    checks["api:moex_iss"] = request_probe(
        services["moex"]["iss"] + "/engines/stock/markets/shares/boards/TQBR/securities.json"
        "?iss.only=securities&securities=SBER&iss.meta=off", timeout=timeout, block="securities")
    token = os.environ.get("MOEX_APIKEY", "")
    for dataset in ("tradestats", "orderstats", "obstats"):
        url = services["moex"]["algopack"] + f"/datashop/algopack/eq/{dataset}.json?" + urlencode({
            "date": now.astimezone(ZoneInfo("Europe/Moscow")).date().isoformat(),
            "latest": 1, "limit": 1, "iss.meta": "off"})
        checks[f"api:algopack_{dataset}"] = request_probe(
            url, token=token, timeout=timeout, block="data") if token else "FAIL: missing token"
    for env in ("sandbox", "prod"):
        if env not in settings["required_tinvest_environments"]:
            continue
        token = os.environ.get(f"T_INVEST_{env.upper()}_TOKEN", "")
        if not token:
            checks[f"api:tinvest_{env}"] = "FAIL: missing token"
            continue
        method = ("SandboxService/GetSandboxAccounts" if env == "sandbox"
                  else "UsersService/GetAccounts")
        checks[f"api:tinvest_{env}"] = request_probe(
            services["t_invest"][env + "_rest"]
            + "/tinkoff.public.invest.api.contract.v1." + method,
            token=token, payload={}, timeout=timeout, method_context=method)
    token = os.environ.get("T_INVEST_READONLY_TOKEN", "")
    if settings["calendar_required"]:
        checks["api:calendar"] = request_probe(
            services["t_invest"]["prod_rest"]
            + "/tinkoff.public.invest.api.contract.v1.InstrumentsService/TradingSchedules",
            token=token, payload={}, timeout=timeout) if token else "FAIL: missing token"
        try:
            checks["data:calendar"] = read_calendar_health(state / "data/events.sqlite3", now)
        except Exception:
            checks["data:calendar"] = "FAIL: storage/read error"
    telegram = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    for feed in json.loads((app / "config/geo_sources.json").read_text()):
        checks["api:geo_" + feed["source_id"]] = request_probe(
            feed["url"], timeout=timeout, xml=True)
    checks["api:telegram_chat"] = request_probe(
        services["telegram"]["api"] + f"/bot{telegram}/getChat",
        payload={"chat_id": os.environ.get("TELEGRAM_CHAT_ID", "")}, timeout=timeout,
        block="ok") if telegram else "FAIL: missing token"
    alerts_chat = os.environ.get("TELEGRAM_ALERT_CHAT_ID", "").strip()
    if alerts_chat:
        checks["api:telegram_alert_chat"] = request_probe(
            services["telegram"]["api"] + f"/bot{telegram}/getChat",
            payload={"chat_id": alerts_chat}, timeout=timeout, block="ok"
        ) if telegram else "FAIL: missing token"
    return checks


def collect_artifacts(app: Path, state: Path, settings: dict[str, Any],
                    now: datetime) -> dict[str, str]:
    checks: dict[str, str] = {}
    try:
        outbox = read_outbox_health(state / "data/notifications.sqlite3", now)
        checks["telegram:outbox"] = (
            "OK" if outbox["dead"] == 0 and outbox["pending_due"] <= 20 else f"FAIL: {outbox}")
    except Exception:
        checks["telegram:outbox"] = "FAIL: storage/read error"
    local = now.astimezone(ZoneInfo("Europe/Moscow"))
    once = monitoring_long_once.enrolled(state)
    if once:
        checks.update(monitoring_long_once.evidence(state, now))
    from .prod_long_once_operator import SETTINGS
    from .prod_once_observer import KEY, safe_observe

    checks[KEY] = str(safe_observe(SETTINGS, now)["check"])
    if local.weekday() < 5 and 625 <= local.hour * 60 + local.minute < 1140:
        limits = (("intraday", "intraday-plan-", settings["intraday_max_age_seconds"]),
                  ("long", "shadow-", settings["long_max_age_seconds"]))
        for kind, prefix, limit in limits:
            if kind == "long" and once:
                continue
            files = list((state / "artifacts").glob(prefix + "*.json"))
            # API probes may take time; a new artifact can appear after collection started.
            observed_at = max(now.timestamp(), datetime.now(UTC).timestamp())
            age = observed_at - max((p.stat().st_mtime for p in files), default=0)
            checks[f"data:{kind}"] = "OK" if 0 <= age <= limit else f"FAIL: age={age:.0f}s"
            if files:
                try:
                    latest_plan = max(files, key=lambda path: path.stat().st_mtime)
                    plan = json.loads(latest_plan.read_text())
                    quality = plan.get("quality", {})
                    checks[f"quality:{kind}"] = (
                        "OK" if quality.get("passed") is True else "FAIL: quality gate blocked")
                    if kind == "intraday" and quality.get("passed") is not True:
                        failure = intraday_read_failure(
                            plan.get("analysis_input", {}).get("read_failure"))
                        if failure:
                            checks[f"quality:{kind}"] = failure
                except Exception:
                    checks[f"quality:{kind}"] = "FAIL: artifact read/schema error"
    portfolios = list((state / "artifacts").glob("intraday-portfolio-*.json"))
    if portfolios and local.hour * 60 + local.minute >= 1120:
        latest = max(portfolios, key=lambda path: path.stat().st_mtime)
        try:
            payload = json.loads(latest.read_text())
            positions = payload.get("positions", {})
            checks["intraday:overnight_exposure"] = (
                "FAIL: last broker snapshot has positions after 18:40 MSK"
                if positions else "OK")
        except Exception:
            checks["intraday:overnight_exposure"] = "FAIL: broker snapshot read error"
    backups = [p for p in Path("/var/backups/moex-tinvest-bot").glob("moex-tinvest-*.tar.gz")
               if re.fullmatch(r"moex-tinvest-\d{8}T\d{6}Z\.tar\.gz", p.name)
               and not p.is_symlink() and p.stat().st_size > 0
               and p.with_name(p.name + ".sha256").is_file()]
    age = max(now.timestamp(), datetime.now(UTC).timestamp()) - max(
        (p.stat().st_mtime for p in backups), default=0)
    checks["backup:age"] = (
        "FAIL: backup missing" if not backups else
        "OK" if age <= settings["backup_max_age_hours"] * 3600 else "FAIL: backup stale")
    return checks


def collect(app: Path, state: Path, settings: dict[str, Any], now: datetime) -> dict[str, str]:
    checks: dict[str, str] = {}
    for name, collector in (
        ("resources", collect_resources), ("services", collect_services),
        ("integrations", collect_integrations), ("artifacts", collect_artifacts),
    ):
        try:
            checks.update(collector(app, state, settings, now))
        except Exception as exc:
            checks[f"collector:{name}"] = f"FAIL: {type(exc).__name__}; inspect collector logs"
    if settings.get("news_observer_enabled", False):
        from .news_observer import evidence

        checks.update(evidence(Path("/var/lib/moex-news-observer"), datetime.now(UTC)))
        checks["timer:news-observer"] = (
            "OK" if systemd("moex-news-observer.timer", "ActiveState") == "active"
            else "FAIL: news observer timer inactive")
    return checks
