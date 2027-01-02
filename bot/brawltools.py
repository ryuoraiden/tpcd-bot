"""Small async client for the BrawlTools API (https://brawltools.net/docs).

Works without a key (500 requests/day per IP). A free key raises that to
3,000/day; set BRAWLTOOLS_API_KEY in .env to use one. The last seen daily
quota is kept on the client so callers can budget optional requests.

Histories are "heavy" requests with an allowance of their own (200/day, one a
second). They need a key, and the last few of a day are never used up.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

import aiohttp

BASE_URL = "https://api.brawltools.net"
CDN_URL = "https://cdn.brawltools.net"
HEAVY_RESERVE = 5


class ApiError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class BrawlToolsClient:
    def __init__(self, api_key: str = "") -> None:
        headers = {"User-Agent": "discord-club-bot/1.0"}
        if api_key:
            headers["X-API-Key"] = api_key
        self._session = aiohttp.ClientSession(
            headers=headers, timeout=aiohttp.ClientTimeout(total=20)
        )
        # Anonymous allows 2 requests/second, a free key 5.
        self._delay = 0.25 if api_key else 0.6
        self._next = 0.0
        self._lock = asyncio.Lock()
        self._heavy_lock = asyncio.Lock()
        self._heavy_left: int | None = None
        self._heavy_reset = 0.0
        self._heavy_next = 0.0
        self.daily_remaining: int | None = None
        self.daily_reset: int | None = None  # unix seconds

    async def close(self) -> None:
        await self._session.close()

    async def _get(self, path: str, kind: type = dict) -> Any:
        """The `data` of an answer, or the whole body when kind is bytes."""
        async with self._lock:
            await asyncio.sleep(max(0.0, self._next - time.monotonic()))
            try:
                async with self._session.get(BASE_URL + path) as resp:
                    self._read_quota(resp.headers)
                    if resp.status != 200:
                        raise ApiError(f"{path} returned HTTP {resp.status}", resp.status)
                    if kind is bytes:
                        return await resp.read()
                    payload = await resp.json()
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
                raise ApiError(f"{path} failed: {type(e).__name__}") from e
            finally:
                self._next = time.monotonic() + self._delay
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, kind):
            raise ApiError(f"{path} returned an unexpected payload")
        return data

    def _read_quota(self, headers) -> None:
        try:
            left, reset = int(headers["x-ratelimit-daily-remaining"]), int(headers["x-ratelimit-daily-reset"])
        except (KeyError, ValueError):
            return
        if headers.get("x-ratelimit-scope") == "default":
            self.daily_remaining, self.daily_reset = left, reset
        elif headers.get("x-ratelimit-scope") == "heavy":
            self._heavy_left, self._heavy_reset = left, reset

    async def _heavy(self, path: str, kind: type = dict) -> Any:
        async with self._heavy_lock:
            if self._heavy_left is not None and self._heavy_left <= HEAVY_RESERVE and time.time() < self._heavy_reset:
                raise ApiError(f"{path} skipped, today's history requests are used up", 429)
            for last_try in (False, True):
                await asyncio.sleep(max(0.0, self._heavy_next - time.monotonic()))
                try:
                    return await self._get(path, kind)
                except ApiError as e:
                    if e.status != 429 or last_try:  # 429: the second before wasn't over yet
                        raise
                finally:
                    self._heavy_next = time.monotonic() + 1.1

    async def club(self, tag: str) -> dict[str, Any]:
        data = await self._get(f"/clubs/{tag.lstrip('#')}")
        if "name" not in data or not isinstance(data.get("members"), list):
            raise ApiError(f"club {tag} came back without a member list")
        return data

    async def player(self, tag: str) -> dict[str, Any]:
        data = await self._get(f"/players/{tag.lstrip('#')}")
        if "name" not in data:
            raise ApiError(f"player {tag} came back without a name")
        return data

    async def club_log(self, tag: str, limit: int = 250) -> list[dict[str, Any]]:
        """BrawlTools' own record of joins, leaves and changes, newest first.

        Needs a key. 250 is the most it returns and there is no paging.
        """
        items = (await self._get(f"/clubs/{tag.lstrip('#')}/log?limit={limit}")).get("items")
        if not isinstance(items, list):
            raise ApiError(f"club log for {tag} came back without items")
        return items

    async def battlelog(self, tag: str) -> list[dict[str, Any]]:
        """The last 25 battles or so, newest first."""
        items = (await self._get(f"/players/{tag.lstrip('#')}/battlelog")).get("items")
        return items if isinstance(items, list) else []

    async def seasons(self, tag: str, limit: int = 12) -> list[dict[str, Any]]:
        """Finished trophy seasons, newest first. Heavy."""
        items = (await self._heavy(f"/players/{tag.lstrip('#')}/history/seasons?limit={limit}")).get("items")
        return items if isinstance(items, list) else []

    async def push(self, tag: str) -> dict[str, Any]:
        """Trophies at the start of today, this week and this season. Heavy."""
        return await self._heavy(f"/players/{tag.lstrip('#')}/push")

    async def brawlers(self) -> list[dict[str, Any]]:
        """Every brawler in the game, with what there is to unlock for each."""
        return await self._get("/brawlers", list)

    async def events(self) -> dict[str, Any]:
        """Maps in the game now and next, with win rates."""
        return await self._get("/events")

    async def best_build(self, brawler: int) -> bytes:
        """A ready-made picture with a brawler's best build. Heavy."""
        return await self._heavy(f"/brawlers/{brawler}/bestbuild", bytes)

    async def image(self, path: str) -> bytes | None:
        """A picture from their image host (no quota), None if it isn't there."""
        try:
            async with self._session.get(f"{CDN_URL}/{path}") as resp:
                return await resp.read() if resp.status == 200 else None
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return None
