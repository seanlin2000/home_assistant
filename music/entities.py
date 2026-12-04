"""The Home Assistant entities the music automations name: the ones config/music.toml sets, else the only entity of each kind Home Assistant has."""

from typing import Any, NamedTuple

from music.settings import HomeAssistantEntities


class EntityKind(NamedTuple):
    domain: str
    platform: str | None  # the integration that made the entity; None accepts any


# The Music Assistant integration and the Sonos integration each make a media player for the one speaker; the puck's satellite comes from ESPHome.
ENTITY_KINDS = {
    "player": EntityKind("media_player", "music_assistant"),
    "speaker": EntityKind("media_player", "sonos"),
    "satellite": EntityKind("assist_satellite", None),
}


class MusicEntities(NamedTuple):
    player: str
    speaker: str
    satellite: str


def music_entities(configured: HomeAssistantEntities, registry: list[dict[str, Any]]) -> MusicEntities:
    """Raises LookupError naming the candidates when an entity is missing, or when several could be meant and config/music.toml names none."""
    return MusicEntities(**{name: chosen_entity(name, getattr(configured, name), registry) for name in ENTITY_KINDS})


def chosen_entity(name: str, configured: str, registry: list[dict[str, Any]]) -> str:
    kind = ENTITY_KINDS[name]
    if configured:
        return existing_entity(name, configured, registry)
    candidates = [entry["entity_id"] for entry in enabled_entries(registry) if is_of_kind(entry, kind)]
    if len(candidates) != 1:
        raise LookupError(f"set {name} in config/music.toml: Home Assistant has {len(candidates)} {kind.platform or kind.domain} entities {candidates}")
    return candidates[0]


def other_music_assistant_players(registry: list[dict[str, Any]], player: str) -> list[str]:
    """Music Assistant makes a player for every speaker it ever saw (the puck, laptops and TVs on other networks); only `player` is the Sonos."""
    kind = ENTITY_KINDS["player"]
    return [entry["entity_id"] for entry in enabled_entries(registry) if is_of_kind(entry, kind) and entry["entity_id"] != player]


def existing_entity(name: str, configured: str, registry: list[dict[str, Any]]) -> str:
    if configured not in {entry["entity_id"] for entry in enabled_entries(registry)}:
        raise LookupError(f"config/music.toml names {name} = {configured!r}, which Home Assistant does not have (or has disabled)")
    return configured


def enabled_entries(registry: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [entry for entry in registry if not entry.get("disabled_by")]


def is_of_kind(entry: dict[str, Any], kind: EntityKind) -> bool:
    return entry["entity_id"].startswith(f"{kind.domain}.") and kind.platform in (None, entry.get("platform"))
