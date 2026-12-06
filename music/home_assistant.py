"""The Music tab's calls to Home Assistant (design doc v2/07 §3.7): the shortcuts automation, search, an album's songs, playback, and what a
sentence would match. Nothing here reaches Spotify itself; Music Assistant does, through Home Assistant's actions."""

from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

from music.automations import SHORTCUTS_ID, shortcuts_automation
from music.entities import MusicEntities, music_entities
from music.settings import HomeAssistantEntities
from music.store import MusicKind, Shortcut
from ops.ha_client import HomeAssistant

AUTOMATION_PATH = "/api/config/automation/config/{automation_id}"
SearchKind = Literal["Song", "Album", "Playlist", "Artist", "Podcast"]
MEDIA_TYPE_OF_KIND = {"Song": "track", "Album": "album", "Playlist": "playlist", "Artist": "artist", "Podcast": "podcast"}
KIND_OF_MEDIA_TYPE = {media_type: kind for kind, media_type in MEDIA_TYPE_OF_KIND.items()} | {"podcast_episode": "Episode"}
# The keys of music_assistant.search's reply, in the order the page lists them.
RESULT_KEYS = ("tracks", "albums", "playlists", "artists", "podcasts")


class SearchQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    artist: str = Field(default="", max_length=200)
    kind: SearchKind


class MusicItem(BaseModel):
    uri: str
    name: str
    kind: MusicKind
    line: str  # what the page shows under the name: the artists and album, or what kind of item it is
    image: str | None = None
    artist: str = ""  # the first artist, which the page offers to add to the speech recognizer's names


async def entities_of(ha: HomeAssistant, configured: HomeAssistantEntities) -> MusicEntities:
    return music_entities(configured, await ha.ws({"type": "config/entity_registry/list"}))


async def automation_in_home_assistant(ha: HomeAssistant, automation_id: str) -> dict[str, Any] | None:
    try:
        return await ha.get(AUTOMATION_PATH.format(automation_id=automation_id))
    except httpx.HTTPStatusError as error:
        if error.response.status_code == httpx.codes.NOT_FOUND:
            return None
        raise


async def write_shortcuts(ha: HomeAssistant, shortcuts: list[Shortcut], player: str) -> None:
    """Home Assistant validates the automation, writes it to its automations file, and reloads it. An automation needs a trigger, so with no
    shortcuts left it is deleted instead."""
    path = AUTOMATION_PATH.format(automation_id=SHORTCUTS_ID)
    if shortcuts:
        await ha.post(path, shortcuts_automation(shortcuts, player))
    elif await automation_in_home_assistant(ha, SHORTCUTS_ID) is not None:
        await ha.delete(path)


async def shortcuts_match_home_assistant(ha: HomeAssistant, shortcuts: list[Shortcut], player: str) -> bool:
    expected = shortcuts_automation(shortcuts, player) if shortcuts else None
    return await automation_in_home_assistant(ha, SHORTCUTS_ID) == expected


async def search(ha: HomeAssistant, query: SearchQuery, limit: int) -> list[MusicItem]:
    data: dict[str, Any] = {"config_entry_id": await music_assistant_entry_id(ha), "name": query.title, "media_type": [MEDIA_TYPE_OF_KIND[query.kind]], "limit": limit}
    if query.artist:
        data["artist"] = query.artist
    reply = await ha.post("/api/services/music_assistant/search?return_response", data)
    found = reply["service_response"]
    return [music_item(item) for key in RESULT_KEYS for item in found.get(key, [])]


async def music_assistant_entry_id(ha: HomeAssistant) -> str:
    entries = [entry for entry in await ha.get("/api/config/config_entries/entry") if entry["domain"] == "music_assistant"]
    if not entries:
        raise LookupError("Music Assistant is not set up in Home Assistant (design doc v2/07 §3.2)")
    return entries[0]["entry_id"]


def music_item(item: dict[str, Any]) -> MusicItem:
    kind = KIND_OF_MEDIA_TYPE.get(item["media_type"], "Song")
    artists = [artist["name"] for artist in item.get("artists") or []]
    album = (item.get("album") or {}).get("name") if kind == "Song" else None
    line = " · ".join(part for part in (", ".join(artists), album) if part) or kind.lower()
    artist = item["name"] if kind == "Artist" else (artists[0] if artists else "")
    return MusicItem(uri=item["uri"], name=item["name"], kind=kind, line=line, image=item.get("image"), artist=artist)


async def album_tracks(ha: HomeAssistant, player: str, uri: str) -> list[MusicItem]:
    """Home Assistant's Music Assistant browser opens an album into its songs; it leaves podcasts out, so episodes come from music_assistant.py."""
    reply = await ha.post("/api/services/media_player/browse_media?return_response", {"entity_id": player, "media_content_id": uri, "media_content_type": "album"})
    listing = reply["service_response"][player]
    album = listing.get("title", "")
    return [MusicItem(uri=child["media_content_id"], name=child["title"], kind="Song", line=album, image=child.get("thumbnail")) for child in listing.get("children") or []]


async def play(ha: HomeAssistant, player: str, uri: str, latest_episode: bool) -> None:
    data: dict[str, Any] = {"entity_id": player, "media_id": uri}
    if latest_episode:
        data["start_item"] = "latest"
    await ha.post("/api/services/music_assistant/play_media", data)


async def sentence_matches(ha: HomeAssistant, sentences: list[str]) -> list[dict[str, Any] | None]:
    """What Home Assistant's own agent would match for each sentence, without running it: the command behind Developer tools → Assist. A sentence
    trigger comes back as source "trigger" with its sentence, a built-in sentence as source "builtin" with its intent and slots, no match as None."""
    reply = await ha.ws({"type": "conversation/agent/homeassistant/debug", "sentences": sentences, "language": "en"})
    return reply["results"]
