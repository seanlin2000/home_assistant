"""Bring a fresh Home Assistant OS instance to the state the design describes, without touching the UI.

Steps (each is skipped when already done, so the script can be re-run):
  1. onboarding: create the owner account, finish the onboarding wizard, mint a long-lived token (saved to .env as HA_TOKEN)
  2. add-ons: Samba (for deploys), Music Assistant, ESPHome (for the puck), and openWakeWord installed but left stopped (a server-side wake word
     kept for later); Piper is uninstalled
  3. integrations: Wyoming entries for this Mac's speech to text (Qwen3-ASR) and voice (OmniVoice or Kokoro, config/voice.toml), replacing ones that
     point at another Mac; remove the Wyoming entries add-ons made, confirm the other discovered add-ons, and point studio_assistant at the harness
  4. pipeline: an Assist pipeline "Jarvis" using the entities of those two entries and studio_assistant, set as preferred; the voice is OmniVoice's
     JARVIS or Kokoro's Fable, after config/voice.toml's engine
  5. weather: copy the home location, time zone, and units into .env for the weather_forecast tool, and hide every weather entity from Assist so
     Home Assistant's built-in weather intent finds nothing to answer with and every weather question reaches studio_assistant
  6. music: the automations that duck the Sonos while Jarvis listens or speaks, play a podcast's latest episode, and shuffle a playlist, and
     Assist sees only the Music Assistant player for the Sonos (design doc v2/07); skipped, with the reason, until Music Assistant and the Sonos are
     set up

    uv run python scripts/ha_setup.py --host 192.168.1.60          # first run
    uv run python scripts/ha_setup.py --host 192.168.1.60 --only pipeline
    uv run python scripts/ha_setup.py --host 192.168.1.60 --only pipeline --tts kokoro --tts-voice bm_george   # another Kokoro voice
    uv run python scripts/ha_setup.py --host 192.168.1.60 --only weather   # then scripts/services.sh install, so the tool server sees the coordinates
    uv run python scripts/ha_setup.py --host 192.168.1.60 --only music

Credentials: HA_ADMIN_USER / HA_ADMIN_PASSWORD / HA_SAMBA_PASSWORD are read from .env and generated if missing. Everything lives on the LAN.
"""

import argparse
import asyncio
import json
import os
import secrets
import sys
import time
from pathlib import Path
from typing import Any, NamedTuple

from dotenv import dotenv_values, load_dotenv

from assistant_service.settings import load_harness_config
from music.automations import ducking_automation, latest_episode_automation, shuffle_automation
from music.entities import MusicEntities, music_entities, other_music_assistant_players
from music.settings import load_music_settings
from ops.ha_client import HomeAssistant, entity_id, entity_of_config_entry, wait_for_api
from serving.settings import read_api_key
from utils.network_utils import read_network_identity
from voice_server.settings import load_voice_settings

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))  # scripts/ is not a package; make `ops` importable when run as a file
ENV_PATH = PROJECT / ".env"
# The address the Wyoming entries were made with. A Mac with another address (a move, a new reservation) gets new entries rather than a dead one.
WYOMING_HOST_KEY = "HA_WYOMING_HOST"
STEPS = ("onboarding", "addons", "integrations", "pipeline", "weather", "music")
ADDONS = {
    "core_samba": {"options": None},  # options are filled in at runtime with the generated password
    "d5369777_music_assistant": {"options": {"log_level": "info"}},
    "5c53de3b_esphome": {"options": None},
    "core_openwakeword": {"options": {"threshold": 0.5, "trigger_level": 1}},
}
# Installed and configured, but not started and not started at boot. A stopped Wyoming add-on leaves Home Assistant retrying its entry, and every
# retry looks the add-on's name up on the home network (LLMNR), multicast that Wi-Fi echoes back into the VM's bridge (ops/wifi_bridge.py), so the
# integrations step removes the entry too. The puck hears the wake word itself; openWakeWord is kept for a server-side wake word later.
ADDONS_LEFT_STOPPED = ("core_openwakeword",)
# Uninstalled: Piper was the alternative voice, and the Mac's voice port (OmniVoice or Kokoro) replaced it.
RETIRED_ADDONS = ("core_piper",)
# The "whisper" key names the entry for the speech-to-text port (Qwen3-ASR answers there now) and the "kokoro" key the entry for the voice's port,
# whichever engine (OmniVoice or Kokoro, config/voice.toml) answers there; the keys stay so the entry ids recorded under HA_WYOMING_WHISPER_ENTRY and
# HA_WYOMING_KOKORO_ENTRY keep matching.
SPEECH_SERVICE = "whisper"
VOICE_SERVICE = "kokoro"


class WyomingService(NamedTuple):
    label: str  # how this script's output names it; Home Assistant titles the entry after the name the server advertises (qwen3-asr, omnivoice)
    port: int
    entity_domain: str  # the kind of entity its entry makes, which tells the Mac's speech entry from its voice entry when titles say nothing


WYOMING_SERVICES = {
    SPEECH_SERVICE: WyomingService("Speech to text on the Mac", 10300, "stt"),
    VOICE_SERVICE: WyomingService("The voice on the Mac", load_voice_settings().voice.port, "tts"),
}
PIPELINE_NAME = "Jarvis"
# The language and voice each text-to-speech engine is given when none is named. Every engine advertises region codes (en_US, en_GB); a bare "en" is
# rejected at run time with tts-not-supported. JARVIS and Kokoro's Fable are British voices, so they need en_GB. Both answer on the Mac's voice port,
# so the pipeline's voice entity is that port's Wyoming entry whichever of them config/voice.toml runs.
TTS_DEFAULTS = {"omnivoice": ("en_GB", "jarvis"), "kokoro": ("en_GB", "bm_fable")}


def env_value(name: str, generate: bool = False) -> str:
    values = dotenv_values(ENV_PATH)
    if values.get(name):
        return str(values[name])
    if not generate:
        raise SystemExit(f"{name} missing from .env")
    value = secrets.token_urlsafe(18)
    save_env(name, value)
    return value


def save_env(name: str, value: str) -> None:
    lines = ENV_PATH.read_text().splitlines() if ENV_PATH.exists() else []
    lines = [line for line in lines if not line.startswith(f"{name}=")]
    lines.append(f"{name}={value}")
    ENV_PATH.write_text("\n".join(lines) + "\n")
    ENV_PATH.chmod(0o600)


# ---------------------------------------------------------------- step 1: onboarding


async def onboarding(ha: HomeAssistant, args: argparse.Namespace) -> None:
    existing = dotenv_values(ENV_PATH).get("HA_TOKEN")
    if existing:
        ha.token = existing
        print("onboarding: already done (HA_TOKEN present)")
        return
    steps = await ha.get("/api/onboarding")
    pending = {step["step"] for step in steps if not step["done"]}
    client_id = f"{ha.base}/"
    username = env_value("HA_ADMIN_USER", generate=False) if dotenv_values(ENV_PATH).get("HA_ADMIN_USER") else "sean"
    save_env("HA_ADMIN_USER", username)
    password = env_value("HA_ADMIN_PASSWORD", generate=True)
    if "user" in pending:
        result = await ha.post("/api/onboarding/users", {"client_id": client_id, "name": "Sean", "username": username, "password": password, "language": "en"})
        access = await exchange_code(ha, client_id, result["auth_code"])
    else:
        access = await password_login(ha, client_id, username, password)
    ha.token = access
    if "core_config" in pending:
        await ha.post("/api/onboarding/core_config", {})
    if "analytics" in pending:
        await ha.post("/api/onboarding/analytics", {})
    if "integration" in pending:
        await ha.post("/api/onboarding/integration", {"client_id": client_id, "redirect_uri": f"{client_id}?auth_callback=1"})
    await ha.ws(
        {
            "type": "config/core/update",
            "location_name": "Studio",
            "time_zone": args.time_zone,
            "unit_system": "us_customary",
            "currency": "USD",
            "country": "US",
            "language": "en",
            "latitude": args.latitude,
            "longitude": args.longitude,
        }
    )
    token = await ha.ws({"type": "auth/long_lived_access_token", "client_name": "studio_assistant tooling", "lifespan": 3650})
    save_env("HA_TOKEN", token)
    save_env("HA_HOST", ha.host)
    ha.token = token
    print(f"onboarding: owner '{username}' created, long-lived token saved to .env")


async def exchange_code(ha: HomeAssistant, client_id: str, code: str) -> str:
    response = await ha.http.post("/auth/token", data={"grant_type": "authorization_code", "code": code, "client_id": client_id})
    response.raise_for_status()
    return response.json()["access_token"]


async def password_login(ha: HomeAssistant, client_id: str, username: str, password: str) -> str:
    flow = (await ha.http.post("/auth/login_flow", json={"client_id": client_id, "handler": ["homeassistant", None], "redirect_uri": client_id})).json()
    result = (await ha.http.post(f"/auth/login_flow/{flow['flow_id']}", json={"client_id": client_id, "username": username, "password": password})).json()
    return await exchange_code(ha, client_id, result["result"])


# ---------------------------------------------------------------- step 2: add-ons


async def addons(ha: HomeAssistant, args: argparse.Namespace) -> None:
    await ha.supervisor("post", "/store/reload")
    samba_password = env_value("HA_SAMBA_PASSWORD", generate=True)
    save_env("HA_SAMBA_USER", "homeassistant")
    ADDONS["core_samba"]["options"] = {
        "workgroup": "WORKGROUP",
        "username": "homeassistant",
        "password": samba_password,
        "allow_hosts": ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "fe80::/10"],
        "compatibility_mode": False,
        "veto_files": ["._*", ".DS_Store", "Thumbs.db", "icon?", ".Trashes"],
        "local_master": True,
        "enabled_shares": ["addons", "backup", "config", "media", "share", "ssl"],
    }
    for slug, spec in ADDONS.items():
        await install_addon(ha, slug, spec["options"])
        if slug in ADDONS_LEFT_STOPPED:
            await leave_addon_stopped(ha, slug)
        else:
            await keep_addon_running(ha, slug)
    for slug in RETIRED_ADDONS:
        await uninstall_addon(ha, slug)


async def install_addon(ha: HomeAssistant, slug: str, options: dict[str, Any] | None) -> None:
    info = await ha.supervisor("get", f"/addons/{slug}/info")
    if info["version"] is None:
        print(f"addons: installing {slug} ...")
        try:
            await ha.supervisor("post", f"/store/addons/{slug}/install")
        except RuntimeError as error:
            # The websocket proxy gives up before a long image pull finishes and reports an empty unknown_error while the Supervisor carries on.
            print(f"addons: install call for {slug} returned {error}; waiting for the Supervisor to finish")
        info = await wait_for_addon(ha, slug)
    else:
        print(f"addons: {slug} already installed ({info['version']})")
    if options is not None:
        # Merge over the add-on's own defaults: add-ons add required options over time (Samba gained network_discovery) and a partial payload is rejected.
        current = (await ha.supervisor("get", f"/addons/{slug}/info")).get("options") or {}
        await ha.supervisor("post", f"/addons/{slug}/options", {"options": {**current, **options}})


async def keep_addon_running(ha: HomeAssistant, slug: str) -> None:
    info = await ha.supervisor("get", f"/addons/{slug}/info")
    if info["state"] != "started":
        try:
            await ha.supervisor("post", f"/addons/{slug}/start")
        except RuntimeError as error:
            print(f"addons: start call for {slug} returned {error}; waiting for it to come up")
        await wait_for_addon(ha, slug, state="started")
    await ha.supervisor("post", f"/addons/{slug}/options", {"boot": "auto", "watchdog": True})


async def leave_addon_stopped(ha: HomeAssistant, slug: str) -> None:
    """Boot set to manual, so it stays stopped after the VM restarts; one already running, started by hand, is left running."""
    await ha.supervisor("post", f"/addons/{slug}/options", {"boot": "manual"})
    print(f"addons: {slug} installed and left stopped")


async def uninstall_addon(ha: HomeAssistant, slug: str) -> None:
    info = await ha.supervisor("get", f"/addons/{slug}/info")
    if info["version"] is None:
        return
    await ha.supervisor("post", f"/addons/{slug}/uninstall")
    print(f"addons: uninstalled {slug}")


async def wait_for_addon(ha: HomeAssistant, slug: str, timeout_seconds: int = 900, state: str | None = None) -> dict[str, Any]:
    """Poll until the add-on is installed (version set) and, if asked, in the given state."""
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        info = await ha.supervisor("get", f"/addons/{slug}/info")
        if info["version"] is not None and (state is None or info["state"] == state):
            return info
        await asyncio.sleep(10)
    raise SystemExit(f"add-on {slug} did not reach {state or 'installed'} within {timeout_seconds}s")


# ---------------------------------------------------------------- step 3: integrations


async def integrations(ha: HomeAssistant, args: argparse.Namespace) -> None:
    if not args.mac_ip:
        raise SystemExit("could not read this Mac's LAN address; pass --mac-ip")
    entries = await ha.get("/api/config/config_entries/entry")
    registry = await ha.ws({"type": "config/entity_registry/list"})
    saved = dotenv_values(ENV_PATH)
    for key, service in WYOMING_SERVICES.items():
        env_key = wyoming_entry_env_key(key)
        kept_id = saved.get(env_key) if wyoming_entry_is_current(entries, saved, env_key, args.mac_ip) else None
        for extra_id in mac_wyoming_entry_ids(entries, registry, service.entity_domain):
            await remove_extra_wyoming_entry(ha, extra_id, kept_id)
        if kept_id:
            print(f"integrations: wyoming {key} present ({kept_id})")
            continue
        created = await run_flow(ha, "wyoming", {"host": args.mac_ip, "port": service.port}, service.label)
        save_env(env_key, created["result"]["entry_id"])
    save_env(WYOMING_HOST_KEY, args.mac_ip)
    for addon_entry_id in addon_wyoming_entry_ids(entries):
        await ha.delete(f"/api/config/config_entries/entry/{addon_entry_id}")
        print(f"integrations: removed the wyoming entry {addon_entry_id}, made by an add-on the pipeline does not use")
    await confirm_discovered_flows(ha)
    await point_studio_assistant_at_harness(ha, entries, harness_settings(args.mac_ip))


def wyoming_entry_env_key(service: str) -> str:
    """The .env key that records the id of the Wyoming entry made for one of WYOMING_SERVICES."""
    return f"HA_WYOMING_{service.upper()}_ENTRY"


def wyoming_entry_is_current(entries: list[dict[str, Any]], saved: dict[str, str | None], env_key: str, mac_ip: str) -> bool:
    """The Wyoming flow titles the entry after the remote service name and the entry listing hides host and port, so the rerun check is the entry id
    recorded when it was made, together with the address it was made for."""
    recorded_id = saved.get(env_key)
    return any(entry["entry_id"] == recorded_id for entry in entries) and saved.get(WYOMING_HOST_KEY) == mac_ip


def mac_wyoming_entry_ids(entries: list[dict[str, Any]], registry: list[dict[str, Any]], entity_domain: str) -> list[str]:
    """The Wyoming entries this script's flow made (source "user"; Piper's and openWakeWord's come from their add-ons) whose entities are of one
    kind. The Mac is the only speech-to-text and voice server set up this way, so each kind should have one entry: any other is a duplicate an earlier
    run left behind or an entry for another Mac's address. The listing hides host and port, so the kind of entity is what tells them apart."""
    made_by_flow = {entry["entry_id"] for entry in entries if entry["domain"] == "wyoming" and entry["source"] == "user"}
    owners = {item["config_entry_id"] for item in registry if item["entity_id"].startswith(f"{entity_domain}.")}
    return sorted(made_by_flow & owners)


def addon_wyoming_entry_ids(entries: list[dict[str, Any]]) -> list[str]:
    """The Wyoming entries add-ons made (Piper's, openWakeWord's), which the pipeline does not use and which retry while their add-on is stopped."""
    return sorted(entry["entry_id"] for entry in entries if entry["domain"] == "wyoming" and entry["source"] == "hassio")


async def remove_extra_wyoming_entry(ha: HomeAssistant, entry_id: str, kept_id: str | None) -> None:
    if entry_id == kept_id:
        return
    await ha.delete(f"/api/config/config_entries/entry/{entry_id}")
    print(f"integrations: removed the wyoming entry {entry_id}, a duplicate or one for another address")


def harness_settings(mac_ip: str) -> dict[str, str]:
    """The harness's address on the Mac and the key it requires, read from the key file services.sh created there."""
    service = load_harness_config().service
    return {"harness_url": f"http://{mac_ip}:{service.port}", "harness_api_key": read_api_key(service.api_key_path)}


async def point_studio_assistant_at_harness(ha: HomeAssistant, entries: list[dict[str, Any]], settings: dict[str, str]) -> None:
    """A new entry is created with the harness settings. An entry from v1 keeps its data and gets them as options instead, which the component
    reads over its data, so redeploying the v1 component still finds the Ollama settings it needs."""
    existing = [entry for entry in entries if entry["domain"] == "studio_assistant"]
    if not existing:
        await run_flow(ha, "studio_assistant", settings, "Studio Assistant")
        return
    flow = await ha.post("/api/config/config_entries/options/flow", {"handler": existing[0]["entry_id"]})
    result = await ha.post(f"/api/config/config_entries/options/flow/{flow['flow_id']}", settings)
    print(f"integrations: studio_assistant pointed at {settings['harness_url']} -> {result.get('type')}")


async def run_flow(ha: HomeAssistant, handler: str, user_input: dict[str, Any], label: str) -> dict[str, Any]:
    flow = await ha.post("/api/config/config_entries/flow", {"handler": handler})
    result = await ha.post(f"/api/config/config_entries/flow/{flow['flow_id']}", user_input)
    if result.get("type") != "create_entry":
        raise RuntimeError(f"{handler} flow did not create an entry: {json.dumps(result)[:400]}")
    print(f"integrations: added {label}")
    return result


async def confirm_discovered_flows(ha: HomeAssistant) -> None:
    """Add-ons such as Music Assistant announce themselves; their flows only need a confirmation click. A Wyoming add-on's is left unconfirmed, since
    the integrations step removes the entries those make."""
    # Flows in progress are only listed over the websocket; REST answers 405 to GET on the flow collection.
    for flow in await ha.ws({"type": "config_entries/flow/progress"}):
        if flow.get("context", {}).get("source") != "hassio" or flow["handler"] == "wyoming":
            continue
        result = await ha.post(f"/api/config/config_entries/flow/{flow['flow_id']}", {})
        print(f"integrations: confirmed discovered {flow['handler']} -> {result.get('type')}")


# ---------------------------------------------------------------- step 4: pipeline


async def pipeline(ha: HomeAssistant, args: argparse.Namespace) -> None:
    pipelines = await ha.ws({"type": "assist_pipeline/pipeline/list"})
    existing = next((item for item in pipelines["pipelines"] if item["name"] == PIPELINE_NAME), None)
    registry = await ha.ws({"type": "config/entity_registry/list"})
    # Read now, not at start-up: the integrations step of this same run may have just recorded new entries.
    saved = dotenv_values(ENV_PATH)
    stt = entity_of_config_entry(registry, "stt", saved.get(wyoming_entry_env_key(SPEECH_SERVICE)))
    tts = entity_of_config_entry(registry, "tts", saved.get(wyoming_entry_env_key(VOICE_SERVICE)))
    agent = entity_id(registry, "conversation", "studio_assistant", "")
    payload = pipeline_payload(stt, agent, TextToSpeech(tts, args.tts_language, args.tts_voice))
    if existing:
        await ha.ws({"type": "assist_pipeline/pipeline/update", "pipeline_id": existing["id"], **payload})
        pipeline_id = existing["id"]
    else:
        created = await ha.ws({"type": "assist_pipeline/pipeline/create", **payload})
        pipeline_id = created["id"]
    await ha.ws({"type": "assist_pipeline/pipeline/set_preferred", "pipeline_id": pipeline_id})
    print(f"pipeline: '{PIPELINE_NAME}' uses {stt} -> {agent} -> {tts} ({args.tts_language}, voice {args.tts_voice or 'the engine default'}) (preferred)")


class TextToSpeech(NamedTuple):
    entity: str
    language: str
    voice: str | None


def pipeline_payload(stt: str, agent: str, tts: TextToSpeech) -> dict[str, Any]:
    return {
        "name": PIPELINE_NAME,
        "language": "en",
        "conversation_engine": agent,
        "conversation_language": "en",
        "stt_engine": stt,
        "stt_language": "en",
        "tts_engine": tts.entity,
        "tts_language": tts.language,
        "tts_voice": tts.voice,
        "wake_word_entity": None,
        "wake_word_id": None,
        "prefer_local_intents": True,
    }


# ---------------------------------------------------------------- step 5: weather


async def weather(ha: HomeAssistant, args: argparse.Namespace) -> None:
    await save_home_location(ha)
    await hide_weather_entities_from_assist(ha)


async def save_home_location(ha: HomeAssistant) -> None:
    """The weather_forecast tool reads WEATHER_* from .env (through the tool server's launchd agent); copying them from Home Assistant means the
    coordinates are typed once, in Home Assistant, and never in this repository."""
    config = await ha.get("/api/config")
    units = "imperial" if config["unit_system"]["temperature"] == "°F" else "metric"
    for name, value in (("WEATHER_LATITUDE", config["latitude"]), ("WEATHER_LONGITUDE", config["longitude"]), ("WEATHER_TIMEZONE", config["time_zone"]), ("WEATHER_UNITS", units)):
        save_env(name, str(value))
    print(f"weather: home location, time zone {config['time_zone']}, and {units} units saved to .env; run scripts/services.sh install to pass them to the tool server")


async def hide_weather_entities_from_assist(ha: HomeAssistant) -> None:
    """Home Assistant's built-in weather intent answers "what's the weather" from an exposed weather entity, and only with its current state. With no
    weather entity exposed the intent fails to match a target, the pipeline hands the text to studio_assistant, and weather_forecast answers every
    weather question, streamed like any other answer. The Met.no entity itself stays for dashboards. Rerun after adding another weather integration."""
    weather_ids = sorted(state["entity_id"] for state in await ha.get("/api/states") if state["entity_id"].startswith("weather."))
    if not weather_ids:
        print("weather: no weather entities to hide from Assist")
        return
    await ha.ws({"type": "homeassistant/expose_entity", "assistants": ["conversation"], "entity_ids": weather_ids, "should_expose": False})
    print(f"weather: {', '.join(weather_ids)} hidden from Assist, so weather questions reach studio_assistant")


# ---------------------------------------------------------------- step 6: music


async def music(ha: HomeAssistant, args: argparse.Namespace) -> None:
    registry = await ha.ws({"type": "config/entity_registry/list"})
    entities = music_entities_or_none(registry)
    if entities is None:
        return
    settings = load_music_settings()
    for automation in (ducking_automation(entities, settings.ducking), latest_episode_automation(entities), shuffle_automation(entities)):
        await ha.post(f"/api/config/automation/config/{automation['id']}", automation)
        print(f"music: automation {automation['id']} written ({automation['alias']})")
    other_players = other_music_assistant_players(registry, entities.player)
    await show_only_the_music_assistant_player_to_assist(ha, entities, other_players)
    await hide_the_other_music_assistant_players(ha, registry, entities.player, other_players)


def music_entities_or_none(registry: list[dict[str, Any]]) -> MusicEntities | None:
    try:
        return music_entities(load_music_settings().home_assistant, registry)
    except LookupError as error:
        print(f"music: skipped, {error}. Set up the Sonos and Music Assistant first (design doc v2/07 §3.2).")
        return None


async def show_only_the_music_assistant_player_to_assist(ha: HomeAssistant, entities: MusicEntities, other_players: list[str]) -> None:
    """Both integrations make a player for the one speaker, and Music Assistant one more for the puck's own speaker in the same area. With only the
    Sonos's Music Assistant player exposed, "play X" never has two players to choose from; ducking reaches the Sonos integration's player through
    its automation, which does not need Assist."""
    await ha.ws({"type": "homeassistant/expose_entity", "assistants": ["conversation"], "entity_ids": [entities.player], "should_expose": True})
    hidden_from_assist = [entities.speaker, *other_players]
    await ha.ws({"type": "homeassistant/expose_entity", "assistants": ["conversation"], "entity_ids": hidden_from_assist, "should_expose": False})
    print(f"music: Assist sees {entities.player}; {entities.speaker} and {len(other_players)} other Music Assistant players are hidden from it")


async def hide_the_other_music_assistant_players(ha: HomeAssistant, registry: list[dict[str, Any]], player: str, other_players: list[str]) -> None:
    """Hidden entities still work; they only leave Home Assistant's lists and dashboards. The step hides each one once, and shows the Sonos's
    player again should an earlier config have hidden it."""
    hidden_by = {entry["entity_id"]: entry.get("hidden_by") for entry in registry}
    for entity in [entity for entity in other_players if hidden_by.get(entity) is None]:
        await ha.ws({"type": "config/entity_registry/update", "entity_id": entity, "hidden_by": "user"})
    if hidden_by.get(player) == "user":
        await ha.ws({"type": "config/entity_registry/update", "entity_id": player, "hidden_by": None})
    print(f"music: {len(other_players)} other Music Assistant players are hidden from Home Assistant's lists; {player} is shown")


# ---------------------------------------------------------------- main


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Configure Home Assistant for the studio assistant.")
    parser.add_argument("--host", default=os.environ.get("HA_HOST"), help="Home Assistant address (VM IP or homeassistant.local)")
    parser.add_argument(
        "--mac-ip",
        default=os.environ.get("MAC_LAN_IP") or read_network_identity("address"),
        help="LAN address of the Mac where speech to text, the voice, and the harness listen (default: this Mac's, from scripts/network_identity.sh)",
    )
    parser.add_argument(
        "--tts",
        default=load_voice_settings().voice.engine,
        choices=sorted(TTS_DEFAULTS),
        help="the engine whose defaults the pipeline's voice takes; omnivoice and kokoro both mean the Mac's voice port (default: config/voice.toml's engine)",
    )
    parser.add_argument("--tts-voice", help="the voice the pipeline asks for (default: jarvis for OmniVoice, bm_fable for Kokoro)")
    parser.add_argument("--tts-language", help="the text-to-speech language, a region code such as en_US (default: en_GB for OmniVoice and Kokoro)")
    parser.add_argument("--only", action="append", choices=STEPS, help="run only these steps")
    parser.add_argument("--latitude", type=float, default=40.7484)
    parser.add_argument("--longitude", type=float, default=-73.9857)
    parser.add_argument("--time-zone", default="America/New_York")
    args = parser.parse_args()
    default_language, default_voice = TTS_DEFAULTS[args.tts]
    args.tts_language = args.tts_language or default_language
    args.tts_voice = args.tts_voice or default_voice
    return args


async def main_async() -> None:
    load_dotenv(ENV_PATH)
    args = parse_args()
    if not args.host:
        raise SystemExit("pass --host or set HA_HOST in .env")
    saved = dotenv_values(ENV_PATH)
    ha = HomeAssistant(args.host, saved.get("HA_TOKEN"), saved.get("HA_BASE"))
    await wait_for_api(ha)
    save_env("HA_BASE", ha.base)
    print(f"Home Assistant API at {ha.base}")
    for name, step in (("onboarding", onboarding), ("addons", addons), ("integrations", integrations), ("pipeline", pipeline), ("weather", weather), ("music", music)):
        if args.only and name not in args.only:
            continue
        await step(ha, args)
    await ha.close()


def main() -> None:
    asyncio.run(main_async())


if __name__ == "__main__":
    sys.exit(main())
