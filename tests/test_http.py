import re
import socket
import threading
import time
from datetime import UTC, datetime

import pytest
from conftest import FakeClock, ScriptedTransport, client_for

from biddue.http import FetchError, RateLimiter, Response


def test_rate_limiter_never_exceeds_window():
    clock = FakeClock()
    limiter = RateLimiter(10, 120.0, clock=clock, sleep=clock.sleep)
    stamps = []
    for _ in range(30):
        limiter.acquire()
        stamps.append(clock.now)
    for start in stamps:
        assert sum(1 for t in stamps if start <= t < start + 120.0) <= 10
    assert stamps[-1] >= 240.0  # 30 calls need at least three windows


def test_429_honours_retry_after_then_succeeds():
    transport = ScriptedTransport(
        [Response(429, {"Retry-After": "7"}), Response(200, {}, b'{"ok": 1}')]
    )
    clock = FakeClock()
    from biddue.http import HttpClient

    client = HttpClient(transport=transport, sleep=clock.sleep)
    assert client.get_json("https://example.invalid") == {"ok": 1}
    assert clock.sleeps == [7.0]
    assert client.requests_made == 2


def test_retries_exhausted_raises():
    transport = ScriptedTransport([Response(503)] * 4)
    client = client_for(transport, max_retries=3)
    with pytest.raises(FetchError, match="gave up"):
        client.get_json("https://example.invalid")
    assert transport.calls == 4


def test_client_error_is_not_retried():
    transport = ScriptedTransport([Response(404)])
    with pytest.raises(FetchError, match="HTTP 404"):
        client_for(transport).get_json("https://example.invalid")
    assert transport.calls == 1


def test_invalid_json_raises():
    with pytest.raises(FetchError, match="invalid JSON"):
        client_for(ScriptedTransport([Response(200, {}, b"<html>")])).get_json("https://x.invalid")


# --- hardening: odd Retry-After values, cut-off bodies, non-object JSON, unsafe retries ------


@pytest.mark.parametrize("value", ["-5", "nan", "NaN", "soon"])
def test_unusable_retry_after_falls_back_to_backoff(value):
    """A negative or non-number Retry-After used to reach sleep() and crash the run."""
    transport = ScriptedTransport([Response(429, {"Retry-After": value}), Response(200, {}, b"{}")])
    clock = FakeClock()
    from biddue.http import HttpClient

    client = HttpClient(transport=transport, sleep=clock.sleep)
    assert client.get_json("https://example.invalid") == {}
    assert clock.sleeps == [5.0]  # backoff_base for the first retry


def test_huge_retry_after_is_capped():
    transport = ScriptedTransport([Response(503, {"retry-after": "inf"}), Response(200, {}, b"{}")])
    clock = FakeClock()
    from biddue.http import HttpClient

    HttpClient(transport=transport, sleep=clock.sleep).get_json("https://example.invalid")
    assert clock.sleeps == [120.0]


# --- Retry-After as an HTTP date (RFC 9110 allows seconds or a date) ------------------------

NOW_TS = datetime(2026, 10, 22, 10, 0, tzinfo=UTC).timestamp()  # 22 Oct 2026, 10:00:00 GMT


def waits_for(retry_after: str) -> list[float]:
    """The sleeps before the one retry, with the wall clock fixed at NOW_TS."""
    from biddue.http import HttpClient

    transport = ScriptedTransport(
        [Response(429, {"Retry-After": retry_after}), Response(200, {}, b"{}")]
    )
    clock = FakeClock()
    client = HttpClient(transport=transport, sleep=clock.sleep, wall_clock=lambda: NOW_TS)
    assert client.get_json("https://example.invalid") == {}
    return clock.sleeps


@pytest.mark.parametrize(
    "value",
    [
        "Thu, 22 Oct 2026 10:00:30 GMT",  # the usual form
        "Thursday, 22-Oct-26 10:00:30 GMT",  # the obsolete RFC 850 form
        "Thu Oct 22 10:00:30 2026",  # the obsolete asctime form, which carries no zone
    ],
)
def test_a_future_date_waits_until_then(value):
    assert waits_for(value) == [30.0]


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs time.tzset to change zone")
def test_a_date_with_no_zone_is_read_as_gmt_on_any_machine(monkeypatch):
    """CI runs in UTC, where reading a zoneless date as local time looks right by luck."""
    monkeypatch.setenv("TZ", "Asia/Kolkata")  # UTC+05:30 all year, no clocks change
    time.tzset()
    try:
        assert waits_for("Thu Oct 22 10:00:30 2026") == [30.0]
    finally:
        monkeypatch.undo()
        time.tzset()


def test_a_far_future_date_is_capped():
    assert waits_for("Fri, 23 Oct 2026 10:00:00 GMT") == [120.0]  # a day away: backoff_cap


@pytest.mark.parametrize(
    "value",
    [
        "Thu, 22 Oct 2026 09:59:00 GMT",
        "Thu, 22 Oct 2026 10:00:00 GMT",
        "Mon, 01 Jan 1990 00:00:00 GMT",
    ],
)
def test_a_date_now_or_past_keeps_the_backoff(value):
    """Usually a sign the clocks disagree: retrying at once would not be polite."""
    assert waits_for(value) == [5.0]


@pytest.mark.parametrize(
    "value",
    [
        "Thu, 32 Oct 2026 10:00:00 GMT",  # no such day
        "Thu, 22 Oct 2026 25:00:00 GMT",  # no such hour
        "Thu, 22 Oct 2026",  # no time
        "Thu, 22 Oct 99999 10:00:00 GMT",  # year out of range
        "22/10/2026 10:00",
        "in ten minutes",
        "   ",
    ],
)
def test_a_malformed_date_falls_back_to_backoff(value):
    assert waits_for(value) == [5.0]


@pytest.mark.parametrize("body", [b"[]", b"null", b'"text"', b"42"])
def test_json_that_is_not_an_object_is_a_fetch_error(body):
    transport = ScriptedTransport([Response(200, {}, body)])
    with pytest.raises(FetchError, match="not an object"):
        client_for(transport).get_json("https://example.invalid")
    assert transport.calls == 1  # not retried: the server answered


def test_body_that_is_not_utf8_is_a_fetch_error():
    transport = ScriptedTransport([Response(200, {}, b'{"a": "\xff\xfe"}')])
    with pytest.raises(FetchError, match="invalid JSON"):
        client_for(transport).get_json("https://example.invalid")


def test_cut_off_body_becomes_a_network_error(monkeypatch):
    """IncompleteRead is not an OSError; it used to escape as a crash, not a FetchError."""
    import http.client
    import urllib.request

    from biddue.http import urllib_transport

    def cut_off(opener, request, *args, **kwargs):
        raise http.client.IncompleteRead(b'{"rel')

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", cut_off)
    with pytest.raises(FetchError, match="network error"):
        urllib_transport("https://example.invalid", 1.0)


def test_error_status_survives_an_unreadable_error_body(monkeypatch):
    import http.client
    import urllib.error
    import urllib.request
    from email.message import Message

    from biddue.http import urllib_transport

    class BrokenBody(urllib.error.HTTPError):
        def read(self, *args):
            raise http.client.IncompleteRead(b"")

    def refuse(opener, request, *args, **kwargs):
        headers = Message()
        headers["Retry-After"] = "9"
        raise BrokenBody("https://example.invalid", 503, "busy", headers, None)

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", refuse)
    resp = urllib_transport("https://example.invalid", 1.0)
    assert (resp.status, resp.body, resp.headers.get("Retry-After")) == (503, b"", "9")


def test_refused_only_client_does_not_repeat_a_request_that_may_have_landed():
    from biddue.http import HttpClient

    transport = ScriptedTransport([Response(502)])
    client = client_for(transport, retry_statuses=HttpClient.REFUSED_ONLY)
    with pytest.raises(FetchError, match="HTTP 502"):
        client.get_json("https://example.invalid")
    assert transport.calls == 1


def test_refused_only_client_still_retries_a_429():
    from biddue.http import HttpClient

    transport = ScriptedTransport([Response(429, {"Retry-After": "1"}), Response(200, {}, b"{}")])
    client = client_for(transport, retry_statuses=HttpClient.REFUSED_ONLY)
    assert client.get_json("https://example.invalid") == {}
    assert transport.calls == 2


def test_network_errors_can_be_left_unretried():
    calls = []

    def down(url, timeout, **request):
        calls.append(url)
        raise FetchError("network error for https://example.invalid: reset")

    with pytest.raises(FetchError, match="reset"):
        client_for(down, retry_network_errors=False).get_json("https://example.invalid")
    assert len(calls) == 1


# --- the timeout is one deadline for the whole request, tested on a local trickling server --

REAL_CONNECT = socket.socket.connect  # taken before the no_network fixture swaps it out
PROXY_VARS = ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")


@pytest.fixture
def loopback(monkeypatch):
    """Lets a test reach 127.0.0.1 only, straight rather than through any proxy."""

    def connect(sock, address):
        if address[0] != "127.0.0.1":
            raise RuntimeError("tests must not touch the network")
        return REAL_CONNECT(sock, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    for name in PROXY_VARS:
        monkeypatch.delenv(name, raising=False)


class TrickleServer:
    """A one-request HTTP server on 127.0.0.1 that sends its answer a byte at a time, each
    byte well inside the per-read timeout, so only a total deadline can stop it."""

    def __init__(self, head: bytes, body: bytes = b"", trickle_head=False, gap=0.02):
        self.head, self.body, self.trickle_head, self.gap = head, body, trickle_head, gap
        self.stop = threading.Event()
        self.request = b""
        self.connected = False
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.sock.settimeout(0.05)  # short, so a server nobody calls stops at once
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}/page"
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        deadline = time.monotonic() + 5
        while True:
            try:
                conn, _ = self.sock.accept()
                self.connected = True
                break
            except TimeoutError:
                if self.stop.is_set() or time.monotonic() > deadline:
                    return
            except OSError:
                return
        conn.settimeout(5)
        with conn:
            try:
                self.request = read_request(conn)
                self._send(conn, self.head, slowly=self.trickle_head)
                self._send(conn, self.body, slowly=True)
            except OSError:
                pass  # the client hung up, which is what a deadline should do

    def _send(self, conn, data, slowly):
        if not slowly:
            conn.sendall(data)
            return
        for byte in data:
            if self.stop.is_set():
                return
            conn.sendall(bytes([byte]))
            time.sleep(self.gap)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.thread.join(5)
        self.sock.close()


def read_request(conn) -> bytes:
    """The request line, headers and a body of the stated Content-Length."""
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(65536)
        if not chunk:
            return data
        data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    length = re.search(rb"(?im)^content-length: *(\d+)", head)
    while length and len(body) < int(length.group(1)):
        chunk = conn.recv(65536)
        if not chunk:
            break
        body += chunk
    return head + b"\r\n\r\n" + body


def ok_head(length: int) -> bytes:
    return f"HTTP/1.1 200 OK\r\nContent-Length: {length}\r\n\r\n".encode()


def test_a_trickled_body_is_cut_off_at_the_deadline(loopback):
    """400 bytes at 0.02s each would take 8s; each read is quick, so a per-read timeout never
    fires. The total deadline of 0.3s does."""
    from biddue.http import urllib_transport

    with TrickleServer(ok_head(400), b"x" * 400) as server:
        start = time.monotonic()
        with pytest.raises(FetchError, match=r"no answer within 0\.3s"):
            urllib_transport(server.url, 0.3)
        assert time.monotonic() - start < 2.0


def test_trickled_headers_are_cut_off_at_the_deadline(loopback):
    from biddue.http import urllib_transport

    head = b"HTTP/1.1 200 OK\r\nX-Padding: " + b"p" * 400 + b"\r\nContent-Length: 2\r\n\r\n"
    with TrickleServer(head, b"{}", trickle_head=True) as server:
        start = time.monotonic()
        with pytest.raises(FetchError, match=r"no answer within 0\.3s"):
            urllib_transport(server.url, 0.3)
        assert time.monotonic() - start < 2.0


def test_a_body_with_no_length_cut_at_the_deadline_is_not_taken_as_whole(loopback):
    """With no Content-Length the body ends when the connection does, so a body cut off at
    the deadline reads as complete. It must still be an error, not a short page."""
    from biddue.http import urllib_transport

    head = b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n"
    with TrickleServer(head, b"x" * 400) as server:
        with pytest.raises(FetchError, match=r"no answer within 0\.3s"):
            urllib_transport(server.url, 0.3)


def test_a_redirect_after_the_deadline_is_not_followed(loopback):
    """The first answer is a redirect whose body runs past the deadline; urllib reads that
    body before it follows the redirect. The second connection must not even be opened: its
    connect is not covered by the deadline, so a slow host could add a full timeout."""
    from biddue.http import urllib_transport

    with TrickleServer(ok_head(400), b"x" * 400) as second:
        head = f"HTTP/1.1 302 Found\r\nLocation: {second.url}\r\nConnection: close\r\n\r\n"
        with TrickleServer(head.encode(), b"r" * 400) as first:
            start = time.monotonic()
            with pytest.raises(FetchError, match=r"no answer within 0\.3s"):
                urllib_transport(first.url, 0.3)
            assert time.monotonic() - start < 2.0
        assert not second.connected


def test_a_post_goes_through_with_its_body_and_headers(loopback):
    """The AI judge and the Monday client POST; the new opener must still send both."""
    from biddue.http import urllib_transport

    with TrickleServer(ok_head(2), b"{}", gap=0) as server:
        resp = urllib_transport(
            server.url, 2.0, data=b'{"q": 1}',
            headers={"Content-Type": "application/json", "X-Synthetic": "yes"},
        )  # fmt: skip
    assert (resp.status, resp.body) == (200, b"{}")
    assert server.request.startswith(b"POST /page HTTP/1.1\r\n")
    assert b"X-Synthetic: yes" in server.request and server.request.endswith(b'{"q": 1}')


def test_a_quick_answer_inside_the_deadline_is_read_whole(loopback):
    from biddue.http import urllib_transport

    with TrickleServer(ok_head(8), b'{"ok":1}', gap=0.01) as server:  # about 0.08s in all
        resp = urllib_transport(server.url, 2.0)
    assert (resp.status, resp.body) == (200, b'{"ok":1}')


def test_an_error_status_still_comes_back_through_the_deadline(loopback):
    from biddue.http import urllib_transport

    head = b"HTTP/1.1 503 Busy\r\nRetry-After: 9\r\nContent-Length: 0\r\n\r\n"
    with TrickleServer(head) as server:
        resp = urllib_transport(server.url, 2.0)
    assert (resp.status, resp.headers.get("Retry-After")) == (503, "9")


def test_the_client_counts_a_deadline_as_a_network_error(loopback):
    from biddue.http import HttpClient

    with TrickleServer(ok_head(400), b"x" * 400) as server:
        client = HttpClient(max_retries=0, timeout=0.3)
        with pytest.raises(FetchError, match=r"gave up .* no answer within 0\.3s"):
            client.get_json(server.url)
