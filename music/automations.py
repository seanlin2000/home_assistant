"""The Home Assistant automations ha_setup.py writes for music (doc 07 §3.3 and §3.5), as the dictionaries Home Assistant's automation API takes."""

from typing import Any

from music.entities import MusicEntities
from music.settings import DuckingSettings

DUCKING_ID = "music_ducking"
LATEST_EPISODE_ID = "music_latest_episode"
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
