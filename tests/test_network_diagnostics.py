import io
import json
import socket
import ssl
from http.client import IncompleteRead
from unittest.mock import Mock
from urllib.error import HTTPError, URLError

import pytest
from test_long_admission_watch import watch as watch

from moex_bot import news_observer
from moex_bot.integrations import tinvest_sandbox as broker
from moex_bot.long_verification_diagnostics import VerificationProgress
from moex_bot.network_diagnostics import TransportFailure, network_evidence
from moex_bot.probe_errors import failure_kind

SECRET = "SECRET-account-token-body-query"


@pytest.mark.parametrize(('exc', 'kind'), [
    (URLError(socket.gaierror(-2, SECRET)), 'dns'),
    (URLError(ssl.SSLError(SECRET)), 'tls'),
    (URLError(TimeoutError(SECRET)), 'timeout'),
    (URLError(ConnectionResetError(104, SECRET)), 'connection_reset'),
    (URLError(ConnectionRefusedError(111, SECRET)), 'connection_refused'),
    (IncompleteRead(SECRET.encode()), 'incomplete_response'),
    (URLError(SECRET), 'connection'),
    (RuntimeError(SECRET), 'unknown'),
])
def test_nested_errors_are_bounded_and_secret_free(exc, kind):
    detail = network_evidence(exc, 'response_body')
    assert detail.category == kind and detail.phase == 'response_body'
    assert SECRET not in json.dumps(detail.as_dict())
    wrapped = TransportFailure(exc, 'response_body', 'api=test')
    assert network_evidence(wrapped) == detail
    assert SECRET not in str(wrapped)


def test_cycles_and_untrusted_errno():
    exc = RuntimeError(SECRET)
    exc.__cause__ = exc
    assert network_evidence(exc, SECRET).phase == 'unknown'
    assert network_evidence(OSError(987654321, SECRET)).errno is None


def test_unknown_wrapper_cannot_make_long_recovery_permissive(watch):
    failure = VerificationProgress('entry_readback', 'GetSandboxOrderState').failure(
        TransportFailure(RuntimeError(SECRET), 'request', 'test'))
    assert failure['category'] == 'unexpected'
    assert not watch.recoverable({'version': 2, 'read_only': True, 'failure': failure})


@pytest.mark.parametrize('code', [400, 401, 403, 408, 429, 500, 503])
def test_http_status_survives_real_transport_and_long_classification(code, monkeypatch, watch):
    monkeypatch.setattr(broker.time, 'sleep', lambda _: None)
    opening = Mock(side_effect=HTTPError('https://bad/' + SECRET, code, SECRET, {}, None))
    monkeypatch.setattr(broker, 'urlopen', opening)
    with pytest.raises(TransportFailure) as caught:
        broker.UrlLibJsonTransport().post(
            broker.SANDBOX_BASE_URL + broker.GET_SANDBOX_ORDER_STATE_PATH,
            headers={'Authorization': SECRET}, payload={'accountId': SECRET}, timeout_seconds=1)
    failure = VerificationProgress('entry_readback', 'GetSandboxOrderState').failure(caught.value)
    assert failure['category'] == 'http' and failure['http_status'] == code
    assert failure['transport']['phase'] == 'request'
    assert watch.recoverable({'version': 2, 'read_only': True, 'failure': failure}) is (
        code in {408, 429, 500, 503})
    assert opening.call_count == (3 if code in {429, 500, 503} else 1)
    assert SECRET not in json.dumps(failure) + str(caught.value)


@pytest.mark.parametrize('phase', ['request', 'response_body'])
def test_real_transport_preserves_timeout_stage(phase, monkeypatch):
    monkeypatch.setattr(broker.time, 'sleep', lambda _: None)
    if phase == 'request':
        opening = Mock(side_effect=URLError(TimeoutError(SECRET)))
    else:
        class Response(io.BytesIO):
            def read(self, *args):
                raise TimeoutError(SECRET)
        opening = Mock(side_effect=lambda *args, **kwargs: Response())
    monkeypatch.setattr(broker, 'urlopen', opening)
    with pytest.raises(TransportFailure) as caught:
        broker.UrlLibJsonTransport().post(
            broker.SANDBOX_BASE_URL + broker.GET_SANDBOX_ORDERS_PATH,
            headers={}, payload={}, timeout_seconds=1)
    assert caught.value.evidence.category == 'timeout'
    assert caught.value.evidence.phase == phase
    assert 'stage=GetSandboxOrders' in str(caught.value)
    assert opening.call_count == 3


@pytest.mark.parametrize('url', [news_observer.RSS, news_observer.ISS + '&start=0'])
@pytest.mark.parametrize('phase', ['request', 'response_body'])
def test_rss_and_iss_transport_phase_is_not_inferred_from_timeout(url, phase, monkeypatch):
    class Response(io.BytesIO):
        def read(self, *args):
            raise TimeoutError(SECRET)
    opening = (Mock(side_effect=URLError(TimeoutError(SECRET))) if phase == 'request'
               else Mock(return_value=Response()))
    monkeypatch.setattr(news_observer, 'urlopen', opening)
    with pytest.raises(TransportFailure) as caught:
        news_observer.fetch_public(url, 1)
    assert caught.value.evidence.phase == phase
    assert failure_kind(caught.value) == 'timeout'
    assert ('MOEX/RSS' if url == news_observer.RSS else 'MOEX/ISS') in str(caught.value)
    assert SECRET not in str(caught.value)
    assert opening.call_count == 1  # Diagnostics must not add retries or alter timing policy.
