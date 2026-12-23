import requests

from research_radar.sources import base


class Response:
    def __init__(self, status_code, payload=None, headers=None):
        self.status_code = status_code
        self.payload = payload or {}
        self.headers = headers or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def json(self):
        return self.payload


class HTTP:
    def __init__(self, responses):
        self.responses = list(responses)

    def get(self, *_args, **_kwargs):
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def test_get_json_retries_429_and_honors_retry_after(monkeypatch):
    http = HTTP([Response(429, headers={"Retry-After": "2"}), Response(200, {"ok": True})])
    sleeps = []
    monkeypatch.setattr(base, "session", lambda: http)
    monkeypatch.setattr(base.time, "sleep", sleeps.append)

    assert base.get_json("https://example.test") == {"ok": True}
    assert sleeps == [2.0]


def test_get_json_retries_transient_server_error(monkeypatch):
    http = HTTP([Response(503), Response(200, {"ok": True})])
    sleeps = []
    monkeypatch.setattr(base, "session", lambda: http)
    monkeypatch.setattr(base.time, "sleep", sleeps.append)

    assert base.get_json("https://example.test") == {"ok": True}
    assert sleeps == [1.0]


def test_get_json_retries_timeout(monkeypatch):
    http = HTTP([requests.Timeout("slow"), Response(200, {"ok": True})])
    sleeps = []
    monkeypatch.setattr(base, "session", lambda: http)
    monkeypatch.setattr(base.time, "sleep", sleeps.append)

    assert base.get_json("https://example.test") == {"ok": True}
    assert sleeps == [1.0]


def test_get_json_does_not_retry_non_transient_error(monkeypatch):
    http = HTTP([Response(404)])
    sleeps = []
    monkeypatch.setattr(base, "session", lambda: http)
    monkeypatch.setattr(base.time, "sleep", sleeps.append)

    try:
        base.get_json("https://example.test")
    except requests.HTTPError:
        pass
    else:
        raise AssertionError("expected HTTPError")
    assert sleeps == []
