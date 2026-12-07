"""PoliteClient 遇到 429／503 的重試與放慢（用 httpx.MockTransport，不連網路）。"""

import httpx
import pytest

from pipeline.config import HttpSettings
from pipeline.http import PoliteClient, retry_after_seconds


def _client(responses, delay=0.0):
    """responses：依序回傳的狀態碼（或 (狀態碼, headers)）；用完後一直回最後一個。"""
    hits: list[str] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hits.append(str(request.url))
        r = responses[min(len(hits) - 1, len(responses) - 1)]
        status, headers = r if isinstance(r, tuple) else (r, {})
        return httpx.Response(status, text="ok", headers=headers)

    settings = HttpSettings(
        user_agent="test",
        per_domain_delay_seconds=delay,
        respect_robots_txt=False,
        retry_backoff_seconds=[15, 45],
        retry_max_wait_seconds=60,
    )
    c = PoliteClient(settings, sleep=sleeps.append, transport=httpx.MockTransport(handler))
    return c, hits, sleeps


def test_429_waits_then_retries():
    c, hits, sleeps = _client([429, 200])
    assert c.get("https://news.example/rss").text == "ok"
    assert len(hits) == 2 and sleeps == [15]


def test_retry_after_header_is_used_but_capped():
    c, _, sleeps = _client([(503, {"retry-after": "5"}), (429, {"retry-after": "600"}), 200])
    c.get("https://news.example/rss")
    assert sleeps == [5, 60]


def test_gives_up_and_stops_retrying_a_host_that_keeps_blocking():
    c, hits, sleeps = _client([429])
    for _ in range(2):
        with pytest.raises(httpx.HTTPStatusError):
            c.get("https://news.example/rss")
    assert len(hits) == 6 and sleeps == [15, 45, 15, 45]
    # 同一個網站已經兩次重試完仍失敗：之後直接失敗，不再等
    with pytest.raises(httpx.HTTPStatusError):
        c.get("https://news.example/other")
    assert len(hits) == 7 and len(sleeps) == 4


def test_404_is_not_retried():
    c, hits, sleeps = _client([404])
    with pytest.raises(httpx.HTTPStatusError):
        c.get("https://news.example/rss")
    assert len(hits) == 1 and sleeps == []


def test_429_slows_down_later_requests_to_that_host():
    c, _, _ = _client([429, 200], delay=1.0)
    c.get("https://news.example/rss")
    assert c._delay_for("news.example") == 2.0  # 原本 1 秒，之後每次多等 1 秒
    assert c._delay_for("other.example") == 1.0


def test_retry_after_formats():
    assert retry_after_seconds("12") == 12
    assert retry_after_seconds(None) is None
    assert retry_after_seconds("garbage") is None
    assert retry_after_seconds("Wed, 21 Oct 2015 07:28:00 GMT") == 0  # 過去的時間 → 不用等
