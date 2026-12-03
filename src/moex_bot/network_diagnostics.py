"""Credential-free transport evidence. Classification never changes retry policy."""
from __future__ import annotations

import errno
import socket
import ssl
from dataclasses import asdict, dataclass
from http.client import IncompleteRead, RemoteDisconnected
from urllib.error import HTTPError, URLError


@dataclass(frozen=True)
class NetworkEvidence:
    category: str
    phase: str
    errno: int | None = None
    http_status: int | None = None

    def as_dict(self) -> dict[str, str | int | None]:
        return asdict(self)

    def suffix(self) -> str:
        return (f"category={self.category} phase={self.phase} "
                f"errno={self.errno} http_status={self.http_status}")


class TransportFailure(URLError):
    """URLError-compatible wrapper carrying sanitized facts, not raw exception text."""

    def __init__(self, exc: BaseException, phase: str, prefix: str) -> None:
        self.evidence = network_evidence(exc, phase)
        super().__init__(prefix + "; " + self.evidence.suffix())


def network_evidence(exc: BaseException, phase: str = "unknown") -> NetworkEvidence:
    phase = phase if phase in {"request", "response_body", "response_schema"} else "unknown"
    current: BaseException | None = exc
    seen: set[int] = set()
    fallback = NetworkEvidence("unknown", phase)
    for _ in range(8):
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        if isinstance(current, TransportFailure):
            return current.evidence
        number = getattr(current, "errno", None)
        number = number if type(number) is int and number in {
            errno.ETIMEDOUT, errno.ECONNRESET, errno.ECONNREFUSED, errno.EHOSTUNREACH,
            errno.ENETUNREACH, errno.EPIPE, socket.EAI_AGAIN, socket.EAI_NONAME,
            10060, 10061, 10054, 11001,
        } else None
        if isinstance(current, HTTPError):
            code = current.code
            return NetworkEvidence("http", phase, http_status=(
                code if type(code) is int and 100 <= code <= 599 else None))
        if isinstance(current, ssl.SSLError):
            return NetworkEvidence("tls", phase)
        if isinstance(current, socket.gaierror):
            return NetworkEvidence("dns", phase, number)
        if isinstance(current, TimeoutError):
            return NetworkEvidence("timeout", phase, number)
        if isinstance(current, (IncompleteRead, RemoteDisconnected)):
            return NetworkEvidence("incomplete_response", phase)
        if isinstance(current, ConnectionResetError):
            return NetworkEvidence("connection_reset", phase, number)
        if isinstance(current, ConnectionRefusedError):
            return NetworkEvidence("connection_refused", phase, number)
        if isinstance(current, (ConnectionError, URLError, OSError)):
            fallback = NetworkEvidence("connection", phase, number)
        if isinstance(current, URLError) and isinstance(current.reason, BaseException):
            current = current.reason
        else:
            current = current.__cause__ or current.__context__
    return fallback
