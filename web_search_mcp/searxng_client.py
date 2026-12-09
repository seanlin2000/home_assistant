import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

import httpx
from pydantic import BaseModel

from web_search_mcp.query_cache import QueryCache
from web_search_mcp.settings import SearchSettings

_LOGGER = logging.getLogger(__name__)
# A locale with a region. SearXNG writes a bare "en" into the Accept-Language header as "en,en-en", which no browser sends, and DuckDuckGo answers every
# such request with its CAPTCHA page; "en-US" reads as a browser and is answered (measured 2026-12-03, on the 2026.10 and 2026.12 images alike).
SEARCH_LOCALE = "en-US"
TIME_RANGES = frozenset({"day", "week", "month", "year"})  # SearXNG's time_range values: only results published within that span


def time_range_filter(time_range: str | None) -> str | None:
    """A time range SearXNG knows, in any case; anything else, "" included, searches without a filter rather than failing, since the model fills it in."""
    normalized = (time_range or "").strip().lower()
    return normalized if normalized in TIME_RANGES else None


class SearchResult(BaseModel):
    title: str
    url: str
    snippet: str
    engines: list[str]
    score: float


class SearxngReply(BaseModel):
    """One SearXNG answer. No results while an engine refused is a CAPTCHA or a rate limit, not an empty index: DuckDuckGo hands one in every few
    searches a CAPTCHA and answers the next, so the client asks once more, and never caches the empty answer, which would replay it."""

    results: list[SearchResult]
    unresponsive_engines: list[list[str]]

    def was_blocked(self) -> bool:
        return not self.results and bool(self.unresponsive_engines)


class SearxngClient:
    """Searches through the local SearXNG instance, with a cache in front and a minimum gap between live requests behind.

    The gap exists because the upstream engines (Google, Bing, Brave, DuckDuckGo) rate-limit or CAPTCHA an address that queries them in bursts;
    a benchmark pass tripped all four at once. Cached queries never wait. A single spoken question rarely makes two live searches, so the
    assistant does not feel the gap; back-to-back callers such as the benchmark do."""

    def __init__(self, settings: SearchSettings, cache: QueryCache, clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self._settings = settings
        self._cache = cache
        self._clock = clock
        self._sleep = sleep
        self._last_live_search: float | None = None
        self._gap_lock = asyncio.Lock()

    async def search(self, query: str, time_range: str | None = None) -> list[SearchResult]:
        time_filter = time_range_filter(time_range)
        cached = self._cache.get_search(query, time_filter)
        if cached is not None:
            return [SearchResult(**item) for item in cached]
        reply = await self._live_search(query, time_filter)
        if reply.was_blocked():
            await self._sleep(self._settings.blocked_retry_seconds)
            reply = await self._live_search(query, time_filter)
        if not reply.was_blocked():
            self._cache.put_search(query, time_filter, [result.model_dump() for result in reply.results])
        return reply.results

    async def _live_search(self, query: str, time_filter: str | None) -> SearxngReply:
        await self._wait_for_gap()
        return await self._search_uncached(query, time_filter)

    async def _wait_for_gap(self) -> None:
        async with self._gap_lock:
            if self._last_live_search is not None:
                remaining = self._settings.min_seconds_between_searches - (self._clock() - self._last_live_search)
                if remaining > 0:
                    await self._sleep(remaining)
            self._last_live_search = self._clock()

    async def _search_uncached(self, query: str, time_range: str | None) -> SearxngReply:
        params = {"q": query, "format": "json", "language": SEARCH_LOCALE, "safesearch": "0"} | ({"time_range": time_range} if time_range else {})
        async with httpx.AsyncClient(timeout=self._settings.fetch_timeout_seconds + 4) as client:
            response = await client.get(f"{self._settings.searxng_url}/search", params=params)
        response.raise_for_status()
        reply = response.json()
        warn_about_unresponsive_engines(reply.get("unresponsive_engines", []))
        return SearxngReply(results=[to_search_result(item) for item in reply.get("results", [])], unresponsive_engines=reply.get("unresponsive_engines", []))


def warn_about_unresponsive_engines(unresponsive: list[list[str]]) -> None:
    """Search quietly narrows to the engines that still answer, so without this line a blocked or broken engine shows only as worse answers."""
    if unresponsive:
        _LOGGER.warning("SearXNG engines not answering: %s", describe_unresponsive_engines(unresponsive))


def describe_unresponsive_engines(unresponsive: list[list[str]]) -> str:
    """SearXNG names each silent engine with its reason, as [name, reason] pairs: "brave (too many requests)"."""
    return ", ".join(f"{name} ({reason})" for name, reason in unresponsive)


def to_search_result(item: dict) -> SearchResult:
    return SearchResult(title=item.get("title", ""), url=item.get("url", ""), snippet=item.get("content", "") or "", engines=list(item.get("engines", [])), score=float(item.get("score", 0.0)))
