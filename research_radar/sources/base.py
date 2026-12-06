from __future__ import annotations

from email.utils import parsedate_to_datetime
import time

import requests


RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
MAX_ATTEMPTS = 6
MAX_RETRY_DELAY = 60.0


def session() -> requests.Session:
    value = requests.Session()
    value.headers.update(
        {
            "User-Agent": "ResearchRadar/0.1 (+https://github.com/RayeRuixinZhang/Research-Radar; mailto:zrxzrx1227@163.com)",
            "Accept": "application/json, application/xml, text/xml, application/rss+xml, */*",
        }
    )
    return value


def _retry_delay(response: requests.Response | None, attempt: int) -> float:
    retry_after = response.headers.get("Retry-After", "").strip() if response is not None else ""
    if retry_after:
        try:
            return min(max(float(retry_after), 0.0), MAX_RETRY_DELAY)
        except ValueError:
            try:
                delay = parsedate_to_datetime(retry_after).timestamp() - time.time()
                return min(max(delay, 0.0), MAX_RETRY_DELAY)
            except (TypeError, ValueError, OverflowError):
                pass
    return min(float(2 ** (attempt - 1)), MAX_RETRY_DELAY)


def get_json(url: str, params: dict | None = None, timeout: int = 45) -> dict:
    http = session()
    response: requests.Response | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = http.get(url, params=params, timeout=timeout)
        except (requests.ConnectionError, requests.Timeout):
            if attempt == MAX_ATTEMPTS:
                raise
            time.sleep(_retry_delay(None, attempt))
            continue

        if response.status_code not in RETRYABLE_STATUS_CODES or attempt == MAX_ATTEMPTS:
            response.raise_for_status()
            return response.json()
        time.sleep(_retry_delay(response, attempt))

    raise RuntimeError("HTTP retry loop exited unexpectedly")

