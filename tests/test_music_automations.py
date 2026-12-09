"""The music automations ha_setup.py writes, and how the entities they name are found."""

import jinja2
import pytest
from hassil import Intents, recognize_best
from hassil.intents import WildcardSlotList

from music.automations import ACTIVE_SATELLITE_STATES, DUCKING_ID, LATEST_EPISODE_ID, SHUFFLE_ID, ducking_automation, latest_episode_automation, shuffle_automation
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
    assert {lower["target"]["entity_id"], restore["then"][0]["target"]["entity_id"]} == {"media_player.living_room"}


@pytest.mark.parametrize(
    ("volume_when_idle", "volume_after"),
    [
        (0.10, 0.28),  # nothing said about the volume: the saved volume comes back
        (0.08, 0.26),  # "volume down" while ducked: Music Assistant's step of two points, taken from the saved volume
        (0.12, 0.30),  # "volume up"
        (0.40, None),  # "set the volume to 40%": kept as set
        (None, None),  # the speaker went unavailable: nothing is set
    ],
)
def test_after_ducking_a_volume_command_heard_while_ducked_is_kept(volume_when_idle: float | None, volume_after: float | None) -> None:
    restore = ducking_automation(ENTITIES, DUCKING)["actions"][-1]

    assert home_assistant_template(restore["if"][0]["value_template"], volume_when_idle) == str(volume_after is not None)
    if volume_after is not None:
        assert float(home_assistant_template(restore["then"][0]["data"]["volume_level"], volume_when_idle)) == pytest.approx(volume_after)


def home_assistant_template(template: str, speaker_volume: float | None) -> str:
    """Home Assistant's templates are Jinja with state_attr added; the ducked volume was saved at 0.28."""
    return jinja2.Environment().from_string(template).render(saved_volume=0.28, state_attr=lambda entity, attribute: speaker_volume)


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


def sentence_trigger_intents(automation: dict) -> Intents:
    """default_agent's _rebuild_trigger_intents: each sentence trigger becomes an intent of its own, named here by the trigger's id."""
    intents = {trigger["id"]: {"data": [{"sentences": trigger["command"]}]} for trigger in automation["triggers"]}
    return Intents.from_dict({"language": "en", "intents": intents})


def matched_trigger(text: str) -> tuple[str, dict[str, str]] | None:
    """The trigger a sentence fires, and its wildcard slots, matched as Home Assistant 2026.9.1 matches sentence triggers."""
    result = recognize_best(text, sentence_trigger_intents(shuffle_automation(ENTITIES)), slot_lists={"playlist": WildcardSlotList("playlist")}, language="en")
    return (result.intent.name, {name: slot.text for name, slot in result.entities.items()}) if result else None


@pytest.mark.parametrize(
    ("sentence", "playlist"),
    [
        ("shuffle my playlist Running", "Running"),
        ("shuffle the playlist Road Trip", "Road Trip"),
        ("play my playlist Running on shuffle", "Running"),
        ("play the playlist Road Trip shuffled", "Road Trip"),
    ],
)
def test_a_shuffle_sentence_names_the_playlist(sentence: str, playlist: str) -> None:
    assert matched_trigger(sentence) == ("playlist", {"playlist": playlist})


@pytest.mark.parametrize(
    ("sentence", "trigger_id"),
    [("turn on shuffle", "on"), ("turn shuffle on", "on"), ("shuffle on", "on"), ("turn off shuffle", "off"), ("turn shuffle off", "off"), ("stop shuffling", "off")],
)
def test_shuffle_can_be_turned_on_and_off_by_itself(sentence: str, trigger_id: str) -> None:
    assert matched_trigger(sentence) == (trigger_id, {})


def test_a_plain_play_is_left_to_home_assistants_own_sentence() -> None:
    assert matched_trigger("play my playlist Running") is None


def test_shuffle_is_switched_on_before_the_playlist_plays_on_the_music_assistant_player() -> None:
    automation = shuffle_automation(ENTITIES)
    branches = {branch["conditions"][0]["id"]: branch["sequence"] for branch in automation["actions"][0]["choose"]}
    shuffle_set, play, reply = branches["playlist"]

    assert automation["id"] == SHUFFLE_ID
    assert shuffle_set == {"action": "media_player.shuffle_set", "target": {"entity_id": "media_player.living_room_2"}, "data": {"shuffle": True}, "continue_on_error": True}
    assert play["target"] == {"entity_id": "media_player.living_room_2"}
    assert play["data"] == {"media_id": "{{ trigger.slots.playlist }}", "media_type": "playlist"}
    assert jinja2.Environment().from_string(reply["set_conversation_response"]).render(trigger={"slots": {"playlist": "Running"}}) == "Shuffling Running."
    assert [sequence[0]["data"] for sequence in (branches["on"], branches["off"])] == [{"shuffle": True}, {"shuffle": False}]
