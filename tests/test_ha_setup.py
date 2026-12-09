"""The setup script is loaded by file path because scripts/ is not a package."""

import argparse
import asyncio
from pathlib import Path

import pytest
from dotenv import dotenv_values

from ops.ha_client import entity_of_config_entry
from utils.module_utils import module_from_file
from voice_server.handlers import JARVIS
from voice_server.settings import load_voice_settings

SCRIPT_PATH = Path("scripts/ha_setup.py")
ha_setup = module_from_file("ha_setup", SCRIPT_PATH)


def parsed(monkeypatch: pytest.MonkeyPatch, *flags: str) -> argparse.Namespace:
    monkeypatch.setattr("sys.argv", ["ha_setup.py", "--host", "192.168.1.60", *flags])
    return ha_setup.parse_args()


def test_the_pipeline_voice_follows_the_engine_config_voice_toml_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    args = parsed(monkeypatch)

    assert args.tts == load_voice_settings().voice.engine
    assert (args.tts_language, args.tts_voice) == ha_setup.TTS_DEFAULTS[args.tts]


def test_omnivoice_speaks_as_jarvis_in_british_english(monkeypatch: pytest.MonkeyPatch) -> None:
    args = parsed(monkeypatch, "--tts", "omnivoice")

    assert (args.tts, args.tts_language, args.tts_voice) == ("omnivoice", "en_GB", "jarvis")


def test_the_omnivoice_default_is_a_voice_the_server_advertises() -> None:
    _, voice = ha_setup.TTS_DEFAULTS["omnivoice"]

    assert voice == JARVIS, "a voice the server does not list fails every run with tts-not-supported"


def test_kokoro_speaks_with_its_fable_voice(monkeypatch: pytest.MonkeyPatch) -> None:
    args = parsed(monkeypatch, "--tts", "kokoro")

    assert (args.tts, args.tts_language, args.tts_voice) == ("kokoro", "en_GB", "bm_fable")


def test_piper_is_no_longer_a_voice_the_pipeline_can_take(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(SystemExit):
        parsed(monkeypatch, "--tts", "piper")


def test_a_named_voice_and_language_override_the_engine_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    args = parsed(monkeypatch, "--tts", "kokoro", "--tts-voice", "af_heart", "--tts-language", "en_US")

    assert (args.tts, args.tts_language, args.tts_voice) == ("kokoro", "en_US", "af_heart")


def test_the_payload_carries_the_text_to_speech_choice_with_a_region_code() -> None:
    payload = ha_setup.pipeline_payload("stt.qwen3_asr", "conversation.studio_assistant", ha_setup.TextToSpeech("tts.omnivoice", "en_GB", "jarvis"))

    assert (payload["tts_engine"], payload["tts_language"], payload["tts_voice"]) == ("tts.omnivoice", "en_GB", "jarvis")
    assert (payload["stt_engine"], payload["conversation_engine"], payload["name"]) == ("stt.qwen3_asr", "conversation.studio_assistant", "Jarvis")


# The entity registry on the new Studio, 2026-12-02: the integrations step had just made fresh Wyoming entries, which Home Assistant named after what
# each server advertises, and Piper's add-on entry kept its own name.
STUDIO_REGISTRY = [
    {"entity_id": "stt.qwen3_asr", "platform": "wyoming", "config_entry_id": "speech-entry"},
    {"entity_id": "tts.omnivoice", "platform": "wyoming", "config_entry_id": "voice-entry"},
    {"entity_id": "tts.piper", "platform": "wyoming", "config_entry_id": "piper-entry"},
    {"entity_id": "wake_word.openwakeword", "platform": "wyoming", "config_entry_id": "wake-entry"},
    {"entity_id": "conversation.studio_assistant", "platform": "studio_assistant", "config_entry_id": "agent-entry"},
]


def test_the_speech_entity_is_the_one_the_recorded_entry_made_whatever_its_name() -> None:
    assert entity_of_config_entry(STUDIO_REGISTRY, "stt", "speech-entry") == "stt.qwen3_asr"


def test_the_voice_entity_is_the_one_the_voice_port_s_entry_made_whichever_engine_answers() -> None:
    assert entity_of_config_entry(STUDIO_REGISTRY, "tts", "voice-entry") == "tts.omnivoice"


@pytest.mark.parametrize("recorded_entry", [None, "an-entry-that-was-removed"])
def test_a_missing_entry_says_to_run_the_integrations_step(recorded_entry: str | None) -> None:
    with pytest.raises(LookupError, match="--only integrations"):
        entity_of_config_entry(STUDIO_REGISTRY, "stt", recorded_entry)


def test_the_entry_keys_stay_the_ones_earlier_runs_recorded() -> None:
    keys = [ha_setup.wyoming_entry_env_key(service) for service in (ha_setup.SPEECH_SERVICE, ha_setup.VOICE_SERVICE)]

    assert keys == ["HA_WYOMING_WHISPER_ENTRY", "HA_WYOMING_KOKORO_ENTRY"]


@pytest.mark.parametrize("engine", sorted(ha_setup.TTS_DEFAULTS))
def test_every_engine_default_language_is_a_region_code(engine: str) -> None:
    language, _ = ha_setup.TTS_DEFAULTS[engine]

    assert language.startswith("en_"), "a bare 'en' is accepted by the pipeline editor and then fails every run with tts-not-supported"


# The entries a move from the laptop found on 2026-11-11: two of each Wyoming service, the second left behind by an earlier setup run.
LAPTOP_ENTRIES = [
    {"entry_id": "whisper-1", "domain": "wyoming", "title": "mlx-whisper"},
    {"entry_id": "kokoro-1", "domain": "wyoming", "title": "kokoro"},
    {"entry_id": "whisper-2", "domain": "wyoming", "title": "mlx-whisper"},
    {"entry_id": "kokoro-2", "domain": "wyoming", "title": "kokoro"},
    {"entry_id": "piper", "domain": "wyoming", "title": "Piper"},
    {"entry_id": "agent", "domain": "studio_assistant", "title": "Studio Assistant"},
]


def test_an_entry_made_for_this_address_is_kept() -> None:
    saved = {"HA_WYOMING_WHISPER_ENTRY": "whisper-2", "HA_WYOMING_HOST": "192.168.1.162"}

    assert ha_setup.wyoming_entry_is_current(LAPTOP_ENTRIES, saved, "HA_WYOMING_WHISPER_ENTRY", "192.168.1.162")


def test_an_entry_made_for_another_address_is_replaced() -> None:
    saved = {"HA_WYOMING_WHISPER_ENTRY": "whisper-2", "HA_WYOMING_HOST": "192.168.1.152"}

    assert not ha_setup.wyoming_entry_is_current(LAPTOP_ENTRIES, saved, "HA_WYOMING_WHISPER_ENTRY", "192.168.1.162")


def test_an_entry_from_before_the_address_was_recorded_is_replaced_once() -> None:
    saved = {"HA_WYOMING_WHISPER_ENTRY": "whisper-2"}

    assert not ha_setup.wyoming_entry_is_current(LAPTOP_ENTRIES, saved, "HA_WYOMING_WHISPER_ENTRY", "192.168.1.162")


MAC_IP = "192.168.1.167"


def wyoming_entry(entry_id: str, title: str, source: str = "user") -> dict[str, str]:
    return {"entry_id": entry_id, "domain": "wyoming", "title": title, "source": source}


def registry_item(entity_id: str, config_entry_id: str) -> dict[str, str]:
    return {"entity_id": entity_id, "platform": "wyoming", "config_entry_id": config_entry_id}


# The new Studio after three setup runs on 2026-12-02: each run restored the export's .env, lost the ids the run before had recorded, and made
# another pair of entries, all titled after what the servers advertise. Piper's and openWakeWord's entries come from their add-ons.
THREE_RUNS_ENTRIES = [
    wyoming_entry("piper", "Piper", source="hassio"),
    wyoming_entry("wake", "openWakeWord", source="hassio"),
    *(wyoming_entry(f"speech-{run}", "qwen3-asr") for run in (1, 2, 3)),
    *(wyoming_entry(f"voice-{run}", "omnivoice") for run in (1, 2, 3)),
]
THREE_RUNS_REGISTRY = [
    registry_item("tts.piper", "piper"),
    registry_item("wake_word.openwakeword", "wake"),
    *(registry_item(f"stt.qwen3_asr_{run}", f"speech-{run}") for run in (1, 2, 3)),
    *(registry_item(f"tts.omnivoice_{run}", f"voice-{run}") for run in (1, 2, 3)),
]


class RecordingHomeAssistant:
    """Answers the integrations step's reads from fixed entries and registry, and records every entry it removes and every flow it starts."""

    def __init__(self, entries: list[dict[str, str]], registry: list[dict[str, str]]) -> None:
        self.entries = entries
        self.registry = registry
        self.removed: list[str] = []
        self.created: list[dict[str, object]] = []

    async def get(self, path: str) -> list[dict[str, str]]:
        return self.entries

    async def ws(self, message: dict[str, str]) -> list[dict[str, str]]:
        return self.registry

    async def delete(self, path: str) -> None:
        self.removed.append(path.rsplit("/", 1)[1])

    async def post(self, path: str, payload: dict[str, object]) -> dict[str, object]:
        if path == "/api/config/config_entries/flow":
            return {"flow_id": "started"}
        self.created.append(payload)
        return {"type": "create_entry", "result": {"entry_id": f"new-{payload['port']}"}}


async def do_nothing(*arguments: object) -> None:
    return None


def run_integrations(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ha: RecordingHomeAssistant, saved: dict[str, str]) -> dict[str, str | None]:
    """The step against a recording Home Assistant, with .env in a temporary folder; returns .env as the step left it."""
    env_path = tmp_path / ".env"
    env_path.write_text("".join(f"{name}={value}\n" for name, value in saved.items()))
    monkeypatch.setattr(ha_setup, "ENV_PATH", env_path)
    monkeypatch.setattr(ha_setup, "confirm_discovered_flows", do_nothing)
    monkeypatch.setattr(ha_setup, "point_studio_assistant_at_harness", do_nothing)
    monkeypatch.setattr(ha_setup, "harness_settings", lambda mac_ip: {})
    asyncio.run(ha_setup.integrations(ha, argparse.Namespace(mac_ip=MAC_IP)))
    return dotenv_values(env_path)


def test_a_rerun_keeps_the_recorded_pair_and_removes_the_duplicates(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    ha = RecordingHomeAssistant(THREE_RUNS_ENTRIES, THREE_RUNS_REGISTRY)
    saved = {"HA_WYOMING_WHISPER_ENTRY": "speech-3", "HA_WYOMING_KOKORO_ENTRY": "voice-3", "HA_WYOMING_HOST": MAC_IP}

    run_integrations(monkeypatch, tmp_path, ha, saved)

    assert ha.created == []
    assert ha.removed == ["speech-1", "speech-2", "voice-1", "voice-2", "piper", "wake"]


def test_a_rerun_with_one_recorded_pair_changes_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    entries = [entry for entry in THREE_RUNS_ENTRIES if entry["entry_id"] in ("speech-3", "voice-3")]
    ha = RecordingHomeAssistant(entries, THREE_RUNS_REGISTRY)
    saved = {"HA_WYOMING_WHISPER_ENTRY": "speech-3", "HA_WYOMING_KOKORO_ENTRY": "voice-3", "HA_WYOMING_HOST": MAC_IP}

    after = run_integrations(monkeypatch, tmp_path, ha, saved)

    assert (ha.created, ha.removed) == ([], [])
    assert (after["HA_WYOMING_WHISPER_ENTRY"], after["HA_WYOMING_KOKORO_ENTRY"]) == ("speech-3", "voice-3")


def test_lost_entry_ids_leave_one_new_pair(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    ha = RecordingHomeAssistant(THREE_RUNS_ENTRIES, THREE_RUNS_REGISTRY)

    after = run_integrations(monkeypatch, tmp_path, ha, {})

    assert ha.removed == ["speech-1", "speech-2", "speech-3", "voice-1", "voice-2", "voice-3", "piper", "wake"]
    assert [(flow["host"], flow["port"]) for flow in ha.created] == [(MAC_IP, 10300), (MAC_IP, ha_setup.WYOMING_SERVICES[ha_setup.VOICE_SERVICE].port)]
    assert (after["HA_WYOMING_WHISPER_ENTRY"], after["HA_WYOMING_HOST"]) == ("new-10300", MAC_IP)


def test_entries_made_for_another_address_are_replaced(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    entries = [entry for entry in THREE_RUNS_ENTRIES if entry["entry_id"] in ("speech-1", "voice-1")]
    ha = RecordingHomeAssistant(entries, THREE_RUNS_REGISTRY)
    saved = {"HA_WYOMING_WHISPER_ENTRY": "speech-1", "HA_WYOMING_KOKORO_ENTRY": "voice-1", "HA_WYOMING_HOST": "192.168.1.162"}

    run_integrations(monkeypatch, tmp_path, ha, saved)

    assert ha.removed == ["speech-1", "voice-1"]
    assert len(ha.created) == 2


def test_the_add_ons_wyoming_entries_go_and_the_mac_s_stay(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """On the Studio, 2026-12-04: Piper and openWakeWord stopped, their entries retrying and looking their names up on Wi-Fi every second."""
    entries = [entry for entry in THREE_RUNS_ENTRIES if entry["entry_id"] in ("piper", "wake", "speech-3", "voice-3")]
    ha = RecordingHomeAssistant(entries, THREE_RUNS_REGISTRY)
    saved = {"HA_WYOMING_WHISPER_ENTRY": "speech-3", "HA_WYOMING_KOKORO_ENTRY": "voice-3", "HA_WYOMING_HOST": MAC_IP}

    run_integrations(monkeypatch, tmp_path, ha, saved)

    assert (ha.created, ha.removed) == ([], ["piper", "wake"])


class AddonHomeAssistant:
    """Answers the Supervisor about each add-on from a fixed table of versions and states, and records every call that changes one."""

    def __init__(self, installed: dict[str, str]) -> None:
        self.installed = installed  # slug -> state, for the add-ons already installed
        self.changes: list[tuple[str, object]] = []

    async def supervisor(self, method: str, endpoint: str, data: dict[str, object] | None = None) -> dict[str, object]:
        slug = endpoint.split("/")[2]
        if method == "get":
            state = self.installed.get(slug)
            return {"version": "1.0" if state else None, "state": state or "unknown", "options": {}}
        self.changes.append((endpoint, data))
        return {}


def test_openwakeword_is_left_stopped_at_boot_and_piper_is_uninstalled() -> None:
    ha = AddonHomeAssistant({"core_openwakeword": "stopped", "core_piper": "stopped"})

    asyncio.run(ha_setup.leave_addon_stopped(ha, "core_openwakeword"))
    asyncio.run(ha_setup.uninstall_addon(ha, "core_piper"))

    assert ha.changes == [("/addons/core_openwakeword/options", {"boot": "manual"}), ("/addons/core_piper/uninstall", None)]


def test_an_add_on_already_gone_is_not_uninstalled_again() -> None:
    ha = AddonHomeAssistant({})

    asyncio.run(ha_setup.uninstall_addon(ha, "core_piper"))

    assert ha.changes == []


def test_piper_is_no_longer_installed_and_openwakeword_is_installed_but_never_started() -> None:
    assert "core_piper" not in ha_setup.ADDONS and "core_piper" in ha_setup.RETIRED_ADDONS
    assert set(ha_setup.ADDONS_LEFT_STOPPED) <= set(ha_setup.ADDONS)


class MusicHomeAssistant:
    """Answers the music step's registry read and records each automation it writes, each exposure it changes, and each entity it hides or shows."""

    def __init__(self, registry: list[dict[str, str | None]]) -> None:
        self.registry = registry
        self.written: dict[str, dict[str, object]] = {}
        self.exposed: list[tuple[list[str], bool]] = []
        self.hidden_by: dict[str, str | None] = {}

    async def ws(self, message: dict[str, object]) -> object:
        if message["type"] == "config/entity_registry/list":
            return self.registry
        if message["type"] == "config/entity_registry/update":
            self.hidden_by[message["entity_id"]] = message["hidden_by"]
            return None
        self.exposed.append((message["entity_ids"], message["should_expose"]))
        return None

    async def post(self, path: str, payload: dict[str, object]) -> dict[str, str]:
        self.written[path] = payload
        return {"result": "ok"}


# config/music.toml names the Music Assistant player; Music Assistant also keeps one for the puck and one for a laptop it once saw.
MUSIC_REGISTRY = [
    {"entity_id": "media_player.sonos_living_room", "platform": "sonos"},
    {"entity_id": "media_player.living_room_music", "platform": "music_assistant"},
    {"entity_id": "media_player.home_assistant_voice_puck", "platform": "music_assistant"},
    {"entity_id": "media_player.someones_macbook", "platform": "music_assistant", "hidden_by": "user"},
    {"entity_id": "assist_satellite.puck", "platform": "esphome"},
]


def test_the_music_step_writes_its_three_automations_and_exposes_only_the_sonos_music_assistant_player() -> None:
    ha = MusicHomeAssistant(MUSIC_REGISTRY)

    asyncio.run(ha_setup.music(ha, argparse.Namespace()))

    assert sorted(ha.written) == [
        "/api/config/automation/config/music_ducking",
        "/api/config/automation/config/music_latest_episode",
        "/api/config/automation/config/music_shuffle",
    ]
    assert ha.exposed == [
        (["media_player.living_room_music"], True),
        (["media_player.sonos_living_room", "media_player.home_assistant_voice_puck", "media_player.someones_macbook"], False),
    ]


def test_the_music_step_hides_the_other_music_assistant_players_once() -> None:
    ha = MusicHomeAssistant(MUSIC_REGISTRY)

    asyncio.run(ha_setup.music(ha, argparse.Namespace()))

    assert ha.hidden_by == {"media_player.home_assistant_voice_puck": "user"}


def test_the_music_step_shows_the_sonos_music_assistant_player_an_earlier_run_hid() -> None:
    registry = [{**entry, "hidden_by": "user"} if entry["entity_id"] == "media_player.living_room_music" else entry for entry in MUSIC_REGISTRY]
    ha = MusicHomeAssistant(registry)

    asyncio.run(ha_setup.music(ha, argparse.Namespace()))

    assert ha.hidden_by["media_player.living_room_music"] is None


def test_the_music_step_writes_nothing_before_music_assistant_is_set_up(capsys: pytest.CaptureFixture[str]) -> None:
    ha = MusicHomeAssistant([entry for entry in MUSIC_REGISTRY if entry["platform"] != "music_assistant"])

    asyncio.run(ha_setup.music(ha, argparse.Namespace()))

    assert ha.written == {}
    assert ha.exposed == []
    assert "music: skipped" in capsys.readouterr().out
