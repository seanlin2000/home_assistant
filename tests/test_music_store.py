import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from music.automations import shortcuts_automation
from music.store import MusicShortcuts, Shortcut, ShortcutDraft, SpeechNames, live_names, name_store, phrase_key, shortcut_store, versioned_json
from speech_server.settings import load_speech_settings
from utils.revisioned_store_utils import HISTORY_VERSIONS_KEPT

PLAYER = "media_player.living_room_music"  # the player config/music.toml names
PRE_ROMANCE = Shortcut(id=1, phrases=["play my eill song", "play pre romance"], uri="spotify--uq5N3SwD://track/6rqhFgbbKwnb9MLmUQDhG6", name="Pre-Romance", line="eill · Pre-Romance", kind="Song")
DAILY = Shortcut(id=2, phrases=["play the daily"], uri="spotify--uq5N3SwD://podcast/3IM0lmZxpFAY7CwMuv9H4g", name="The Daily", line="podcast", kind="Podcast", latest_episode=True)


def draft(**changes: object) -> dict:
    return {"phrases": ["play my eill song"], "uri": "spotify--uq5N3SwD://track/abc", "name": "Pre-Romance", "line": "eill", "kind": "Song"} | changes


@pytest.mark.parametrize("phrase", ["play [my] song", "play (a|b)", "play {anything}", "play <thing>", "play my song.", "x" * 81, "_hidden"])
def test_a_phrase_with_sentence_syntax_or_punctuation_is_refused(phrase: str) -> None:
    with pytest.raises(ValidationError):
        ShortcutDraft.model_validate(draft(phrases=[phrase]))


def test_plain_words_in_any_script_with_apostrophes_and_hyphens_are_accepted_and_spaces_tidied() -> None:
    shortcut = ShortcutDraft.model_validate(draft(phrases=["  play   Sean's  lo-fi ", "播放 周杰伦"]))

    assert shortcut.phrases == ["play Sean's lo-fi", "播放 周杰伦"]


def test_two_phrases_home_assistant_would_hear_as_one_are_refused() -> None:
    with pytest.raises(ValidationError, match="listed twice"):
        ShortcutDraft.model_validate(draft(phrases=["play lo-fi", "Play lo fi"]))
    with pytest.raises(ValidationError, match="already plays Pre-Romance"):
        MusicShortcuts(revision=1, shortcuts=[PRE_ROMANCE, DAILY.model_copy(update={"phrases": ["Play my eill song"]})])


def test_only_a_podcast_plays_its_latest_episode_and_an_address_must_be_music_assistants() -> None:
    with pytest.raises(ValidationError, match="only a podcast"):
        ShortcutDraft.model_validate(draft(latest_episode=True))
    with pytest.raises(ValidationError):
        ShortcutDraft.model_validate(draft(uri="https://open.spotify.com/track/abc"))


def test_names_are_plain_short_and_listed_once() -> None:
    assert SpeechNames(revision=1, names=["eill", "Mr. Children"]).names == ["eill", "Mr. Children"]
    for names in (["eill", "EILL"], ["a{b}"], ["x" * 41]):
        with pytest.raises(ValidationError):
            SpeechNames(revision=1, names=names)


def test_phrase_keys_ignore_case_apostrophes_hyphens_and_spacing() -> None:
    assert phrase_key("Play  Sean’s Lo-Fi") == phrase_key("play seans lo fi") == "play seans lo fi"


def test_each_save_is_a_new_revision_kept_among_the_last_ten_and_git_is_read_only_on_a_new_mac(tmp_path: Path) -> None:
    git_copy = tmp_path / "git" / "shortcuts.json"
    git_copy.parent.mkdir()
    git_copy.write_text(versioned_json(MusicShortcuts(revision=3, shortcuts=[PRE_ROMANCE])))
    store = shortcut_store(tmp_path / "live", tmp_path / "git")

    assert (store.load().revision, store.source_name()) == (3, "git")
    for _ in range(HISTORY_VERSIONS_KEPT + 2):
        saved = store.save_snapshot(MusicShortcuts(revision=0, shortcuts=[PRE_ROMANCE, DAILY]))

    assert (saved.revision, store.load().revision, store.source_name()) == (15, 15, "live")
    assert len(store.history_paths()) == HISTORY_VERSIONS_KEPT
    assert store.read_version(6).shortcuts == [PRE_ROMANCE, DAILY]
    store.live_path.unlink()
    assert (store.load().revision, store.source_name()) == (15, "history")


def test_names_and_shortcuts_keep_separate_files_and_histories(tmp_path: Path) -> None:
    shortcut_store(tmp_path, tmp_path / "git").save_snapshot(MusicShortcuts(revision=0, shortcuts=[PRE_ROMANCE]))
    name_store(tmp_path, tmp_path / "git").save_snapshot(SpeechNames(revision=0, names=["eill"]))

    assert sorted(path.relative_to(tmp_path).parts[:2] for path in tmp_path.rglob("*.json")) == [
        ("history", "names"),
        ("history", "shortcuts"),
        ("names.json",),
        ("shortcuts.json",),
    ]


def test_gits_layout_puts_each_shortcut_and_name_on_its_own_line_and_reads_back() -> None:
    shortcuts = MusicShortcuts(revision=4, shortcuts=[PRE_ROMANCE, DAILY])
    written = versioned_json(shortcuts)

    assert MusicShortcuts.model_validate(json.loads(written)) == shortcuts
    assert len([line for line in written.splitlines() if '"uri"' in line]) == 2
    assert versioned_json(SpeechNames(revision=1, names=[])) == '{\n  "revision": 1,\n  "names": []\n}\n'


def test_the_automation_has_a_trigger_and_a_branch_per_shortcut_named_by_its_id() -> None:
    automation = shortcuts_automation([PRE_ROMANCE, DAILY], PLAYER)

    assert automation["id"] == "music_shortcuts" and automation["mode"] == "restart"
    assert automation["triggers"] == [
        {"trigger": "conversation", "id": "1", "command": ["play my eill song", "play pre romance"]},
        {"trigger": "conversation", "id": "2", "command": ["play the daily"]},
    ]
    daily = automation["actions"][0]["choose"][1]
    assert daily["conditions"] == [{"condition": "trigger", "id": "2"}]
    assert daily["sequence"][0] == {
        "action": "music_assistant.play_media",
        "target": {"entity_id": PLAYER},
        "data": {"media_id": "spotify--uq5N3SwD://podcast/3IM0lmZxpFAY7CwMuv9H4g", "start_item": "latest"},
    }
    assert daily["sequence"][1] == {"set_conversation_response": "Playing the latest The Daily."}


def test_a_title_with_template_characters_is_spoken_back_without_them() -> None:
    tricky = PRE_ROMANCE.model_copy(update={"name": "{{ states('lock.door') }} 100%"})

    reply = shortcuts_automation([tricky], PLAYER)["actions"][0]["choose"][0]["sequence"][1]["set_conversation_response"]

    assert not set("{}%#") & set(reply)


def test_the_speech_recognizer_hears_a_names_save_from_the_next_question_capped_and_keeps_its_list_when_the_file_breaks(tmp_path: Path) -> None:
    names = live_names(2, tmp_path, tmp_path / "git")
    store = name_store(tmp_path, tmp_path / "git")
    names.refresh()
    assert names.built == []

    store.save_snapshot(SpeechNames(revision=0, names=["eill", "YOASOBI", "Fujii Kaze"]))
    names.refresh()
    assert names.built == ["eill", "YOASOBI"]

    store.live_path.write_text("{ not json")
    names.refresh()
    assert names.built == ["eill", "YOASOBI"]


def test_the_recognizer_context_is_the_configured_text_then_the_names() -> None:
    recognizer = load_speech_settings().asr

    assert recognizer.model_copy(update={"context": "Jarvis, Rotom"}).context_with(["eill", "YOASOBI"]) == "Jarvis, Rotom\neill, YOASOBI"
    assert recognizer.model_copy(update={"context": ""}).context_with(["eill"]) == "eill"
    assert recognizer.model_copy(update={"context": ""}).context_with([]) == ""
