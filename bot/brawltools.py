"""Small async client for the BrawlTools API (https://brawltools.net/docs).

Works without a key (500 requests/day per IP). A free key raises that to
3,000/day; set BRAWLTOOLS_API_KEY in .env to use one. The last seen daily
quota is kept on the client so callers can budget optional requests.
"""
from __future__ import annotations

import asyncio
from typing import Any

import aiohttp

BASE_URL = "https://api.brawltools.net"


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
        self._lock = asyncio.Lock()
        self.daily_remaining: int | None = None
        self.daily_reset: int | None = None  # unix seconds

    async def close(self) -> None:
        await self._session.close()

    async def _get(self, path: str) -> dict[str, Any]:
        async with self._lock:
            try:
                async with self._session.get(BASE_URL + path) as resp:
                    self._read_quota(resp.headers)
                    if resp.status != 200:
                        raise ApiError(f"{path} returned HTTP {resp.status}", resp.status)
                    payload = await resp.json()
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
                raise ApiError(f"{path} failed: {type(e).__name__}") from e
            finally:
                await asyncio.sleep(self._delay)
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            raise ApiError(f"{path} returned an unexpected payload")
        return data

    def _read_quota(self, headers) -> None:
        if headers.get("x-ratelimit-scope") != "default":
            return
        try:
            self.daily_remaining = int(headers["x-ratelimit-daily-remaining"])
            self.daily_reset = int(headers["x-ratelimit-daily-reset"])
        except (KeyError, ValueError):
            pass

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
