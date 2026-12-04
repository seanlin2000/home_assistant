"""The music automations ha_setup.py writes, and how the entities they name are found."""

import pytest

from music.automations import ACTIVE_SATELLITE_STATES, DUCKING_ID, LATEST_EPISODE_ID, ducking_automation, latest_episode_automation
from music.entities import MusicEntities, music_entities, other_music_assistant_players
from music.settings import DuckingSettings, HomeAssistantEntities, load_music_settings

NOTHING_CONFIGURED = HomeAssistantEntities(player="", speaker="", satellite="")
ENTITIES = MusicEntities(player="media_player.living_room_2", speaker="media_player.living_room", satellite="assist_satellite.puck")
DUCKING = DuckingSettings(volume=0.1, limit_seconds=180)


def registry_entry(entity_id: str, platform: str, disabled_by: str | None = None) -> dict[str, str | None]:
    return {"entity_id": entity_id, "platform": platform, "disabled_by": disabled_by}


ONE_SONOS_REGISTRY = [
    registry_entry("media_player.living_room", "sonos"),
    registry_entry("media_player.living_room_2", "music_assistant"),
    registry_entry("assist_satellite.puck", "esphome"),
    registry_entry("media_player.old_speaker", "sonos", disabled_by="user"),
    registry_entry("conversation.studio_assistant", "studio_assistant"),
]


def test_the_config_file_loads() -> None:
    settings = load_music_settings()

    assert 0 < settings.ducking.volume < 1


def test_each_entity_is_the_only_one_of_its_kind_when_none_is_configured() -> None:
    assert music_entities(NOTHING_CONFIGURED, ONE_SONOS_REGISTRY) == ENTITIES


def test_two_sonos_players_need_one_named_in_the_config() -> None:
    registry = [*ONE_SONOS_REGISTRY, registry_entry("media_player.kitchen", "sonos")]

    with pytest.raises(LookupError, match="set speaker in config/music.toml"):
        music_entities(NOTHING_CONFIGURED, registry)


def test_a_configured_entity_wins_over_the_search() -> None:
    registry = [*ONE_SONOS_REGISTRY, registry_entry("media_player.kitchen", "sonos")]
    configured = HomeAssistantEntities(player="", speaker="media_player.kitchen", satellite="")

    assert music_entities(configured, registry).speaker == "media_player.kitchen"


def test_a_configured_entity_home_assistant_lacks_is_refused() -> None:
    configured = HomeAssistantEntities(player="media_player.gone", speaker="", satellite="")

    with pytest.raises(LookupError, match="media_player.gone"):
        music_entities(configured, ONE_SONOS_REGISTRY)


def test_no_music_assistant_player_yet_is_refused_with_the_reason() -> None:
    registry = [entry for entry in ONE_SONOS_REGISTRY if entry["platform"] != "music_assistant"]

    with pytest.raises(LookupError, match="0 music_assistant entities"):
        music_entities(NOTHING_CONFIGURED, registry)


def test_the_other_music_assistant_players_are_every_enabled_one_but_the_sonos() -> None:
    registry = [
        *ONE_SONOS_REGISTRY,
        registry_entry("media_player.puck_music", "music_assistant"),
        registry_entry("media_player.retired_tv", "music_assistant", disabled_by="user"),
    ]

    assert other_music_assistant_players(registry, "media_player.living_room_2") == ["media_player.puck_music"]


def test_ducking_follows_the_puck_and_turns_down_the_sonos_player() -> None:
    automation = ducking_automation(ENTITIES, DUCKING)

    assert automation["id"] == DUCKING_ID
    assert automation["triggers"] == [{"trigger": "state", "entity_id": "assist_satellite.puck", "from": "idle", "to": ACTIVE_SATELLITE_STATES}]
    assert automation["variables"]["saved_volume"] == "{{ state_attr('media_player.living_room', 'volume_level') }}"
    lower, wait, restore = automation["actions"]
    assert lower["data"] == {"volume_level": 0.1}
    assert wait == {"wait_template": "{{ is_state('assist_satellite.puck', 'idle') }}", "timeout": {"seconds": 180}}
    assert restore["data"] == {"volume_level": "{{ saved_volume }}"}
    assert {lower["target"]["entity_id"], restore["target"]["entity_id"]} == {"media_player.living_room"}


def test_ducking_skips_a_speaker_already_at_or_below_the_ducked_volume() -> None:
    automation = ducking_automation(ENTITIES, DUCKING)

    assert automation["conditions"] == [{"condition": "template", "value_template": "{{ saved_volume is number and saved_volume > 0.1 }}"}]


def test_the_latest_episode_plays_on_the_music_assistant_player() -> None:
    automation = latest_episode_automation(ENTITIES)
    play = automation["actions"][0]

    assert automation["id"] == LATEST_EPISODE_ID
    assert automation["triggers"][0]["command"] == "play the (latest|newest) [episode of] {podcast}"
    assert play["target"] == {"entity_id": "media_player.living_room_2"}
    assert play["data"] == {"media_id": "{{ trigger.slots.podcast }}", "media_type": "podcast", "start_item": "latest"}
