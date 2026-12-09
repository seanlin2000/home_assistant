import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from assistant_service.exchange_log import ExchangeLog, TraceLog
from dashboard.app import build_app
from dashboard.exchange_views import ExchangeStore
from dashboard.music_views import MusicAccess, write_shortcuts_if_changed
from music.automations import shortcuts_automation
from music.music_assistant import MusicAssistant
from music.settings import load_music_settings
from music.store import MusicShortcuts, Shortcut, shortcut_store
from ops.pipeline_runs import PipelineRunLog

SAME_SITE = {"origin": "http://mac.lan:8775"}
PLAYER = "media_player.living_room_music"  # the player config/music.toml names
REGISTRY = [
    {"entity_id": "media_player.living_room", "platform": "sonos"},
    {"entity_id": PLAYER, "platform": "music_assistant"},
    {"entity_id": "assist_satellite.puck", "platform": "esphome"},
]
TRACK = "spotify--uq5N3SwD://track/6rqhFgbbKwnb9MLmUQDhG6"
PODCAST = "spotify--uq5N3SwD://podcast/3IM0lmZxpFAY7CwMuv9H4g"
NEW_SHORTCUT = {"phrases": ["play my eill song"], "uri": TRACK, "name": "Pre-Romance", "line": "eill · Pre-Romance", "kind": "Song"}
SEARCH_REPLY = {
    "tracks": [
        {
            "media_type": "track",
            "uri": TRACK,
            "name": "Pre-Romance",
            "image": "https://i.scdn.co/image/abc",
            "artists": [{"name": "eill", "uri": "spotify--uq5N3SwD://artist/1"}],
            "album": {"name": "Pre-Romance", "uri": "spotify--uq5N3SwD://album/2"},
        },
    ],
    "artists": [{"media_type": "artist", "uri": "spotify--uq5N3SwD://artist/1", "name": "eill"}],
}


class FakeHomeAssistant:
    """Answers the calls the Music tab makes, keeps the one automation it writes, and records every action asked for."""

    def __init__(self, automations: dict[str, dict] | None = None, debug_results: dict[str, dict] | None = None, down: bool = False) -> None:
        self.automations = automations if automations is not None else {}
        self.debug_results = debug_results or {}
        self.down = down
        self.posted: list[tuple[str, Any]] = []
        self.closed = 0

    async def get(self, path: str) -> Any:
        self.refuse_when_down()
        if path == "/api/config/config_entries/entry":
            return [{"domain": "sonos", "entry_id": "s1"}, {"domain": "music_assistant", "entry_id": "ma1"}]
        automation_id = path.rsplit("/", 1)[1]
        if automation_id not in self.automations:
            raise httpx.HTTPStatusError("404", request=httpx.Request("GET", path), response=httpx.Response(404))
        return self.automations[automation_id]

    async def post(self, path: str, payload: Any = None) -> Any:
        self.refuse_when_down()
        self.posted.append((path, payload))
        if path.startswith("/api/config/automation/config/"):
            self.automations[path.rsplit("/", 1)[1]] = payload
            return {"result": "ok"}
        if path.startswith("/api/services/music_assistant/search"):
            return {"service_response": SEARCH_REPLY}
        if path.startswith("/api/services/media_player/browse_media"):
            children = [{"media_content_id": "spotify--uq5N3SwD://track/t1", "title": "Pre-Romance", "thumbnail": None}]
            return {"service_response": {PLAYER: {"title": "Pre-Romance", "children": children}}}
        return []

    async def delete(self, path: str) -> Any:
        self.automations.pop(path.rsplit("/", 1)[1], None)

    async def ws(self, message: dict[str, Any]) -> Any:
        self.refuse_when_down()
        if message["type"] == "config/entity_registry/list":
            return REGISTRY
        return {"results": [self.debug_result(sentence) for sentence in message["sentences"]]}

    def debug_result(self, sentence: str) -> dict:
        """A sentence the written shortcuts automation holds matches as a trigger, as Home Assistant's debug command reports it."""
        triggers = self.automations.get("music_shortcuts", {}).get("triggers", [])
        if any(sentence.lower() in [phrase.lower() for phrase in trigger["command"]] for trigger in triggers):
            return {"match": True, "source": "trigger", "sentence_template": sentence.lower()}
        return self.debug_results.get(sentence, {"match": False})

    async def close(self) -> None:
        self.closed += 1

    def refuse_when_down(self) -> None:
        if self.down:
            raise httpx.ConnectError("no route to host")


class FakeMusicAssistant(MusicAssistant):
    def __init__(self) -> None:
        super().__init__("http://ma.lan:8095", "token", httpx.AsyncClient(transport=httpx.MockTransport(self.answer)))
        self.commands: list[dict] = []

    def answer(self, request: httpx.Request) -> httpx.Response:
        self.commands.append(json.loads(request.content))
        episode = {"uri": "spotify--uq5N3SwD://podcast_episode/e1", "name": "Monday", "duration": 1500, "metadata": {"release_date": "2026-12-01T10:00:00+00:00"}}
        return httpx.Response(200, json=[episode, {"uri": "spotify--uq5N3SwD://podcast_episode/e0", "name": "Older", "fully_played": True}])


def access_for(tmp_path: Path, ha: FakeHomeAssistant, music_assistant: FakeMusicAssistant | None = None) -> MusicAccess:
    return MusicAccess(load_music_settings(), lambda: ha, lambda: music_assistant, live_dir=tmp_path / "live", versioned_dir=tmp_path / "git")


def client_for(access: MusicAccess) -> httpx.AsyncClient:
    logs = access.live_dir.parent / "logs"
    store = ExchangeStore(ExchangeLog(logs / "exchanges"), TraceLog(logs / "traces"), PipelineRunLog(logs / "pipeline_runs"))
    app = build_app(store, ["mac.lan:8775"], music=access)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://mac.lan:8775", headers=SAME_SITE)


async def test_an_empty_tab_matches_home_assistant_with_no_shortcuts_automation(tmp_path: Path) -> None:
    async with client_for(access_for(tmp_path, FakeHomeAssistant())) as client:
        view = (await client.get("/api/music")).json()

    assert (view["revision"], view["source"], view["shortcuts"], view["home_assistant"]) == (0, "empty", [], "in sync")
    assert (view["names"], view["names_limit"]) == ([], 100)


async def test_saving_a_shortcut_writes_the_automation_and_a_stale_page_is_refused(tmp_path: Path) -> None:
    ha = FakeHomeAssistant()
    async with client_for(access_for(tmp_path, ha)) as client:
        saved = (await client.put("/api/music/shortcuts", json={"revision": 0, "shortcut": NEW_SHORTCUT})).json()
        stale = await client.put("/api/music/shortcuts", json={"revision": 0, "shortcut": NEW_SHORTCUT | {"phrases": ["play eill"]}})

    assert (saved["revision"], saved["home_assistant"], saved["in_git"]) == (1, "in sync", False)
    assert saved["shortcuts"][0]["id"] == 1
    assert ha.automations["music_shortcuts"] == shortcuts_automation([Shortcut(id=1, **NEW_SHORTCUT)], PLAYER)
    assert stale.status_code == 409


async def test_a_song_saved_without_a_phrase_answers_to_its_title_and_the_page_lists_it(tmp_path: Path) -> None:
    ha = FakeHomeAssistant()
    async with client_for(access_for(tmp_path, ha)) as client:
        saved = (await client.put("/api/music/shortcuts", json={"revision": 0, "shortcut": NEW_SHORTCUT | {"phrases": []}})).json()

    title_phrases = ["play the song Pre-Romance", 'play the song "Pre-Romance"', "play the song 'Pre-Romance'"]
    assert (saved["revision"], saved["title_phrases"]) == (1, {"1": title_phrases})
    assert ha.automations["music_shortcuts"]["triggers"][0]["command"] == title_phrases


async def test_editing_keeps_the_id_and_deleting_the_last_shortcut_deletes_the_automation(tmp_path: Path) -> None:
    ha = FakeHomeAssistant()
    async with client_for(access_for(tmp_path, ha)) as client:
        await client.put("/api/music/shortcuts", json={"revision": 0, "shortcut": NEW_SHORTCUT})
        edited = (await client.put("/api/music/shortcuts", json={"revision": 1, "replaces": 1, "shortcut": NEW_SHORTCUT | {"phrases": ["play eill"]}})).json()
        removed = (await client.request("DELETE", "/api/music/shortcuts", json={"revision": 2, "id": 1})).json()
        gone = await client.request("DELETE", "/api/music/shortcuts", json={"revision": 3, "id": 1})

    assert [(shortcut["id"], shortcut["phrases"]) for shortcut in edited["shortcuts"]] == [(1, ["play eill"])]
    assert (removed["revision"], removed["shortcuts"], removed["home_assistant"]) == (3, [], "in sync")
    assert "music_shortcuts" not in ha.automations
    assert gone.status_code == 404


async def test_a_phrase_another_automation_answers_is_refused_but_its_own_old_phrase_is_not(tmp_path: Path) -> None:
    other = {"match": True, "source": "trigger", "sentence_template": "play the (latest|newest) [episode of] {podcast}"}
    ha = FakeHomeAssistant(debug_results={"play the latest episode of x": other})
    async with client_for(access_for(tmp_path, ha)) as client:
        await client.put("/api/music/shortcuts", json={"revision": 0, "shortcut": NEW_SHORTCUT})
        clash = await client.put("/api/music/shortcuts", json={"revision": 1, "shortcut": NEW_SHORTCUT | {"phrases": ["play the latest episode of x"]}})
        kept = await client.put("/api/music/shortcuts", json={"revision": 1, "replaces": 1, "shortcut": NEW_SHORTCUT | {"name": "Pre-Romance (live)"}})
        repeated = await client.put("/api/music/shortcuts", json={"revision": 2, "shortcut": NEW_SHORTCUT | {"phrases": ["Play my eill song"]}})

    assert clash.status_code == 422 and "another automation" in clash.json()["error"]
    assert kept.status_code == 200
    assert repeated.status_code == 422 and repeated.json()["error"].startswith("“Play my eill song” already plays")


async def test_a_phrase_with_sentence_syntax_never_reaches_home_assistant(tmp_path: Path) -> None:
    ha = FakeHomeAssistant()
    async with client_for(access_for(tmp_path, ha)) as client:
        refused = await client.put("/api/music/shortcuts", json={"revision": 0, "shortcut": NEW_SHORTCUT | {"phrases": ["play {anything}"]}})

    assert refused.status_code == 422
    assert ha.posted == []


async def test_a_save_while_home_assistant_is_down_is_kept_and_written_when_the_dashboard_next_starts(tmp_path: Path) -> None:
    ha = FakeHomeAssistant(down=True)
    access = access_for(tmp_path, ha)
    async with client_for(access) as client:
        saved = (await client.put("/api/music/shortcuts", json={"revision": 0, "shortcut": NEW_SHORTCUT})).json()

    ha.down = False
    await write_shortcuts_if_changed(access)

    assert (saved["revision"], saved["home_assistant"]) == (1, "unreachable")
    assert ha.automations["music_shortcuts"]["triggers"][0]["command"][0] == "play my eill song"


async def test_restoring_a_version_saves_it_as_the_next_revision(tmp_path: Path) -> None:
    async with client_for(access_for(tmp_path, FakeHomeAssistant())) as client:
        await client.put("/api/music/shortcuts", json={"revision": 0, "shortcut": NEW_SHORTCUT})
        await client.request("DELETE", "/api/music/shortcuts", json={"revision": 1, "id": 1})
        restored = (await client.post("/api/music/restore", json={"revision": 2, "version": 1})).json()

    assert (restored["revision"], [shortcut["name"] for shortcut in restored["shortcuts"]]) == (3, ["Pre-Romance"])
    assert [version["changes"] for version in restored["history"]][:2] == [
        ["+ play my eill song → Pre-Romance", "+ play the song Pre-Romance → Pre-Romance"],
        ["− play my eill song → Pre-Romance", "− play the song Pre-Romance → Pre-Romance"],
    ]


async def test_names_are_added_removed_and_capped(tmp_path: Path) -> None:
    access = access_for(tmp_path, FakeHomeAssistant())
    access = MusicAccess(
        access.settings.model_copy(update={"tab": access.settings.tab.model_copy(update={"names_limit": 1})}), access.home_assistant, access.music_assistant, tmp_path / "live", tmp_path / "git"
    )
    async with client_for(access) as client:
        added = (await client.put("/api/music/names", json={"revision": 0, "name": "eill"})).json()
        full = await client.put("/api/music/names", json={"revision": 1, "name": "Yorushika"})
        bad = await client.put("/api/music/names", json={"revision": 1, "name": "a|b"})
        removed = (await client.request("DELETE", "/api/music/names", json={"revision": 1, "name": "EILL"})).json()

    assert (added["names_revision"], added["names"]) == (1, ["eill"])
    assert full.status_code == 422 and "at most 1" in full.json()["error"]
    assert bad.status_code == 422
    assert (removed["names_revision"], removed["names"]) == (2, [])


async def test_search_returns_songs_then_artists_with_their_lines(tmp_path: Path) -> None:
    ha = FakeHomeAssistant()
    async with client_for(access_for(tmp_path, ha)) as client:
        found = (await client.post("/api/music/search", json={"title": "Pre-Romance", "artist": "eill", "kind": "Song"})).json()

    assert [(item["kind"], item["name"], item["line"], item["artist"]) for item in found["items"]] == [
        ("Song", "Pre-Romance", "eill · Pre-Romance", "eill"),
        ("Artist", "eill", "artist", "eill"),
    ]
    assert ha.posted[0][1] == {"config_entry_id": "ma1", "name": "Pre-Romance", "media_type": ["track"], "limit": 5, "artist": "eill"}


async def test_an_album_opens_through_home_assistant_and_a_podcast_through_music_assistant(tmp_path: Path) -> None:
    music_assistant = FakeMusicAssistant()
    async with client_for(access_for(tmp_path, FakeHomeAssistant(), music_assistant)) as client:
        album = (await client.post("/api/music/browse", json={"uri": "spotify--uq5N3SwD://album/2"})).json()
        podcast = (await client.post("/api/music/browse", json={"uri": PODCAST, "search": "monday"})).json()

    assert [song["name"] for song in album["songs"]] == ["Pre-Romance"]
    assert [(episode["name"], episode["released"], episode["minutes"], episode["fully_played"]) for episode in podcast["episodes"]] == [
        ("Monday", "2026-12-01", 25, False),
        ("Older", None, None, True),
    ]
    assert music_assistant.commands[0]["args"] == {"item_id": "3IM0lmZxpFAY7CwMuv9H4g", "provider_instance_id_or_domain": "spotify--uq5N3SwD", "limit": 50, "search": "monday"}


async def test_podcast_episodes_without_a_music_assistant_token_say_what_to_do(tmp_path: Path) -> None:
    async with client_for(access_for(tmp_path, FakeHomeAssistant())) as client:
        refused = await client.post("/api/music/browse", json={"uri": PODCAST})

    assert refused.status_code == 503 and "Keychain" in refused.json()["error"]


async def test_play_sends_the_item_to_the_music_assistant_player(tmp_path: Path) -> None:
    ha = FakeHomeAssistant()
    async with client_for(access_for(tmp_path, ha)) as client:
        await client.post("/api/music/play", json={"uri": PODCAST, "latest_episode": True})
        refused = await client.post("/api/music/play", json={"uri": "https://evil.example/x"})

    assert ha.posted[-1] == ("/api/services/music_assistant/play_media", {"entity_id": PLAYER, "media_id": PODCAST, "start_item": "latest"})
    assert refused.status_code == 422


async def test_try_a_phrase_names_the_shortcut_the_built_in_intent_or_the_model(tmp_path: Path) -> None:
    results = {
        "play my eill song": {"match": True, "source": "trigger", "sentence_template": "play my eill song"},
        "play radiohead": {"match": True, "source": "builtin", "intent": {"name": "HassMediaSearchAndPlay"}, "slots": {"search_query": "radiohead"}},
    }
    store = shortcut_store(tmp_path / "live", tmp_path / "git")
    store.save_snapshot(MusicShortcuts(revision=0, shortcuts=[Shortcut(id=1, **NEW_SHORTCUT)]))
    async with client_for(access_for(tmp_path, FakeHomeAssistant(debug_results=results))) as client:
        checked = (await client.post("/api/music/check", json={"sentences": ["play my eill song", "play radiohead", "what is the weather"]})).json()

    assert [(match["kind"], match["detail"]) for match in checked["matches"]] == [
        ("shortcut", "Plays Pre-Romance (song, eill · Pre-Romance)."),
        ("builtin", "HassMediaSearchAndPlay (search_query: radiohead)"),
        ("none", "No sentence Home Assistant knows: Jarvis's model answers it."),
    ]


@pytest.mark.parametrize("down_route", ["/api/music/search", "/api/music/check"])
async def test_home_assistant_down_is_a_503_with_the_reason(tmp_path: Path, down_route: str) -> None:
    body = {"title": "x", "kind": "Song"} if down_route.endswith("search") else {"sentences": ["play x"]}
    async with client_for(access_for(tmp_path, FakeHomeAssistant(down=True))) as client:
        answer = await client.post(down_route, json=body)

    assert answer.status_code == 503 and "ConnectError" in answer.json()["error"]
