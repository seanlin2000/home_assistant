"""The Home Assistant automations ha_setup.py writes for music (doc 07 §3.3 and §3.5), as the dictionaries Home Assistant's automation API takes."""

from typing import Any

from music.entities import MusicEntities
from music.settings import DuckingSettings
from music.store import Shortcut, trigger_phrases

DUCKING_ID = "music_ducking"
LATEST_EPISODE_ID = "music_latest_episode"
SHORTCUTS_ID = "music_shortcuts"
# Characters Home Assistant's templates give meaning to. A title from Spotify is spoken back in set_conversation_response, which is a template.
TEMPLATE_CHARACTERS = str.maketrans("", "", "{}%#")
# The puck leaves idle when the wake word is heard and returns once the answer, and any follow-up question, is over.
ACTIVE_SATELLITE_STATES = ["listening", "processing", "responding"]
# Music Assistant's "volume up" and "volume down" move the volume 1 to 3 points (its adaptive ladder, players/volume.py). A change this small while
# ducked is a nudge, carried over to the saved volume; a larger one is a level the user set, which is kept.
NUDGE_WINDOW = 0.05
LATEST_EPISODE_SENTENCE = "play the (latest|newest) [episode of] {podcast}"
SHUFFLE_ID = "music_shuffle"
SHUFFLE_PLAYLIST_SENTENCES = ["shuffle [my|the] playlist {playlist}", "play [my|the] playlist {playlist} (on shuffle|shuffled)"]
SHUFFLE_ON_SENTENCES = ["turn (on shuffle|shuffle on)", "shuffle on"]
SHUFFLE_OFF_SENTENCES = ["turn (off shuffle|shuffle off)", "shuffle off", "stop shuffling"]


def ducking_automation(entities: MusicEntities, ducking: DuckingSettings) -> dict[str, Any]:
    """Only the volume is saved and put back. Sonos's snapshot and restore would restart the source, which cuts off a Bluetooth stream, and there
    is no "is playing" condition, so Bluetooth and AirPlay audio are ducked too. A volume command heard while ducked is kept (volume_after_ducking)."""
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
            volume_after_ducking(entities.speaker, ducking.volume),
        ],
    }


def volume_after_ducking(speaker: str, ducked_volume: float) -> dict[str, Any]:
    """The saved volume plus whatever the user nudged it by while ducked ("volume down" gives the saved volume less a step); a volume set further
    from the ducked one ("set the volume to 40%") stays as set."""
    settled = f"state_attr('{speaker}', 'volume_level')"
    nudged = f"{settled} is number and ({settled} - {ducked_volume}) | abs <= {NUDGE_WINDOW}"
    restored = f"([[saved_volume + {settled} - {ducked_volume}, 0] | max, 1] | min) | round(2)"
    return {"if": [{"condition": "template", "value_template": f"{{{{ {nudged} }}}}"}], "then": [set_volume(speaker, f"{{{{ {restored} }}}}")]}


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


def shuffle_automation(entities: MusicEntities) -> dict[str, Any]:
    """Home Assistant's built-in sentences have no shuffle, and its play_media action takes no shuffle before Home Assistant 2026.12. So the queue's
    shuffle is switched on first: Music Assistant keeps a queue's shuffle for a playlist it starts and shuffles the playlist as it loads it (2.10.15,
    player_queues/controller.py _settled_shuffle). Shuffle then stays on for later playlists and artists, until an album, a podcast, or "turn off
    shuffle" switches it off."""
    player = entities.player
    return {
        "id": SHUFFLE_ID,
        "alias": "Shuffle a playlist, or turn shuffle on or off",
        "description": "Written by scripts/ha_setup.py (design doc v2/07 §3.3); edits here are overwritten on its next run.",
        "mode": "restart",
        "triggers": [
            {"trigger": "conversation", "id": "playlist", "command": SHUFFLE_PLAYLIST_SENTENCES},
            {"trigger": "conversation", "id": "on", "command": SHUFFLE_ON_SENTENCES},
            {"trigger": "conversation", "id": "off", "command": SHUFFLE_OFF_SENTENCES},
        ],
        "actions": [
            {
                "choose": [
                    trigger_branch("playlist", [set_shuffle(player, True), play_playlist(player), {"set_conversation_response": "Shuffling {{ trigger.slots.playlist }}."}]),
                    trigger_branch("on", [set_shuffle(player, True), {"set_conversation_response": "Shuffle is on."}]),
                    trigger_branch("off", [set_shuffle(player, False), {"set_conversation_response": "Shuffle is off."}]),
                ],
            },
        ],
    }


def trigger_branch(trigger_id: str, sequence: list[dict[str, Any]]) -> dict[str, Any]:
    return {"conditions": [{"condition": "trigger", "id": trigger_id}], "sequence": sequence}


def set_shuffle(player: str, shuffle: bool) -> dict[str, Any]:
    """A queue playing one of Music Assistant's dynamic mixes refuses a shuffle change; the playlist that follows replaces the mix, so it still plays."""
    return {"action": "media_player.shuffle_set", "target": {"entity_id": player}, "data": {"shuffle": shuffle}, "continue_on_error": True}


def play_playlist(player: str) -> dict[str, Any]:
    return {"action": "music_assistant.play_media", "target": {"entity_id": player}, "data": {"media_id": "{{ trigger.slots.playlist }}", "media_type": "playlist"}}


def shortcuts_automation(shortcuts: list[Shortcut], player: str) -> dict[str, Any]:
    """Every shortcut in one automation, rewritten whole on each save (doc 07 §3.4): a sentence trigger per shortcut, named by its id, and a branch
    per shortcut that plays its item. The phrases are plain words (music/store.py), and a song's title phrases add only quotation marks, which Home
    Assistant reads as text, so none can widen its own trigger."""
    sentences = trigger_phrases(shortcuts)
    return {
        "id": SHORTCUTS_ID,
        "alias": "Music shortcuts (written by the dashboard)",
        "description": "Written by the dashboard's Music tab (design doc v2/07 §3.4); edits here are overwritten on its next save.",
        "mode": "restart",
        "triggers": [{"trigger": "conversation", "id": str(shortcut.id), "command": sentences[shortcut.id]} for shortcut in shortcuts],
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
