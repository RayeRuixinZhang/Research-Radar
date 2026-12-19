from research_radar.sources import feeds


def test_gdelt_retries_429_and_honors_retry_after(monkeypatch):
    class Response:
        def __init__(self, status_code, payload=None, headers=None):
            self.status_code = status_code
            self.payload = payload or {}
            self.headers = headers or {}

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

        def json(self):
            return self.payload

    responses = [
        Response(429, headers={"Retry-After": "7"}),
        Response(200, {"articles": []}),
    ]

    class HTTP:
        def get(self, *_args, **_kwargs):
            return responses.pop(0)

    sleeps = []
    monkeypatch.setattr(feeds, "_GDELT_HTTP", HTTP())
    monkeypatch.setattr(feeds, "GDELT_MIN_INTERVAL", 0.0)
    monkeypatch.setattr(feeds.time, "sleep", sleeps.append)
    monkeypatch.setattr(feeds, "_gdelt_last_request", 0.0)
    monkeypatch.setattr(feeds, "_gdelt_unavailable_error", "")
    assert feeds._gdelt_json({"query": "test"}) == {"articles": []}
    assert 7.0 in sleeps


def test_gdelt_circuit_breaker_skips_requests_after_persistent_failure(monkeypatch):
    class Response:
        status_code = 429
        headers = {}

        def raise_for_status(self):
            raise RuntimeError("HTTP 429")

    class HTTP:
        calls = 0

        def get(self, *_args, **_kwargs):
            self.calls += 1
            return Response()

    http = HTTP()
    monkeypatch.setattr(feeds, "_GDELT_HTTP", http)
    monkeypatch.setattr(feeds, "GDELT_MIN_INTERVAL", 0.0)
    monkeypatch.setattr(feeds.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(feeds, "_gdelt_last_request", 0.0)
    monkeypatch.setattr(feeds, "_gdelt_unavailable_error", "")
    try:
        feeds._gdelt_json({"query": "first"})
    except RuntimeError:
        pass
    assert http.calls == 3
    try:
        feeds._gdelt_json({"query": "second"})
    except RuntimeError as exc:
        assert "GDELT unavailable for this run" in str(exc)
    assert http.calls == 3
