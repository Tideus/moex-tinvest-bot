"""Offline dependency parity; capture public ISS once, never load bot.env or submit orders."""
from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import asdict
from datetime import datetime
from importlib.metadata import version
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode
from urllib.request import urlopen

import httpx
from moexalgo import session
from moexalgo.features import common
from replay_decisions import comparison

from moex_bot.integrations.moexalgo_data import MoexAlgoReadOnlyAdapter

TICKERS = ("SBER", "ROSN", "CHMF")
CUTOFF = datetime.fromisoformat("2026-12-03T18:45:00+03:00")


def capture(path):
    result = {"source": "https://iss.moex.com/iss", "board": "TQBR", "series": {}}
    for ticker in TICKERS:
        result["series"][ticker] = {}
        for interval, start in ((1, "2026-12-01"), (60, "2026-11-03")):
            rows, offset, pages = [], 0, 0
            while True:
                url = (f"https://iss.moex.com/iss/engines/stock/markets/shares/boards/"
                       f"TQBR/securities/{ticker}/candles.json?")
                query = urlencode({"from": start, "till": "2026-12-03", "interval": interval,
                                   "start": offset, "iss.meta": "off"})
                with urlopen(url + query, timeout=30) as response:
                    block = json.load(response)["candles"]
                pages += 1
                if not block["data"]:
                    break
                rows.extend(block["data"])
                offset += len(block["data"])
            if not rows:
                raise ValueError(f"empty public data: {ticker}/{interval}")
            result["series"][ticker][str(interval)] = {
                "columns": block["columns"], "data": rows, "pages": pages, "from": start}
    path.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")


def evaluate(path):
    raw = path.read_bytes()
    source = json.loads(raw)
    output = {"data_sha256": hashlib.sha256(raw).hexdigest(),
              "versions": {p: version(p) for p in ("moexalgo", "httpx", "pandas", "numpy")},
              "candles": {}, "observations": {}, "signals": {}}
    session.TOKEN = None
    requests = []

    def respond(request):
        parts = request.url.path.split("/")
        ticker = parts[parts.index("securities") + 1]
        params = request.url.params
        block = source["series"][ticker][params["interval"]]
        offset = int(params.get("start", 0))
        columns = block["columns"]
        begin = columns.index("begin")
        rows = [r for r in block["data"]
                if params["from"][:10] <= r[begin][:10] <= params["till"][:10]]
        requests.append((ticker, params["interval"], offset))
        return httpx.Response(200, json={"candles": {
            "columns": columns, "data": rows[offset:offset+500]}})

    def ticker(secid, board):
        return common.CommonTicker(common.CommonMarket("stock", "shares", board, {}),
                                   board, secid, 2, False)

    real_session = common.Session
    transport = httpx.MockTransport(respond)
    with patch.object(common, "Session", lambda: real_session(
            transport=transport, trust_env=False)):
        adapter = MoexAlgoReadOnlyAdapter(ticker, lambda *_: {"lotsize": 10, "minstep": 0.01})
        for secid in TICKERS:
            output["candles"][secid] = {}
            for period, start in (("1min", "2026-12-01"), ("5min", "2026-12-01"),
                                  ("1h", "2026-11-03")):
                rows = ticker(secid, "TQBR").candles(start=start, end="2026-12-03",
                                                    period=period).to_dict(orient="records")
                output["candles"][secid][period] = rows
            output["observations"][secid] = asdict(adapter.hourly_observation(
                secid=secid, uid="public-parity-"+secid, board="TQBR", as_of=CUTOFF))
    for kind in ("long", "intraday"):
        expected, actual, extra = comparison(kind)
        if expected != actual:
            raise AssertionError(f"recorded {kind} decision changed")
        output["signals"][kind] = {"decision": actual, "extra": extra}
    output["requests"] = requests
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--capture", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.capture:
        capture(args.data)
    else:
        result = evaluate(args.data)
        text = json.dumps(result, default=str, ensure_ascii=False, sort_keys=True)
        if args.output:
            args.output.write_text(text, encoding="utf-8")
        else:
            print(text)


if __name__ == "__main__":
    main()
