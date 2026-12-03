"""Diagnostics-only launcher; frozen collector, retries and evidence remain unchanged."""
from __future__ import annotations

import importlib
import json
import os
import re
import runpy
import sys
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

BUNDLE = Path('/opt/moex-research-forward-20261112-r2')
STATE = Path('/var/lib/moex-research-forward-v2')


def emit(exc, phase, request):
    # This module is installed next to an exact copy of the common classifier.
    try:
        from network_diagnostics import network_evidence

        url = urlsplit(request.full_url)
        host, source, method = 'withheld', 'unknown', 'withheld'
        if url.hostname == 'invest-public-api.tbank.ru':
            match = re.fullmatch(
                r'/rest/tinkoff\.public\.invest\.api\.contract\.v1\.'
                r'(MarketDataService/(?:GetOrderBook|GetTradingStatus)|'
                r'InstrumentsService/(?:ShareBy|TradingSchedules))', url.path)
            if match:
                host, source, method = url.hostname, 'T-Invest/read-only', match[1]
        elif url.hostname == 'apim.moex.com':
            match = re.fullmatch(
                r'/iss/(datashop/algopack/eq/(?:tradestats|orderstats|obstats)/'
                r'(?:SBER|ROSN|CHMF)|calendars/stock/session|engines/stock/markets/'
                r'shares/boards/TQBR/securities/(?:SBER|ROSN|CHMF)/candles)\.json', url.path)
            if match:
                host, source, method = url.hostname, 'ALGOPACK/shared', match[1]
        packet = {'protocol': 'research-network-diagnostics-v1',
                  'observed_at': datetime.now(UTC).isoformat(), 'host': host,
                  'source': source, 'method': method, 'execution_allowed': False,
                  **network_evidence(exc, phase).as_dict()}
        print('NETWORK_READ_FAILURE ' + json.dumps(packet, sort_keys=True), flush=True)
    except Exception:
        pass  # Logging cannot swallow, replace or retry the original network failure.


class ObservedResponse:
    def __init__(self, response, request):
        self.response, self.request = response, request
        self.entered = response

    def __enter__(self):
        self.entered = self.response.__enter__()
        return self

    def __exit__(self, *args):
        return self.response.__exit__(*args)

    def __getattr__(self, name):
        return getattr(self.entered, name)

    def read(self, *args, **kwargs):
        try:
            return self.entered.read(*args, **kwargs)
        except Exception as exc:
            emit(exc, 'response_body', self.request)
            raise


class ObservedOpener:
    def __init__(self, opener):
        self.opener = opener

    def open(self, request, *args, **kwargs):
        try:
            response = self.opener.open(request, *args, **kwargs)
        except Exception as exc:
            emit(exc, 'request', request)
            raise
        return ObservedResponse(response, request)


def clean_environment(inherited):
    clean = {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8', 'PYTHONDONTWRITEBYTECODE': '1',
             'PYTHONNOUSERSITE': '1', 'PYTHONSAFEPATH': '1',
             'PYTHONPATH': str(BUNDLE), 'SSL_CERT_FILE': '/etc/ssl/certs/ca-certificates.crt'}
    for key in ('MOEX_APIKEY', 'T_INVEST_READONLY_TOKEN'):
        if inherited.get(key):
            clean[key] = inherited[key]
    return clean


def main():
    args = sys.argv[1:]
    child = args[:1] == ['--diagnostic-runtime']
    if child:
        args = args[1:]
    if args != ['--bundle', str(BUNDLE), '--state', str(STATE), 'run']:
        raise ValueError('diagnostics launcher scope mismatch')
    clean = clean_environment(dict(os.environ))
    if not child:
        # execve, not environ.clear(): discard the inherited /proc/pid/environ image too.
        os.execve('/usr/bin/python3', ['/usr/bin/python3', '-I', '-B',
                  str(Path(__file__).resolve()), '--diagnostic-runtime', *args], clean)
        raise AssertionError('exec returned')
    if dict(os.environ) != clean:
        raise ValueError('unexpected diagnostic child environment')
    sys.argv = [sys.argv[0], *args]
    # Python -I excludes user-controlled directories and the script directory.
    sys.path[:0] = [str(Path(__file__).resolve().parent), str(BUNDLE)]
    sources = importlib.import_module('forward_shadow.sources')
    original = sources.build_opener
    sources.build_opener = lambda *a, **kw: ObservedOpener(original(*a, **kw))
    runpy.run_module('forward_shadow.runtime', run_name='__main__')


if __name__ == '__main__':
    main()
