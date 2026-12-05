"""Polite HTTP: a sliding-window rate limiter and retries that honour Retry-After.

Clock, sleep and transport are injectable so tests never touch the network or wait."""

from __future__ import annotations

import email.utils
import http.client
import json
import math
import socket
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC
from typing import Any, Protocol

USER_AGENT = "BidDue/0.1"


@dataclass
class Response:
    status: int
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""


class Transport(Protocol):
    """GET when called with (url, timeout); POST when `data` is given."""

    def __call__(self, url: str, timeout: float, **request: Any) -> Response: ...


class FetchError(RuntimeError):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status  # the HTTP status when the server answered, else None


def urllib_transport(
    url: str, timeout: float, data: bytes | None = None, headers: dict[str, str] | None = None
) -> Response:
    """`timeout` is a total deadline for the whole request: connect, headers and body."""
    request = urllib.request.Request(
        url, data=data, headers={"User-Agent": USER_AGENT, **(headers or {})}
    )
    with _Deadline(timeout) as deadline:
        try:
            resp = _fetch(deadline.opener(), request, timeout)
        # HTTPException covers a body cut off mid-read (IncompleteRead) and a garbled status
        # line; neither is an OSError, so without it a dropped connection would escape as a crash.
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as err:
            if deadline.expired:
                raise FetchError(f"network error for {url}: no answer within {timeout:g}s") from err
            raise FetchError(f"network error for {url}: {err!r}") from err
    if deadline.expired:  # a body cut short at the deadline can still look complete
        raise FetchError(f"network error for {url}: no answer within {timeout:g}s")
    return resp


def _fetch(opener: urllib.request.OpenerDirector, request: urllib.request.Request, timeout: float):
    try:
        with opener.open(request, timeout=timeout) as resp:
            return Response(resp.status, dict(resp.headers.items()), resp.read())
    except urllib.error.HTTPError as err:
        try:
            body = err.read()
        except (http.client.HTTPException, OSError):
            body = b""  # the status is what matters; a cut-off error body must not hide it
        return Response(err.code, dict(err.headers.items()), body)


class _Deadline:
    """One time limit for a whole request. A socket timeout bounds each read on its own, so a
    server that sends a byte every few seconds could hold a request open without end; when the
    time is up, every connection the request opened is shut down, which ends a blocked read."""

    def __init__(self, seconds: float) -> None:
        self.expired = False
        self._conns: list[http.client.HTTPConnection] = []
        self._socks: list[socket.socket] = []
        self._lock = threading.Lock()
        self._timer = threading.Timer(seconds, self._expire)
        self._timer.daemon = True

    def __enter__(self) -> _Deadline:
        self._timer.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._timer.cancel()

    def opener(self) -> urllib.request.OpenerDirector:
        # Subclasses of the default handlers replace them; proxies from the environment still apply.
        return urllib.request.build_opener(_HTTPHandler(self), _HTTPSHandler(self))

    def connection(self, base: type[http.client.HTTPConnection]) -> Callable[..., Any]:
        def make(host: str, **kwargs: Any) -> http.client.HTTPConnection:
            conn = base(host, **kwargs)
            connect = conn.connect

            def connect_and_keep() -> None:
                connect()
                # urllib lets go of conn.sock once the headers are in, but the body is still
                # read through it, so it is kept here as well.
                with self._lock:
                    self._socks.append(conn.sock)
                    expired = self.expired
                if expired:
                    _shut(conn.sock)

            conn.connect = connect_and_keep
            with self._lock:
                if self.expired:  # e.g. a redirect followed after the time ran out
                    raise TimeoutError("deadline passed")
                self._conns.append(conn)
            return conn

        return make

    def _expire(self) -> None:
        with self._lock:
            self.expired = True
            socks = [c.sock for c in self._conns] + self._socks  # c.sock: while connecting
        for sock in socks:
            _shut(sock)


def _shut(sock: socket.socket | None) -> None:
    """Ends any read blocked on `sock`. The plain socket call, so a TLS socket is cut without
    a TLS goodbye. A socket already closed has no file descriptor left, so nothing else is hit."""
    if sock is not None:
        try:
            socket.socket.shutdown(sock, socket.SHUT_RDWR)
        except OSError:
            pass


class _HTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, deadline: _Deadline) -> None:
        super().__init__()
        self.deadline = deadline

    def http_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(self.deadline.connection(http.client.HTTPConnection), req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, deadline: _Deadline) -> None:
        super().__init__()
        self.deadline = deadline

    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        conn = self.deadline.connection(http.client.HTTPSConnection)
        return self.do_open(conn, req, context=self._context)


class RateLimiter:
    """At most `max_calls` in any `period` seconds."""

    def __init__(
        self,
        max_calls: int,
        period: float,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.max_calls = max_calls
        self.period = period
        self.clock = clock
        self.sleep = sleep
        self._calls: deque[float] = deque()

    def acquire(self) -> None:
        now = self.clock()
        while self._calls and now - self._calls[0] >= self.period:
            self._calls.popleft()
        if len(self._calls) >= self.max_calls:
            self.sleep(self._calls[0] + self.period - now)
            now = self.clock()
            self._calls.popleft()
        self._calls.append(now)


class HttpClient:
    RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
    # For requests that must not run twice (e.g. creating an item): only a 429, which the server
    # refused before doing anything, is retried. A 5xx or a dropped connection may have landed.
    REFUSED_ONLY = frozenset({429})

    def __init__(
        self,
        transport: Transport = urllib_transport,
        limiter: RateLimiter | None = None,
        sleep: Callable[[float], None] = time.sleep,
        max_retries: int = 3,
        backoff_base: float = 5.0,
        backoff_cap: float = 120.0,
        timeout: float = 30.0,
        retry_statuses: frozenset[int] = RETRY_STATUSES,
        retry_network_errors: bool = True,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.wall_clock = wall_clock  # for a Retry-After given as a date
        self.retry_statuses = retry_statuses
        self.retry_network_errors = retry_network_errors
        self.transport = transport
        self.limiter = limiter
        self.sleep = sleep
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self.backoff_cap = backoff_cap
        self.timeout = timeout
        self.requests_made = 0

    def get_json(self, url: str) -> dict[str, Any]:
        return self._json(url, {})

    def post_json(
        self, url: str, body: dict[str, Any], headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        """Headers may carry credentials; they never appear in errors (only the URL does)."""
        data = json.dumps(body).encode("utf-8")
        hdrs = {"Content-Type": "application/json", **(headers or {})}
        return self._json(url, {"data": data, "headers": hdrs})

    def _json(self, url: str, request: dict[str, Any]) -> dict[str, Any]:
        last_problem = ""
        for attempt in range(self.max_retries + 1):
            if self.limiter:
                self.limiter.acquire()
            self.requests_made += 1
            try:
                resp = self.transport(url, self.timeout, **request)
            except FetchError as err:
                if not self.retry_network_errors:
                    raise
                last_problem = str(err)
                if attempt < self.max_retries:
                    self.sleep(self._backoff(attempt, None))
                continue
            if resp.status == 200:
                try:
                    data = json.loads(resp.body)
                except (json.JSONDecodeError, UnicodeDecodeError) as err:
                    raise FetchError(f"invalid JSON from {url}: {err}") from err
                if not isinstance(data, dict):
                    kind = type(data).__name__
                    raise FetchError(f"unexpected JSON from {url}: a {kind}, not an object")
                return data
            if resp.status not in self.retry_statuses:
                raise FetchError(f"HTTP {resp.status} from {url}", status=resp.status)
            last_problem = f"HTTP {resp.status}"
            if attempt < self.max_retries:
                self.sleep(self._backoff(attempt, _header(resp.headers, "Retry-After")))
        raise FetchError(f"gave up on {url} after {self.max_retries + 1} attempts: {last_problem}")

    def _backoff(self, attempt: int, retry_after: str | None) -> float:
        wait = self._retry_after(retry_after) if retry_after else None
        if wait is not None:
            return min(wait, self.backoff_cap)
        return min(self.backoff_base * 2**attempt, self.backoff_cap)

    def _retry_after(self, value: str) -> float | None:
        """Seconds to wait, or None to use the backoff. Retry-After is either seconds or an
        HTTP date (`Wed, 21 Oct 2026 07:28:00 GMT`)."""
        try:
            wait = float(value)
        except ValueError:
            try:
                when = email.utils.parsedate_to_datetime(value.strip())
            except (TypeError, ValueError, IndexError):
                return None  # neither form: fall back to the backoff
            if when.tzinfo is None:
                when = when.replace(tzinfo=UTC)  # HTTP dates are always GMT
            wait = when.timestamp() - self.wall_clock()
            # A date already passed usually means the two clocks disagree: keep the polite
            # backoff rather than retrying at once.
            return wait if wait > 0 else None
        # A negative or non-number wait would make sleep() raise; read it as "not given".
        return wait if not math.isnan(wait) and wait >= 0 else None


def _header(headers: dict[str, str], name: str) -> str | None:
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return None
