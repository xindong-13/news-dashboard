"""有禮貌的 HTTP client：自訂 User-Agent、每個網域限速、遵守 robots.txt。"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from pipeline.config import HttpSettings

log = logging.getLogger(__name__)

RETRY_STATUS = frozenset({429, 502, 503, 504})
GIVE_UP_AFTER = 2  # 同一個網站重試完仍失敗幾次之後，就不再重試
MAX_SLOWDOWN_SECONDS = 10.0


def retry_after_seconds(value: str | None) -> float | None:
    """Retry-After 可能是秒數或 HTTP 日期。"""
    if not value:
        return None
    try:
        return max(float(value), 0.0)
    except ValueError:
        pass
    try:
        return max(parsedate_to_datetime(value).timestamp() - time.time(), 0.0)
    except (TypeError, ValueError):
        return None


class RobotsDisallowed(Exception):
    pass


class PoliteClient:
    def __init__(
        self,
        settings: HttpSettings,
        *,
        sleep: Callable[[float], None] = time.sleep,
        transport: httpx.BaseTransport | None = None,
    ):
        self.settings = settings
        self._sleep = sleep
        self._client = httpx.Client(
            transport=transport,
            headers={
                "User-Agent": settings.user_agent,
                "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
            },
            timeout=settings.timeout_seconds,
            follow_redirects=True,
        )
        self._last_hit: dict[str, float] = {}
        self._robots: dict[str, RobotFileParser | None] = {}
        self._slowdown: dict[str, float] = {}  # 被 429 過的網站，之後每次多等幾秒
        self._gave_up: dict[str, int] = {}  # 各網站「重試完仍失敗」的次數

    # -- context manager ---------------------------------------------------
    def __enter__(self) -> PoliteClient:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    # -- 內部 --------------------------------------------------------------
    def _delay_for(self, host: str) -> float:
        for domain, delay in self.settings.domain_delays.items():
            if host == domain or host.endswith("." + domain):
                return delay + self._slowdown.get(host, 0)
        return self.settings.per_domain_delay_seconds + self._slowdown.get(host, 0)

    def _throttle(self, host: str) -> None:
        wait = self._last_hit.get(host, 0) + self._delay_for(host) - time.monotonic()
        if wait > 0:
            self._sleep(wait)
        self._last_hit[host] = time.monotonic()

    def _robots_for(self, scheme: str, host: str) -> RobotFileParser | None:
        key = f"{scheme}://{host}"
        if key not in self._robots:
            parser: RobotFileParser | None = None
            try:
                self._throttle(host)
                r = self._client.get(f"{key}/robots.txt")
                if r.status_code == 200:
                    parser = RobotFileParser()
                    parser.parse(r.text.splitlines())
                # 4xx：視為沒有限制；5xx／網路錯誤：也放行，交給實際請求決定
            except httpx.HTTPError:
                parser = None
            self._robots[key] = parser
        return self._robots[key]

    def robots_allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        parser = self._robots_for(parts.scheme, parts.netloc)
        if parser is None:
            return True
        return parser.can_fetch(self.settings.user_agent, url)

    # -- 公開 --------------------------------------------------------------
    def get(self, url: str, *, ignore_robots: bool = False, **kwargs) -> httpx.Response:
        check = self.settings.respect_robots_txt and not ignore_robots
        if check and not self.robots_allowed(url):
            raise RobotsDisallowed(f"robots.txt 不允許抓取：{url}")
        host = urlsplit(url).netloc
        backoff = self.settings.retry_backoff_seconds
        if self._gave_up.get(host, 0) >= GIVE_UP_AFTER:
            backoff = []  # 這個網站今天一直擋，不再浪費時間等
        for attempt in range(len(backoff) + 1):
            self._throttle(host)
            r = self._client.get(url, **kwargs)
            if r.status_code not in RETRY_STATUS:
                break
            if attempt == len(backoff):
                self._gave_up[host] = self._gave_up.get(host, 0) + 1
                break
            # 放慢這個網站剩下的請求，再等一下重試
            self._slowdown[host] = min(
                max(self._slowdown.get(host, 0) * 2, self._delay_for(host)), MAX_SLOWDOWN_SECONDS
            )
            wait = retry_after_seconds(r.headers.get("retry-after")) or backoff[attempt]
            wait = min(wait, self.settings.retry_max_wait_seconds)
            log.info("%s 回 %d，%.0f 秒後重試：%s", host, r.status_code, wait, url[:100])
            self._sleep(wait)
        r.raise_for_status()
        return r
