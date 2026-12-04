"""The Home Assistant automations ha_setup.py writes for music (doc 07 §3.3 and §3.5), as the dictionaries Home Assistant's automation API takes."""

from typing import Any

from music.entities import MusicEntities
from music.settings import DuckingSettings
from music.store import Shortcut

DUCKING_ID = "music_ducking"
LATEST_EPISODE_ID = "music_latest_episode"
SHORTCUTS_ID = "music_shortcuts"
# Characters Home Assistant's templates give meaning to. A title from Spotify is spoken back in set_conversation_response, which is a template.
TEMPLATE_CHARACTERS = str.maketrans("", "", "{}%#")
# The puck leaves idle when the wake word is heard and returns once the answer, and any follow-up question, is over.
ACTIVE_SATELLITE_STATES = ["listening", "processing", "responding"]
LATEST_EPISODE_SENTENCE = "play the (latest|newest) [episode of] {podcast}"


def ducking_automation(entities: MusicEntities, ducking: DuckingSettings) -> dict[str, Any]:
    """Only the volume is saved and put back. Sonos's snapshot and restore would restart the source, which cuts off a Bluetooth stream, and there
    is no "is playing" condition, so Bluetooth and AirPlay audio are ducked too."""
    return {
        "id": DUCKING_ID,
        "alias": "Duck the Sonos while Jarvis listens or speaks",
        "description": "Written by scripts/ha_setup.py (design doc v2/07 §3.5); edits here are overwritten on its next run.",
        "mode": "single",
        "triggers": [{"trigger": "state", "entity_id": entities.satellite, "from": "idle", "to": ACTIVE_SATELLITE_STATES}],
        "variables": {"saved_volume": f"{{{{ state_attr('{entities.speaker}', 'volume_level') }}}}"},
        "conditions": [{"condition": "template", "value_template": f"{{{{ saved_volume is number and saved_volume > {ducking.volume} }}}}"}],
        "actions": [
            set_volume(entities.speaker, ducking.volume),
            {"wait_template": f"{{{{ is_state('{entities.satellite}', 'idle') }}}}", "timeout": {"seconds": ducking.limit_seconds}},
            set_volume(entities.speaker, "{{ saved_volume }}"),
        ],
    }


def set_volume(speaker: str, volume_level: float | str) -> dict[str, Any]:
    return {"action": "media_player.volume_set", "target": {"entity_id": speaker}, "data": {"volume_level": volume_level}}


def latest_episode_automation(entities: MusicEntities) -> dict[str, Any]:
    """Home Assistant's built-in "play X" sentences cannot ask for the newest episode, and a plain podcast play starts at the oldest unfinished one."""
    return {
        "id": LATEST_EPISODE_ID,
        "alias": "Play the latest episode of a podcast",
        "description": "Written by scripts/ha_setup.py (design doc v2/07 §3.3); edits here are overwritten on its next run.",
        "mode": "restart",
        "triggers": [{"trigger": "conversation", "command": LATEST_EPISODE_SENTENCE}],
        "actions": [
            {
                "action": "music_assistant.play_media",
                "target": {"entity_id": entities.player},
                "data": {"media_id": "{{ trigger.slots.podcast }}", "media_type": "podcast", "start_item": "latest"},
            },
            {"set_conversation_response": "Playing the latest {{ trigger.slots.podcast }}."},
        ],
    }


def shortcuts_automation(shortcuts: list[Shortcut], player: str) -> dict[str, Any]:
    """Every shortcut in one automation, rewritten whole on each save (doc 07 §3.4): a sentence trigger per shortcut, named by its id, and a branch
    per shortcut that plays its item. The phrases are plain words (music/store.py), so none can widen its own trigger."""
    return {
        "id": SHORTCUTS_ID,
        "alias": "Music shortcuts (written by the dashboard)",
        "description": "Written by the dashboard's Music tab (design doc v2/07 §3.4); edits here are overwritten on its next save.",
        "mode": "restart",
        "triggers": [{"trigger": "conversation", "id": str(shortcut.id), "command": shortcut.phrases} for shortcut in shortcuts],
        "actions": [{"choose": [shortcut_branch(shortcut, player) for shortcut in shortcuts]}],
    }


def shortcut_branch(shortcut: Shortcut, player: str) -> dict[str, Any]:
    data: dict[str, Any] = {"media_id": shortcut.uri}
    if shortcut.latest_episode:
        data["start_item"] = "latest"
    return {
        "conditions": [{"condition": "trigger", "id": str(shortcut.id)}],
        "sequence": [
            {"action": "music_assistant.play_media", "target": {"entity_id": player}, "data": data},
            {"set_conversation_response": spoken_reply(shortcut)},
        ],
    }


def spoken_reply(shortcut: Shortcut) -> str:
    name = shortcut.name.translate(TEMPLATE_CHARACTERS).strip() or "your shortcut"
    return f"Playing the latest {name}." if shortcut.latest_episode else f"Playing {name}."
