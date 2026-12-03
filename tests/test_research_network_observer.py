import importlib.util
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.error import URLError
from urllib.request import Request

import pytest

from moex_bot import network_diagnostics

ROOT = Path(__file__).resolve().parents[1]
SECRET = 'SECRET-token-payload-account'


@pytest.fixture
def observer(monkeypatch):
    monkeypatch.setitem(sys.modules, 'network_diagnostics', network_diagnostics)
    spec = importlib.util.spec_from_file_location(
        'research_network_observer_test', ROOT/'scripts/ops/research_network_observer.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def request():
    return Request('https://invest-public-api.tbank.ru/rest/'
                   'tinkoff.public.invest.api.contract.v1.MarketDataService/GetOrderBook?'
                   + SECRET, data=SECRET.encode(), headers={'Authorization': SECRET})


@pytest.mark.parametrize('phase', ['request', 'response_body'])
def test_frozen_transport_exception_identity_and_read_semantics_preserved(observer, capsys, phase):
    original = URLError(TimeoutError(SECRET))
    response = Mock()
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    response.read = Mock(side_effect=original)
    opener = Mock()
    opener.open = Mock(side_effect=original) if phase=='request' else Mock(return_value=response)
    req = request()
    with (pytest.raises(URLError) as caught,
          observer.ObservedOpener(opener).open(req, timeout=8) as wrapped):
        wrapped.read(4_000_001)
    assert caught.value is original
    opener.open.assert_called_once_with(req, timeout=8)
    raw = capsys.readouterr().out
    assert SECRET not in raw
    value = json.loads(raw.removeprefix('NETWORK_READ_FAILURE '))
    assert value['phase'] == phase and value['category'] == 'timeout'
    assert value['method'] == 'MarketDataService/GetOrderBook'
    assert value['execution_allowed'] is False
    if phase == 'response_body':
        response.read.assert_called_once_with(4_000_001)


def test_success_identical_data_headers_and_no_diagnostic(observer, capsys):
    response = io.BytesIO(b'{"ok":true}')
    response.headers = {'Content-Type': 'application/json'}
    opener = SimpleNamespace(open=Mock(return_value=response))
    with observer.ObservedOpener(opener).open(request(), timeout=8) as result:
        assert result.headers == response.headers
        assert result.read(4_000_001) == b'{"ok":true}'
    assert response.closed and not capsys.readouterr().out


def test_arbitrary_urls_and_exception_text_never_emitted(observer, capsys):
    observer.emit(URLError(SECRET), 'response_body', Request('https://unknown.invalid/'+SECRET))
    output = capsys.readouterr().out
    assert SECRET not in output and 'unknown.invalid' not in output
    assert json.loads(output.removeprefix('NETWORK_READ_FAILURE '))['method'] == 'withheld'


def test_environment_matches_frozen_positive_allowlist(observer):
    env = observer.clean_environment({'MOEX_APIKEY': 'market', 'T_INVEST_READONLY_TOKEN': 'read',
                                     'T_INVEST_PROD_TOKEN': SECRET, 'ACCOUNT_ID': SECRET,
                                     'LD_PRELOAD': SECRET, 'PYTHONPATH': SECRET})
    assert SECRET not in json.dumps(env)
    assert env['MOEX_APIKEY'] == 'market' and env['T_INVEST_READONLY_TOKEN'] == 'read'
    assert env['PYTHONPATH'] == str(observer.BUNDLE)


def test_logging_import_failure_preserves_original(observer, monkeypatch):
    monkeypatch.setitem(sys.modules, 'network_diagnostics', None)
    exc = URLError(SECRET)
    with pytest.raises(URLError) as caught:
        observer.ObservedOpener(SimpleNamespace(open=Mock(side_effect=exc))).open(request())
    assert caught.value is exc


def test_launcher_execs_before_import_and_patches_only_opener(observer, monkeypatch):
    args = ['--bundle', str(observer.BUNDLE), '--state', str(observer.STATE), 'run']
    monkeypatch.setattr(sys, 'argv', ['launcher', *args])
    monkeypatch.setenv('T_INVEST_PROD_TOKEN', SECRET)
    executed = Mock(side_effect=SystemExit)
    monkeypatch.setattr(observer.os, 'execve', executed)
    imported = Mock()
    monkeypatch.setattr(observer.importlib, 'import_module', imported)
    with pytest.raises(SystemExit):
        observer.main()
    imported.assert_not_called()
    executable, argv, env = executed.call_args.args
    assert executable == '/usr/bin/python3'
    assert argv[1:3] == ['-I', '-B'] and argv[4:] == ['--diagnostic-runtime', *args]
    assert SECRET not in json.dumps(env)
    # Do not clear the host environment: Windows drops empty Git config values on restore.
    monkeypatch.setattr(observer.os, 'environ', dict(env))
    monkeypatch.setattr(sys, 'path', list(sys.path))
    monkeypatch.setattr(sys, 'argv', ['launcher', '--diagnostic-runtime', *args])
    factory = Mock(return_value=object())
    source = SimpleNamespace(build_opener=factory)
    imported.return_value = source
    runtime = Mock()
    monkeypatch.setattr(observer.runpy, 'run_module', runtime)
    observer.main()
    assert isinstance(source.build_opener('handler'), observer.ObservedOpener)
    factory.assert_called_once_with('handler')
    runtime.assert_called_once_with('forward_shadow.runtime', run_name='__main__')
    assert sys.argv == ['launcher', *args]


@pytest.mark.skipif(sys.platform != 'linux', reason='Linux process environment image')
def test_exec_discards_secret_from_proc_environment(tmp_path):
    launcher = ROOT/'scripts/ops/research_network_observer.py'
    # Intercept only the test's child destination; production main supplies the exec environment.
    code = f'''
import importlib.util,os,sys
s=importlib.util.spec_from_file_location('wrapper',{str(launcher)!r})
m=importlib.util.module_from_spec(s);s.loader.exec_module(m)
original=os.execve
def execute(program,argv,env):
    check="from pathlib import Path; raw=Path('/proc/self/environ').read_bytes(); "
    check+="print('safe' if b'{SECRET}' not in raw else 'leaked')"
    original(program,[program,'-I','-c',check],env)
m.os.execve=execute
sys.argv=['launcher','--bundle',str(m.BUNDLE),'--state',str(m.STATE),'run']
m.main()
'''
    result = subprocess.run([sys.executable, '-I', '-c', code],
                            env=dict(os.environ, T_INVEST_PROD_TOKEN=SECRET),
                            text=True, capture_output=True, check=True, timeout=15)
    assert result.stdout.strip() == 'safe'


def test_installer_does_not_touch_frozen_data_or_restart():
    script = (ROOT/'scripts/ubuntu/install-research-network-diagnostics.sh').read_text()
    assert 'sha256sum --check --status BUNDLE_MANIFEST.sha256' in script
    assert 'systemctl' not in script and 'bot.env' not in script
    assert '/var/lib/moex-' not in script
