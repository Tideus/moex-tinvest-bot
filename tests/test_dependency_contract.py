"""Pinned dependency behavior, without network, accounts or dotenv loading."""
import json
import re
import ssl
import tomllib
from datetime import datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def lock(path):
    result = {}
    for row in path.read_text().replace("\\\n", " ").splitlines():
        if not row or row.startswith("#"):
            continue
        name, version, hashes = re.fullmatch(r"([\w-]+)==([^ ]+) +(.+)", row).groups()
        assert hashes.strip()
        assert all(re.fullmatch(r"--hash=sha256:[a-f0-9]{64}", h) for h in hashes.split())
        result[name] = version
    return result


def test_runtime_is_exact_hashed_subset_of_dev_and_matches_metadata():
    runtime = lock(ROOT / "requirements/runtime.lock")
    dev = lock(ROOT / "requirements/dev.lock")
    assert runtime and all(dev.get(name) == value for name, value in runtime.items())
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert project["build-system"]["requires"] == ["hatchling==" + runtime["hatchling"]]
    for group in ("server", "integrations"):
        assert "moexalgo[dataframe]==" + runtime["moexalgo"] in (
            project["project"]["optional-dependencies"][group])


@pytest.mark.parametrize("script", ["install.sh", "update.sh"])
def test_deployment_cannot_resolve_unlocked_dependencies(script):
    text = (ROOT / "scripts/ubuntu" / script).read_text()
    block = text.split("# BEGIN SERVICE PYTHON INSTALL", 1)[1].split(
        "# END SERVICE PYTHON INSTALL", 1)[0]
    assert "--require-hashes --only-binary=:all:" in block
    assert "requirements/runtime.lock" in block
    assert "--no-deps --no-build-isolation" in block
    assert "-m pip check" in block
    assert "--upgrade pip" not in block
    assert "--exclude 'node_modules'" in text
    if script == "install.sh":
        assert "examples requirements scripts" in text


def test_mcp_lock_records_integrity_and_patched_overrides():
    manifest = json.loads((ROOT / "deploy/moex-mcp/package.json").read_text())
    locked = json.loads((ROOT / "deploy/moex-mcp/package-lock.json").read_text())
    assert locked["lockfileVersion"] == 3
    for name, version in manifest["overrides"].items():
        assert locked["packages"]["node_modules/" + name]["version"] == version
    for name, package in locked["packages"].items():
        if name:
            assert package["integrity"].startswith("sha512-")
            assert package["resolved"].startswith("https://registry.npmjs.org/")


def test_moexalgo_tls_verification_and_custom_ca_failure(monkeypatch):
    pytest.importorskip("moexalgo._tls")
    from moexalgo._tls import create_moex_ssl_context
    context = create_moex_ssl_context(trust_env=False)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname
    assert context.cert_store_stats()["x509_ca"] > 0
    monkeypatch.setenv("SSL_CERT_FILE", str(ROOT / "not-a-ca.pem"))
    with pytest.raises((OSError, ssl.SSLError)):
        create_moex_ssl_context(trust_env=True)


def test_moexalgo_pagination_resampling_and_future_cutoff(monkeypatch):
    httpx = pytest.importorskip("httpx")
    pytest.importorskip("moexalgo._tls")
    from moexalgo import session
    from moexalgo.features import common

    from moex_bot.integrations.moexalgo_data import MoexAlgoReadOnlyAdapter

    monkeypatch.setattr(session, "TOKEN", None)
    monkeypatch.setattr(session, "REQUEST_TIMEOUT", 0, raising=False)
    start = datetime(2025, 1, 15, 10)
    columns = ["begin", "end", "open", "high", "low", "close", "volume", "value"]
    rows = [[(start + timedelta(minutes=i)).isoformat(),
             (start + timedelta(minutes=i, seconds=59)).isoformat(),
             100+i, 100+i, 100+i, 100+i, 10, (100+i)*10] for i in range(1005)]
    offsets = []

    def respond(request):
        offset = int(request.url.params["start"])
        offsets.append(offset)
        assert "authorization" not in request.headers
        return httpx.Response(200, json={"candles": {
            "columns": columns, "data": rows[offset:offset+500]}})

    real_session = common.Session
    monkeypatch.setattr(common, "Session", lambda: real_session(
        transport=httpx.MockTransport(respond), trust_env=False))
    market = common.CommonMarket("stock", "shares", "TQBR", {})
    ticker = common.CommonTicker(market, "TQBR", "SBER", 2, False)
    args = {"start": "2025-01-15", "end": "2025-01-16"}
    one = ticker.candles(**args, period="1min").to_dict(orient="records")
    assert len(one) == 1005 and offsets == [0, 500, 1000, 1005]
    five = ticker.candles(**args, period="5min").to_dict(orient="records")
    assert len(five) == 201
    assert five[-1]["close"] == 1104 and five[-1]["volume"] == 50
    assert len(ticker.candles(**args, period="1min", latest=True)) == 1
    adapter = MoexAlgoReadOnlyAdapter(lambda *_: ticker,
                                    lambda *_: {"lotsize": 10, "minstep": 0.01})
    cutoff = (start + timedelta(minutes=60)).replace(
        tzinfo=__import__("zoneinfo").ZoneInfo("Europe/Moscow"))
    before = adapter.hourly_observation(secid="SBER", uid="test", board="TQBR",
                                       as_of=cutoff, period="1min")
    for row in rows[60:]:
        row[2:6] = [999999]*4
    after = adapter.hourly_observation(secid="SBER", uid="test", board="TQBR",
                                      as_of=cutoff, period="1min")
    assert before == after and before.price == 159
