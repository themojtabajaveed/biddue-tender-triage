import json
import socket
from pathlib import Path

import pytest

from biddue.http import HttpClient, Response

SAMPLE_DIR = Path(__file__).parent / "fixtures" / "uk_fts" / "sample_run"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)


@pytest.fixture(autouse=True)
def no_ai_key(monkeypatch):
    """A developer's real key must never reach a test: the suite runs without it."""
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)


@pytest.fixture(autouse=True)
def dry_run_only(monkeypatch):
    """Nothing in the suite may switch on a live push or see a real token."""
    monkeypatch.delenv("BIDDUE_ALLOW_LIVE_PUSH", raising=False)
    monkeypatch.delenv("MONDAY_API_TOKEN", raising=False)


def load_page(name: str) -> dict:
    return json.loads((SAMPLE_DIR / name).read_text())


class PagedTransport:
    """Serves page_1 for the first URL and page_2 for the `cursor=SYNTHETIC-2` URL."""

    def __init__(self, pages=None):
        self.pages = pages or {
            None: load_page("page_1.json"),
            "SYNTHETIC-2": load_page("page_2.json"),
        }
        self.urls: list[str] = []

    def __call__(self, url: str, timeout: float) -> Response:
        self.urls.append(url)
        cursor = url.split("cursor=")[1] if "cursor=" in url else None
        return Response(200, {}, json.dumps(self.pages[cursor]).encode())


class ScriptedTransport:
    """Returns the given responses in order."""

    def __init__(self, responses: list[Response]):
        self.responses = list(responses)
        self.calls = 0

    def __call__(self, url: str, timeout: float) -> Response:
        self.calls += 1
        return self.responses.pop(0)


class FakeClock:
    def __init__(self, start: float = 0.0):
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += max(seconds, 0)


def client_for(transport, **kwargs) -> HttpClient:
    clock = FakeClock()
    return HttpClient(transport=transport, sleep=clock.sleep, **kwargs)
