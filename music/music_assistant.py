"""Music Assistant's own HTTP API, for the one thing Home Assistant cannot list: a podcast's episodes (design doc v2/07 §3.7). Its long-lived token
lives in the Keychain and lasts a year."""

from datetime import datetime
from typing import Any

import httpx
from pydantic import BaseModel

from music.store import MUSIC_URI

KEYCHAIN_SERVICE = "studio-assistant"
KEYCHAIN_ACCOUNT = "music-assistant-token"  # carried to a new Mac by scripts/export_to_new_mac.sh and scripts/bootstrap_mac.sh
EPISODE_LIMIT = 50
TIMEOUT_SECONDS = 15


class Episode(BaseModel):
    uri: str
    name: str
    released: str | None  # an ISO date, when the feed gives one
    minutes: int | None
    fully_played: bool


class MusicAssistant:
    def __init__(self, url: str, token: str, http: httpx.AsyncClient | None = None) -> None:
        self.url = url.rstrip("/")
        self.token = token
        self.http = http or httpx.AsyncClient(timeout=TIMEOUT_SECONDS)

    async def podcast_episodes(self, uri: str, search: str) -> list[Episode]:
        """Newest first, which is Music Assistant's order when no sort is asked for."""
        provider, item_id = podcast_address(uri)
        arguments: dict[str, Any] = {"item_id": item_id, "provider_instance_id_or_domain": provider, "limit": EPISODE_LIMIT}
        if search:
            arguments["search"] = search
        return [episode_of(item) for item in await self.command("music/podcasts/podcast_episodes", arguments)]

    async def command(self, command: str, arguments: dict[str, Any]) -> Any:
        payload = {"command": command, "args": arguments, "message_id": "dashboard"}
        response = await self.http.post(f"{self.url}/api", json=payload, headers={"Authorization": f"Bearer {self.token}"})
        response.raise_for_status()
        return response.json()

    async def close(self) -> None:
        await self.http.aclose()


def podcast_address(uri: str) -> tuple[str, str]:
    """spotify://podcast/abc → ("spotify", "abc"): the provider and the item id the episodes command asks for."""
    match = MUSIC_URI.match(uri)
    if match is None or match.group(1) != "podcast":
        raise ValueError(f"not a podcast address: {uri}")
    provider, rest = uri.split("://", 1)
    return provider, rest.split("/", 1)[1]


def episode_of(item: dict[str, Any]) -> Episode:
    released = (item.get("metadata") or {}).get("release_date")
    duration = item.get("duration") or 0
    return Episode(
        uri=item["uri"],
        name=item["name"],
        released=datetime.fromisoformat(released).date().isoformat() if released else None,
        minutes=round(duration / 60) if duration else None,
        fully_played=bool(item.get("fully_played")),
    )
