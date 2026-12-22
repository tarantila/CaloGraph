"""Bounded, DNS-pinned JSON transport for model discovery and generation."""

from __future__ import annotations

import http.client
import io
import ipaddress
import json
import re
import socket
import ssl
import threading
import time
from collections.abc import Buffer, Iterator
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlencode, urlsplit

from app.config import settings

OutboundCode = Literal[
    "destination_blocked",
    "timeout",
    "unavailable",
    "invalid_response",
    "authentication",
    "rate_limited",
    "http_error",
]

_PUBLIC_MESSAGES: dict[OutboundCode, str] = {
    "destination_blocked": "The configured provider destination is not allowed.",
    "timeout": "The provider request timed out.",
    "unavailable": "The provider is unavailable.",
    "invalid_response": "The provider returned an invalid response.",
    "authentication": "The provider rejected the configured credentials.",
    "rate_limited": "The provider temporarily rate limited the request.",
    "http_error": "The provider request failed.",
}
MAX_PROVIDER_RESPONSE_BYTES = 256 * 1024
MAX_SUBSCRIPTION_MODEL_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_PROVIDER_REQUEST_BYTES = 256 * 1024
MAX_MEDIA_PROVIDER_REQUEST_BYTES = 16 * 1024 * 1024
MAX_PROVIDER_TIMEOUT_SECONDS = 300
MAX_OAUTH_BODY_BYTES = 64 * 1024
OAUTH_TERMINAL_REFRESH_ERRORS = frozenset({
    "invalid_grant", "invalid_refresh_token", "refresh_token_reused", "token_expired",
})
_SAFE_OAUTH_ERRORS = frozenset({
    "invalid_request", "unauthorized_client", "access_denied", "unsupported_response_type",
    "invalid_scope", "server_error", "temporarily_unavailable", "invalid_grant",
    "invalid_client", "authorization_pending", "slow_down", "expired_token",
}) | OAUTH_TERMINAL_REFRESH_ERRORS
_CHATGPT_AUTH_HOST = "https://auth.openai.com"
_CHATGPT_AUTH_PATHS = frozenset({
    "/api/accounts/deviceauth/usercode", "/api/accounts/deviceauth/token",
    "/oauth/token", "/oauth/revoke", "/.well-known/jwks.json",
})
_DNS_WORKERS = 4
_DNS_EXECUTOR = ThreadPoolExecutor(max_workers=_DNS_WORKERS, thread_name_prefix="ai-provider-dns")
_DNS_SLOTS = threading.BoundedSemaphore(_DNS_WORKERS)
_HEADER_NAME = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
_FORBIDDEN_HEADER_NAMES = frozenset(
    {"host", "connection", "content-length", "transfer-encoding", "proxy-authorization", "proxy-connection"}
)
_ALLOWED_HEADER_NAMES = frozenset(
    {"authorization", "x-api-key", "anthropic-version", "x-goog-api-key"}
)
_BLOCKED_ADDRESS_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in (
        "169.254.0.0/16",
        "224.0.0.0/4",
        "240.0.0.0/4",
        "fe80::/10",
        "ff00::/8",
    )
)
_PRIVATE_ADDRESS_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8", "::1/128", "fc00::/7")
)


class OutboundError(Exception):
    """Safe transport failure with no URL, request header, or response body."""

    def __init__(
        self, code: OutboundCode, *, status: int | None = None,
        fallback_safe: bool = False, oauth_error: str | None = None,
    ) -> None:
        self.code = code
        self.status = status
        self.oauth_error = oauth_error if oauth_error in _SAFE_OAUTH_ERRORS else None
        self.fallback_safe = fallback_safe or (
            status == 429 and code == "rate_limited"
        ) or (status == 503 and code == "unavailable")
        super().__init__(f"{_PUBLIC_MESSAGES[code]}{f' (HTTP {status})' if status is not None else ''}")


@dataclass(frozen=True, slots=True)
class _Address:
    family: int
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address


@dataclass(frozen=True, slots=True)
class _Endpoint:
    scheme: str
    host: str
    port: int
    path: str

    @property
    def base_url(self) -> str:
        display_host = f"[{self.host}]" if ":" in self.host else self.host
        default_port = (self.scheme == "https" and self.port == 443) or (self.scheme == "http" and self.port == 80)
        authority = display_host if default_port else f"{display_host}:{self.port}"
        return f"{self.scheme}://{authority}{self.path}"


class _DeadlineReader(io.RawIOBase):
    """Socket file adapter which reapplies the absolute deadline on every recv."""

    def __init__(
        self,
        sock: socket.socket | ssl.SSLSocket,
        stream: io.RawIOBase,
        deadline: float,
        timeout_cap: float,
    ) -> None:
        super().__init__()
        self._sock, self._stream = sock, stream
        self._deadline, self._timeout_cap = deadline, timeout_cap

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Buffer, /) -> int:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("provider request deadline elapsed")
        self._sock.settimeout(min(self._timeout_cap, remaining))
        return self._stream.readinto(buffer)

    def close(self) -> None:
        if not self.closed:
            self._stream.close()
        super().close()


class _DeadlineSocket:
    """Narrow socket facade used by http.client, with absolute I/O deadlines."""

    def __init__(self, sock: socket.socket | ssl.SSLSocket, deadline: float, timeout_cap: float) -> None:
        self._sock, self._deadline, self._timeout_cap = sock, deadline, timeout_cap

    def _apply_timeout(self) -> None:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("provider request deadline elapsed")
        self._sock.settimeout(min(self._timeout_cap, remaining))

    def settimeout(self, _timeout: float | None) -> None:
        self._apply_timeout()

    def sendall(self, data: bytes, flags: int = 0) -> None:
        self._apply_timeout()
        self._sock.sendall(data, flags)

    def makefile(self, mode: str = "r", buffering: int | None = None, *, encoding: str | None = None,
                 errors: str | None = None, newline: str | None = None) -> io.BufferedReader:
        del buffering, encoding, errors, newline
        if mode not in {"r", "rb"}:
            raise ValueError("provider transport only reads response bytes")
        stream = self._sock.makefile("rb", buffering=0)
        return io.BufferedReader(_DeadlineReader(self._sock, stream, self._deadline, self._timeout_cap))

    def close(self) -> None:
        self._sock.close()

    def __getattr__(self, name: str) -> object:
        return getattr(self._sock, name)


def _endpoint(value: str) -> _Endpoint:
    if not isinstance(value, str) or not value or len(value) > 2048:
        raise OutboundError("destination_blocked")
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        raise OutboundError("destination_blocked") from None
    if (
        parsed.scheme.lower() not in {"http", "https"}
        or not parsed.netloc
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or "\\" in parsed.path
        or "%" in hostname
        or "%" in parsed.path
        or any(part in {".", ".."} for part in parsed.path.split("/"))
        or any(ord(char) <= 32 or ord(char) == 127 for char in value)
    ):
        raise OutboundError("destination_blocked")
    try:
        host = hostname.rstrip(".").encode("idna").decode("ascii").lower()
    except UnicodeError:
        raise OutboundError("destination_blocked") from None
    if not host or host.startswith("."):
        raise OutboundError("destination_blocked")
    if port == 0:
        raise OutboundError("destination_blocked")
    try:
        host = ipaddress.ip_address(host).compressed
    except ValueError:
        if not re.fullmatch(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)(?:\.(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?))*", host):
            raise OutboundError("destination_blocked") from None
    scheme = parsed.scheme.lower()
    return _Endpoint(
        scheme,
        host,
        port if port is not None else (443 if scheme == "https" else 80),
        parsed.path.rstrip("/"),
    )


def _ip_allowed(address: ipaddress.IPv4Address | ipaddress.IPv6Address, *, native: bool) -> bool:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if any(address in network for network in _BLOCKED_ADDRESS_NETWORKS):
        return False
    private = any(address in network for network in _PRIVATE_ADDRESS_NETWORKS)
    if address.is_unspecified or address.is_multicast or (address.is_reserved and not private):
        return False
    return address.is_global if native else (private or address.is_global)


def _resolve(host: str, port: int, deadline: float, timeout_seconds: int, *, native: bool) -> tuple[_Address, ...]:
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        answers: tuple[_Address, ...] = (
            _Address(socket.AF_INET6 if literal.version == 6 else socket.AF_INET, literal),
        )
    else:
        if not _DNS_SLOTS.acquire(blocking=False):
            raise OutboundError("unavailable")
        future = _DNS_EXECUTOR.submit(socket.getaddrinfo, host, port, 0, socket.SOCK_STREAM)
        future.add_done_callback(lambda _future: _DNS_SLOTS.release())
        try:
            rows = future.result(timeout=min(timeout_seconds, max(0.0, deadline - time.monotonic())))
        except FutureTimeout:
            raise OutboundError("timeout", fallback_safe=True) from None
        except OSError:
            raise OutboundError("unavailable", fallback_safe=True) from None
        answers_list: list[_Address] = []
        seen: set[tuple[int, str]] = set()
        for family, _socktype, _protocol, _canonical_name, sockaddr in rows:
            if family not in (socket.AF_INET, socket.AF_INET6):
                continue
            try:
                address = ipaddress.ip_address(sockaddr[0])
            except (TypeError, ValueError):
                raise OutboundError("destination_blocked") from None
            if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
                address = address.ipv4_mapped
                family = socket.AF_INET
            key = (family, str(address))
            if key not in seen:
                seen.add(key)
                answers_list.append(_Address(family, address))
        answers = tuple(answers_list)
    if not answers or any(not _ip_allowed(item.ip, native=native) for item in answers):
        # `native` is set by the caller below, never inferred from DNS.
        raise OutboundError("destination_blocked")
    return answers


class _PinnedConnection:
    """Construct one socket directly to a prevalidated numeric address."""

    def __init__(self, endpoint: _Endpoint, address: _Address, deadline: float) -> None:
        self.endpoint, self.address, self.deadline = endpoint, address, deadline
        self.sock: socket.socket | ssl.SSLSocket | None = None

    def connect(self, timeout_seconds: int) -> socket.socket | ssl.SSLSocket:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise OutboundError("timeout")
        raw = socket.socket(self.address.family, socket.SOCK_STREAM)
        raw.settimeout(min(float(timeout_seconds), remaining))
        destination = (str(self.address.ip), self.endpoint.port)
        try:
            if self.address.family == socket.AF_INET6:
                raw.connect((destination[0], destination[1], 0, 0))
            else:
                raw.connect(destination)
        except TimeoutError:
            raw.close()
            raise OutboundError("timeout", fallback_safe=True) from None
        except OSError:
            raw.close()
            raise OutboundError("unavailable", fallback_safe=True) from None
        try:
            peer = ipaddress.ip_address(raw.getpeername()[0])
            if peer != self.address.ip:
                raise OutboundError("destination_blocked")
            connected: socket.socket | ssl.SSLSocket = raw
            if self.endpoint.scheme == "https":
                remaining = self.deadline - time.monotonic()
                if remaining <= 0:
                    raise OutboundError("timeout")
                raw.settimeout(min(float(timeout_seconds), remaining))
                connected = ssl.create_default_context().wrap_socket(raw, server_hostname=self.endpoint.host)
                connected.settimeout(min(float(timeout_seconds), self.deadline - time.monotonic()))
            self.sock = connected
            return connected
        except BaseException:
            raw.close()
            raise


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, endpoint: _Endpoint, address: _Address, deadline: float, timeout_seconds: int) -> None:
        super().__init__(endpoint.host, endpoint.port, timeout=min(timeout_seconds, max(0.001, deadline - time.monotonic())))
        self._endpoint, self._address = endpoint, address
        self._deadline, self._timeout_seconds = deadline, timeout_seconds

    def connect(self) -> None:
        pinned = _PinnedConnection(self._endpoint, self._address, self._deadline)
        self.sock = _DeadlineSocket(pinned.connect(self._timeout_seconds), self._deadline, float(self._timeout_seconds))


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, endpoint: _Endpoint, address: _Address, deadline: float, timeout_seconds: int) -> None:
        super().__init__(endpoint.host, endpoint.port, timeout=min(timeout_seconds, max(0.001, deadline - time.monotonic())))
        self._endpoint, self._address = endpoint, address
        self._deadline, self._timeout_seconds = deadline, timeout_seconds

    def connect(self) -> None:
        pinned = _PinnedConnection(self._endpoint, self._address, self._deadline)
        self.sock = _DeadlineSocket(pinned.connect(self._timeout_seconds), self._deadline, float(self._timeout_seconds))


def _validate_path(path: str) -> str:
    if (
        not isinstance(path, str)
        or not path.startswith("/")
        or path.startswith("//")
        or "?" in path
        or "#" in path
        or "\\" in path
        or "%" in path
        or any(ord(char) <= 32 or ord(char) == 127 for char in path)
    ):
        raise OutboundError("destination_blocked")
    segments = path.split("/")[1:]
    if not segments or any(segment in {"", ".", ".."} for segment in segments):
        raise OutboundError("destination_blocked")
    if any(not re.fullmatch(r"[A-Za-z0-9_.~-]+", segment) for segment in segments):
        raise OutboundError("destination_blocked")
    return path


def _validate_request_path(endpoint: _Endpoint, path: str, *, native: bool, post: bool) -> str:
    if (
        native and post
        and endpoint.base_url == "https://generativelanguage.googleapis.com/v1beta"
        and isinstance(path, str)
        and re.fullmatch(r"/models/[A-Za-z0-9_.-]{1,200}:generateContent", path)
    ):
        # Only this fixed native action uses a colon. The remaining path still
        # passes all ordinary segment, traversal and character checks.
        _validate_path(path.removesuffix(":generateContent"))
        return path
    return _validate_path(path)


def _validate_headers(headers: dict[str, str], *, subscription_models: bool = False) -> None:
    if not isinstance(headers, dict) or len(headers) > 12:
        raise OutboundError("destination_blocked")
    for name, value in headers.items():
        if (
            not isinstance(name, str)
            or not _HEADER_NAME.fullmatch(name)
            or name.lower() in _FORBIDDEN_HEADER_NAMES
            or (name.lower() not in _ALLOWED_HEADER_NAMES and not (
                subscription_models and name.lower() in {"chatgpt-account-id", "originator", "user-agent"}
            ))
            or not isinstance(value, str)
            or len(value) > 16_384
            or any(ord(char) < 32 or ord(char) > 126 for char in value)
        ):
            raise OutboundError("destination_blocked")


def _validate_subscription_model_request(endpoint: _Endpoint, path: str, headers: dict[str, str]) -> None:
    """Allow the fixed experimental ChatGPT catalog request's extra headers only."""
    if endpoint.base_url != "https://chatgpt.com/backend-api/codex" or path != "/models?client_version=0.170.0":
        raise OutboundError("destination_blocked")
    _validate_headers(headers, subscription_models=True)
    if set(name.lower() for name in headers) != {"authorization", "chatgpt-account-id", "originator", "user-agent"}:
        raise OutboundError("destination_blocked")
    if headers.get("Originator") != "CaloGraph" or headers.get("User-Agent") != "CaloGraph/0.1 (Nutrition Expert)":
        raise OutboundError("destination_blocked")


def _fetch_provider_json(
    base_url: str,
    path: str,
    *,
    headers: dict[str, str],
    timeout_seconds: int,
    native: bool,
    request_body: bytes | None = None,
    max_request_bytes: int = MAX_PROVIDER_REQUEST_BYTES,
    _request_content_type: Literal["application/json", "application/x-www-form-urlencoded"] = "application/json",
    _accepted_statuses: tuple[int, ...] = (),
    _allow_oauth_error: bool = False,
    _allow_empty_success: bool = False,
    _return_status: bool = False,
    _subscription_models: bool = False,
) -> object:
    """Fetch one bounded JSON resource from a fixed native or allowlisted host."""
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, int)
        or not 1 <= timeout_seconds <= MAX_PROVIDER_TIMEOUT_SECONDS
        or not isinstance(native, bool)
        or _request_content_type not in {"application/json", "application/x-www-form-urlencoded"}
        or not isinstance(_allow_oauth_error, bool)
        or not isinstance(_allow_empty_success, bool)
        or not isinstance(_return_status, bool)
        or not isinstance(_subscription_models, bool)
        or not isinstance(_accepted_statuses, tuple)
        or any(isinstance(item, bool) or not isinstance(item, int) or not 100 <= item <= 599 for item in _accepted_statuses)
        or isinstance(max_request_bytes, bool)
        or not isinstance(max_request_bytes, int)
        or not MAX_PROVIDER_REQUEST_BYTES <= max_request_bytes <= MAX_MEDIA_PROVIDER_REQUEST_BYTES
        or (request_body is not None and (
            not isinstance(request_body, bytes) or not 1 <= len(request_body) <= max_request_bytes
        ))
    ):
        raise OutboundError("destination_blocked")
    endpoint = _endpoint(base_url)
    if _subscription_models:
        if not native or request_body is not None:
            raise OutboundError("destination_blocked")
        _validate_subscription_model_request(endpoint, path, headers)
        relative_path = path
    else:
        relative_path = _validate_request_path(endpoint, path, native=native, post=request_body is not None)
        _validate_headers(headers)
    # The fixed metadata catalog includes sizeable model instructions. Its
    # separately bounded allowance never applies to other provider or OAuth I/O.
    response_limit = MAX_SUBSCRIPTION_MODEL_RESPONSE_BYTES if _subscription_models else MAX_PROVIDER_RESPONSE_BYTES
    body_limit = min(response_limit, MAX_OAUTH_BODY_BYTES) if (_allow_oauth_error or _return_status) else response_limit
    if native:
        if endpoint.scheme != "https" or endpoint.port != 443:
            raise OutboundError("destination_blocked")
    else:
        try:
            allowed = {_endpoint(item.strip()).base_url for item in settings.ai_allowed_endpoints.split(",") if item.strip()}
        except OutboundError:
            raise OutboundError("destination_blocked") from None
        if endpoint.base_url not in allowed:
            raise OutboundError("destination_blocked")

    target_path = f"{endpoint.path}{relative_path}"
    if len(target_path) > 2_500:
        raise OutboundError("destination_blocked")
    deadline = time.monotonic() + timeout_seconds
    addresses = _resolve(endpoint.host, endpoint.port, deadline, timeout_seconds, native=native)
    # Every answer is checked before selecting one. A failed connect never retries
    # against another address or asks the resolver to look up the hostname again.
    selected = addresses[0]
    if not native and endpoint.scheme == "http" and any(address.ip.is_global for address in addresses):
        raise OutboundError("destination_blocked")
    connection: http.client.HTTPConnection
    if endpoint.scheme == "https":
        connection = _PinnedHTTPSConnection(endpoint, selected, deadline, timeout_seconds)
    else:
        connection = _PinnedHTTPConnection(endpoint, selected, deadline, timeout_seconds)
    response: http.client.HTTPResponse | None = None
    try:
        if time.monotonic() >= deadline:
            raise OutboundError("timeout")
        connection.putrequest("POST" if request_body is not None else "GET", target_path, skip_accept_encoding=True)
        connection.putheader("Accept", "application/json")
        connection.putheader("Accept-Encoding", "identity")
        connection.putheader("Connection", "close")
        for name, value in headers.items():
            connection.putheader(name, value)
        if request_body is not None:
            connection.putheader("Content-Type", _request_content_type)
            connection.putheader("Content-Length", str(len(request_body)))
            connection.endheaders(request_body)
        else:
            connection.endheaders()
        if connection.sock is not None:
            connection.sock.settimeout(min(float(timeout_seconds), max(0.001, deadline - time.monotonic())))
        response = connection.getresponse()
        status = response.status
        accepted_status = status in _accepted_statuses
        oauth_error_status = _allow_oauth_error and status in (400, 401, 403)
        empty_success = _allow_empty_success and status == 200
        if status in (401, 403) and not accepted_status and not oauth_error_status:
            raise OutboundError("authentication", status=status)
        if status == 429:
            raise OutboundError("rate_limited", status=status)
        if 500 <= status <= 599:
            raise OutboundError("unavailable", status=status)
        if not 200 <= status <= 299 and not accepted_status and not oauth_error_status:
            raise OutboundError("http_error", status=status)
        if accepted_status:
            return (status, None) if _return_status else None
        content_encoding = response.getheader("Content-Encoding", "identity").strip().lower()
        content_type = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
        valid_content_type = content_type == "application/json" or content_type.endswith("+json")
        if empty_success and not content_type:
            valid_content_type = True
        if content_encoding not in {"", "identity"} or not valid_content_type:
            raise OutboundError("invalid_response", status=status)
        content_length = response.getheader("Content-Length")
        if content_length is not None:
            try:
                if int(content_length) > body_limit:
                    raise OutboundError("invalid_response", status=status)
            except ValueError:
                raise OutboundError("invalid_response", status=status) from None
        if connection.sock is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise OutboundError("timeout")
            connection.sock.settimeout(min(float(timeout_seconds), remaining))
        body = bytearray()
        while len(body) <= body_limit:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise OutboundError("timeout")
            if connection.sock is not None:
                connection.sock.settimeout(min(float(timeout_seconds), remaining))
            chunk = response.read1(min(16 * 1024, body_limit + 1 - len(body)))
            if not chunk:
                break
            body.extend(chunk)
        if time.monotonic() >= deadline:
            raise OutboundError("timeout")
        if len(body) > body_limit:
            raise OutboundError("invalid_response", status=status)
        if empty_success:
            if not body:
                return None
            raise OutboundError("invalid_response", status=status)
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
            raise OutboundError("invalid_response", status=status) from None
        if oauth_error_status:
            raw_error = payload.get("error") if isinstance(payload, dict) else None
            safe_error = raw_error if isinstance(raw_error, str) and raw_error in _SAFE_OAUTH_ERRORS else None
            raise OutboundError("http_error", status=status, oauth_error=safe_error)
        return (status, payload) if _return_status else payload
    except OutboundError:
        raise
    except TimeoutError:
        raise OutboundError("timeout") from None
    except (OSError, ssl.SSLError, http.client.HTTPException, UnicodeError):
        raise OutboundError("unavailable") from None
    finally:
        if response is not None:
            response.close()
        connection.close()


def _fetch_chatgpt_auth(
    path: str,
    body: bytes,
    *,
    content_type: Literal["application/json", "application/x-www-form-urlencoded"],
    timeout_seconds: int,
    accepted_statuses: tuple[int, ...] = (),
    allow_oauth_error: bool = False,
    allow_empty_success: bool = False,
    return_status: bool = False,
) -> object:
    if path not in _CHATGPT_AUTH_PATHS or len(body) > MAX_OAUTH_BODY_BYTES:
        raise OutboundError("destination_blocked")
    return _fetch_provider_json(
        _CHATGPT_AUTH_HOST, path, headers={}, timeout_seconds=timeout_seconds, native=True,
        request_body=body, _request_content_type=content_type, _accepted_statuses=accepted_statuses,
        _allow_oauth_error=allow_oauth_error, _allow_empty_success=allow_empty_success,
        _return_status=return_status,
    )


def fetch_chatgpt_auth_json(
    path: str, body: bytes, *, timeout_seconds: int, accepted_statuses: tuple[int, ...] = (),
) -> tuple[int, object]:
    """POST bounded JSON only to fixed device authorization endpoints."""
    if path not in {"/api/accounts/deviceauth/usercode", "/api/accounts/deviceauth/token"}:
        raise OutboundError("destination_blocked")
    result = _fetch_chatgpt_auth(
        path, body, content_type="application/json", timeout_seconds=timeout_seconds,
        accepted_statuses=accepted_statuses, return_status=True,
    )
    if not isinstance(result, tuple) or len(result) != 2 or not isinstance(result[0], int):
        raise OutboundError("invalid_response")
    return result


def fetch_chatgpt_oauth_form(
    path: str,
    fields: dict[str, str],
    *,
    timeout_seconds: int,
    allow_oauth_error: bool = False,
    allow_empty_success: bool = False,
) -> object:
    """POST a bounded form only to fixed token or revocation endpoints."""
    if path not in {"/oauth/token", "/oauth/revoke"} or not isinstance(fields, dict) or len(fields) > 8:
        raise OutboundError("destination_blocked")
    try:
        body = urlencode(fields).encode("ascii")
    except (UnicodeEncodeError, TypeError, ValueError):
        raise OutboundError("destination_blocked") from None
    return _fetch_chatgpt_auth(
        path, body, content_type="application/x-www-form-urlencoded", timeout_seconds=timeout_seconds,
        allow_oauth_error=allow_oauth_error, allow_empty_success=allow_empty_success,
    )


def fetch_chatgpt_oauth_json(
    path: str, fields: dict[str, str], *, timeout_seconds: int, allow_oauth_error: bool = False,
) -> object:
    """POST the bounded JSON refresh protocol to its fixed token endpoint."""
    if path != "/oauth/token" or not isinstance(fields, dict) or len(fields) > 8:
        raise OutboundError("destination_blocked")
    try:
        body = json.dumps(fields, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    except (TypeError, ValueError, UnicodeError):
        raise OutboundError("destination_blocked") from None
    return _fetch_chatgpt_auth(
        path, body, content_type="application/json", timeout_seconds=timeout_seconds,
        allow_oauth_error=allow_oauth_error,
    )


def fetch_chatgpt_jwks() -> object:
    """GET the fixed issuer key set through the pinned HTTPS transport."""
    return fetch_provider_json(
        _CHATGPT_AUTH_HOST, "/.well-known/jwks.json", headers={}, timeout_seconds=10, native=True,
    )


def fetch_provider_json(
    base_url: str,
    path: str,
    *,
    headers: dict[str, str],
    timeout_seconds: int,
    native: bool,
    request_body: bytes | None = None,
    max_request_bytes: int = MAX_PROVIDER_REQUEST_BYTES,
) -> object:
    """Fetch one bounded JSON resource using the provider's default HTTP contract."""
    return _fetch_provider_json(
        base_url, path, headers=headers, timeout_seconds=timeout_seconds, native=native,
        request_body=request_body, max_request_bytes=max_request_bytes,
    )


def fetch_chatgpt_subscription_models(access_token: str, workspace_id: str, *, timeout_seconds: int) -> object:
    """Read metadata from the fixed experimental Codex-compatible model endpoint."""
    headers = {
        "Authorization": f"Bearer {access_token}",
        "ChatGPT-Account-ID": workspace_id,
        "Originator": "CaloGraph",
        "User-Agent": "CaloGraph/0.1 (Nutrition Expert)",
    }
    return _fetch_provider_json(
        "https://chatgpt.com/backend-api/codex", "/models?client_version=0.170.0",
        headers=headers, timeout_seconds=timeout_seconds, native=True, _subscription_models=True,
    )


@contextmanager
def fetch_provider_events(
    base_url: str, path: str, *, headers: dict[str, str], timeout_seconds: int,
    native: bool, request_body: bytes, max_request_bytes: int = MAX_PROVIDER_REQUEST_BYTES,
) -> Iterator[Iterator[bytes]]:
    """Stream one provider request over the same pinned destination controls as JSON."""
    if (
        type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 60
        or type(native) is not bool or not isinstance(request_body, bytes)
        or type(max_request_bytes) is not int
        or not MAX_PROVIDER_REQUEST_BYTES <= max_request_bytes <= MAX_MEDIA_PROVIDER_REQUEST_BYTES
        or not 1 <= len(request_body) <= max_request_bytes
    ):
        raise OutboundError("destination_blocked")
    endpoint = _endpoint(base_url)
    if native:
        if endpoint.scheme != "https" or endpoint.port != 443:
            raise OutboundError("destination_blocked")
        if (
            (endpoint.base_url == "https://api.openai.com/v1" and path == "/chat/completions")
            or (endpoint.base_url == "https://api.anthropic.com/v1" and path == "/messages")
        ):
            relative = path
        elif (
            endpoint.base_url == "https://generativelanguage.googleapis.com/v1beta"
            and isinstance(path, str)
            and re.fullmatch(r"/models/[A-Za-z0-9_.-]{1,200}:streamGenerateContent", path)
        ):
            _validate_path(path.removesuffix(":streamGenerateContent"))
            relative = path + "?alt=sse"
        else:
            raise OutboundError("destination_blocked")
    else:
        if path != "/chat/completions":
            raise OutboundError("destination_blocked")
        try:
            allowed = {_endpoint(item.strip()).base_url for item in settings.ai_allowed_endpoints.split(",") if item.strip()}
        except OutboundError:
            raise OutboundError("destination_blocked") from None
        if endpoint.base_url not in allowed:
            raise OutboundError("destination_blocked")
        relative = path
    _validate_headers(headers)
    target_path = endpoint.path + relative
    if len(target_path) > 2500:
        raise OutboundError("destination_blocked")
    deadline = time.monotonic() + timeout_seconds
    addresses = _resolve(endpoint.host, endpoint.port, deadline, timeout_seconds, native=native)
    if not native and endpoint.scheme == "http" and any(address.ip.is_global for address in addresses):
        raise OutboundError("destination_blocked")
    connection: http.client.HTTPConnection
    if endpoint.scheme == "https":
        connection = _PinnedHTTPSConnection(endpoint, addresses[0], deadline, timeout_seconds)
    else:
        connection = _PinnedHTTPConnection(endpoint, addresses[0], deadline, timeout_seconds)
    response: http.client.HTTPResponse | None = None
    try:
        if time.monotonic() >= deadline:
            raise OutboundError("timeout", fallback_safe=True)
        connection.putrequest("POST", target_path, skip_accept_encoding=True)
        connection.putheader("Accept", "text/event-stream")
        connection.putheader("Accept-Encoding", "identity")
        connection.putheader("Connection", "close")
        connection.putheader("Content-Type", "application/json")
        connection.putheader("Content-Length", str(len(request_body)))
        for name, value in headers.items():
            connection.putheader(name, value)
        connection.endheaders(request_body)
        response = connection.getresponse()
        if time.monotonic() >= deadline:
            raise OutboundError("timeout")
        status = response.status
        if status in (401, 403):
            raise OutboundError("authentication", status=status)
        if status == 429:
            raise OutboundError("rate_limited", status=status)
        if 500 <= status <= 599:
            raise OutboundError("unavailable", status=status)
        if status != 200:
            raise OutboundError("http_error", status=status)
        encoding = response.getheader("Content-Encoding", "identity").strip().lower()
        content_type = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
        if encoding not in {"", "identity"} or content_type != "text/event-stream":
            raise OutboundError("invalid_response", status=status)
        raw_length = response.getheader("Content-Length")
        if raw_length is not None and (
            not raw_length.isascii() or not raw_length.isdecimal() or len(raw_length) > 20
            or int(raw_length) > 4 * 1024 * 1024
        ):
            raise OutboundError("invalid_response", status=status)

        def chunks() -> Iterator[bytes]:
            assert response is not None
            total = 0
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise OutboundError("timeout", status=status)
                if connection.sock is not None:
                    connection.sock.settimeout(min(float(timeout_seconds), remaining))
                chunk = response.read1(min(16 * 1024, 4 * 1024 * 1024 + 1 - total))
                if time.monotonic() >= deadline:
                    raise OutboundError("timeout", status=status)
                if not chunk:
                    break
                total += len(chunk)
                if total > 4 * 1024 * 1024:
                    raise OutboundError("invalid_response", status=status)
                yield chunk
            if raw_length is not None and total != int(raw_length):
                raise OutboundError("invalid_response", status=status)

        yield chunks()
    except OutboundError:
        raise
    except TimeoutError:
        raise OutboundError("timeout") from None
    except (OSError, ssl.SSLError, http.client.HTTPException, UnicodeError):
        raise OutboundError("unavailable") from None
    finally:
        if response is not None:
            response.close()
        connection.close()


@contextmanager
def fetch_chatgpt_subscription_events(
    access_token: str, workspace_id: str, request_body: bytes, *, timeout_seconds: int,
) -> Iterator[Iterator[bytes]]:
    """POST one bounded SSE request to the fixed experimental subscription endpoint.

    This intentionally has no destination, path, header, redirect, retry, or
    proxy parameters. The caller must hold the context for the whole parse so
    early terminal events and all error paths still close the response socket.
    """
    if (
        not isinstance(access_token, str) or not 1 <= len(access_token) <= 16_384
        or any(ord(char) < 33 or ord(char) > 126 for char in access_token)
        or not isinstance(workspace_id, str) or not 1 <= len(workspace_id) <= 512
        or any(ord(char) < 33 or ord(char) > 126 for char in workspace_id)
        or isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int)
        or not 1 <= timeout_seconds <= 60
        or not isinstance(request_body, bytes) or not 1 <= len(request_body) <= MAX_MEDIA_PROVIDER_REQUEST_BYTES
    ):
        raise OutboundError("destination_blocked")
    if len(request_body) > MAX_PROVIDER_REQUEST_BYTES:
        try:
            payload = json.loads(request_body.decode("utf-8"))
            inputs = payload.get("input") if isinstance(payload, dict) else None
            has_inline_media = isinstance(inputs, list) and any(
                isinstance(message, dict)
                and isinstance(message.get("content"), list)
                and any(
                    isinstance(part, dict)
                    and (
                        (part.get("type") == "input_image" and isinstance(part.get("image_url"), str)
                         and part["image_url"].startswith("data:image/"))
                        or (part.get("type") == "input_file" and isinstance(part.get("file_data"), str)
                            and part["file_data"].startswith("data:application/pdf;base64,"))
                    )
                    for part in message["content"]
                )
                for message in inputs
            )
        except (UnicodeDecodeError, json.JSONDecodeError, AttributeError, RecursionError):
            has_inline_media = False
        if not has_inline_media:
            raise OutboundError("destination_blocked")
    endpoint = _endpoint("https://chatgpt.com/backend-api/codex")
    relative_path = "/responses"
    _validate_path(relative_path)
    headers = {
        "Authorization": f"Bearer {access_token}",
        "ChatGPT-Account-ID": workspace_id,
        "Originator": "CaloGraph",
        "User-Agent": "CaloGraph/0.1 (Nutrition Expert)",
    }
    # This exact request is the sole non-JSON exception to the header allowlist.
    if endpoint.base_url != "https://chatgpt.com/backend-api/codex":
        raise OutboundError("destination_blocked")
    deadline = time.monotonic() + timeout_seconds
    addresses = _resolve(endpoint.host, endpoint.port, deadline, timeout_seconds, native=True)
    connection = _PinnedHTTPSConnection(endpoint, addresses[0], deadline, timeout_seconds)
    response: http.client.HTTPResponse | None = None
    request_started = False
    try:
        if time.monotonic() >= deadline:
            raise OutboundError("timeout", fallback_safe=True)
        connection.putrequest("POST", f"{endpoint.path}{relative_path}", skip_accept_encoding=True)
        connection.putheader("Accept", "text/event-stream")
        connection.putheader("Accept-Encoding", "identity")
        connection.putheader("Connection", "close")
        connection.putheader("Content-Type", "application/json")
        connection.putheader("Content-Length", str(len(request_body)))
        for name, value in headers.items():
            connection.putheader(name, value)
        # From this point onward request delivery may be ambiguous on failure.
        request_started = True
        connection.endheaders(request_body)
        if connection.sock is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise OutboundError("timeout")
            connection.sock.settimeout(min(float(timeout_seconds), remaining))
        response = connection.getresponse()
        if time.monotonic() >= deadline:
            raise OutboundError("timeout")
        status = response.status
        if status == 429:
            raise OutboundError("rate_limited", status=status, fallback_safe=True)
        if status == 503:
            raise OutboundError("unavailable", status=status, fallback_safe=True)
        if status in (401, 403):
            raise OutboundError("authentication", status=status)
        if 500 <= status <= 599:
            raise OutboundError("unavailable", status=status)
        if status != 200:
            raise OutboundError("http_error", status=status)
        encoding = response.getheader("Content-Encoding", "identity").strip().lower()
        content_type_header = response.getheader("Content-Type")
        content_type = "" if content_type_header is None else content_type_header.split(";", 1)[0].strip().lower()
        if encoding not in {"", "identity"} or content_type not in {"", "text/event-stream"}:
            raise OutboundError("invalid_response", status=status)
        raw_length = response.getheader("Content-Length")
        if raw_length is not None:
            if not raw_length.isascii() or not raw_length.isdecimal() or len(raw_length) > 20:
                raise OutboundError("invalid_response", status=status)
            try:
                length = int(raw_length)
            except ValueError:
                raise OutboundError("invalid_response", status=status) from None
            if length > 4 * 1024 * 1024:
                raise OutboundError("invalid_response", status=status)

        def chunks() -> Iterator[bytes]:
            total = 0
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise OutboundError("timeout", status=status)
                if connection.sock is not None:
                    connection.sock.settimeout(min(float(timeout_seconds), remaining))
                chunk = response.read1(min(16 * 1024, 4 * 1024 * 1024 + 1 - total))
                if time.monotonic() >= deadline:
                    raise OutboundError("timeout", status=status)
                if not chunk:
                    break
                total += len(chunk)
                if total > 4 * 1024 * 1024:
                    raise OutboundError("invalid_response", status=status)
                yield chunk
            if time.monotonic() >= deadline:
                raise OutboundError("timeout", status=status)

        yield chunks()
    except OutboundError:
        raise
    except TimeoutError:
        raise OutboundError("timeout", fallback_safe=not request_started) from None
    except (OSError, ssl.SSLError, http.client.HTTPException, UnicodeError):
        raise OutboundError("unavailable", fallback_safe=not request_started) from None
    finally:
        if response is not None:
            response.close()
        connection.close()
