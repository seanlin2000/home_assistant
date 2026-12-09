"""The Music tab's two files (design doc v2/07 §3.9): the shortcuts and the names for the speech recognizer, each a revisioned store with a live
copy the dashboard edits, its last ten versions, and a copy in git.

Phrases and names are plain words (§3.10): Home Assistant reads [ ] ( ) | { } < > in a sentence trigger as sentence syntax, so a phrase holding one
could match far more than was typed, and a name holding one could carry anything into the speech recognizer's context text.
"""

import json
import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from utils.revisioned_store_utils import LiveCopy, RevisionedStore, StorePaths

PROJECT_DIR = Path(__file__).resolve().parent.parent
LIVE_DIR = Path.home() / "Library" / "Application Support" / "studio-assistant" / "music"
VERSIONED_DIR = PROJECT_DIR / "config" / "music"
SHORTCUTS_FILE = "shortcuts.json"
NAMES_FILE = "names.json"
# Letters (any script), digits, spaces, apostrophes, hyphens; a name may also hold a full stop ("Mr. Children").
PLAIN_PHRASE = re.compile(r"^[^\W_](?:[^\W_]|['’ -])*$")
PLAIN_NAME = re.compile(r"^[^\W_](?:[^\W_]|['’ .-])*$")
MAX_PHRASE_CHARACTERS = 80
MAX_PHRASES = 10
MAX_NAME_CHARACTERS = 40
# Music Assistant's item address, provider://type/id. The provider is its instance id, mixed case, as Music Assistant 2.10 returns it:
# spotify--uq5N3SwD://track/22FsKMzFscq0bNef77f7vH, or library://album/12.
MUSIC_URI = re.compile(r"^[A-Za-z0-9_-]+://(track|album|playlist|artist|podcast|podcast_episode|audiobook|radio)/[^\s/]+$")
MusicKind = Literal["Song", "Album", "Playlist", "Artist", "Podcast", "Episode"]
# A Spotify title's trailing "(From ONE PIECE)", "[Remastered]", "（第493話〜516話 OP)" or " - 2011 Remaster", which nobody says.
TITLE_ADDITION = re.compile(r"\s*(?:\([^()]*\)|\[[^\[\]]*\]|（[^（）]*[）)]|\s-\s.*)$")
# Marks Home Assistant drops from what the speech recognizer wrote before it matches a sentence; quotation marks it keeps.
DROPPED_MARKS = re.compile(r"[.,!?]")
# The speech recognizer writes a song's title in quotation marks or none: Play the song "Fight Together." A sentence trigger matches only the marks it
# holds, so each song is said three ways.
TITLE_QUOTES = ("", '"', "'")


class ShortcutDraft(BaseModel):
    """A shortcut as the page sends it: its phrases and the item it plays."""

    model_config = ConfigDict(extra="forbid")

    phrases: list[str] = Field(max_length=MAX_PHRASES)  # what the user typed; a song also answers to its title (song_title_phrases)
    uri: str = Field(pattern=MUSIC_URI.pattern)
    name: str = Field(min_length=1, max_length=200)  # from Spotify: shown on the page and spoken back, never put in a template unescaped
    line: str = Field(max_length=200)
    kind: MusicKind
    latest_episode: bool = False  # a podcast played from its newest episode (Music Assistant's start_item "latest")

    @field_validator("phrases")
    @classmethod
    def check_phrases_are_plain_words(cls, phrases: list[str]) -> list[str]:
        cleaned = [" ".join(phrase.split()) for phrase in phrases]
        for phrase in cleaned:
            check_plain(phrase, PLAIN_PHRASE, MAX_PHRASE_CHARACTERS, "phrase")
        repeated = repeated_keys(cleaned)
        if repeated:
            raise ValueError(f"a phrase is listed twice: {repeated[0]}")
        return cleaned

    @model_validator(mode="after")
    def check_only_a_podcast_plays_its_latest_episode(self) -> "ShortcutDraft":
        if self.latest_episode and self.kind != "Podcast":
            raise ValueError("only a podcast can play its latest episode")
        return self

    @model_validator(mode="after")
    def check_something_can_be_said(self) -> "ShortcutDraft":
        if not self.phrases and not song_title_phrases(self):
            raise ValueError("type at least one phrase")
        return self


class Shortcut(ShortcutDraft):
    id: int = Field(ge=1)


class MusicShortcuts(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision: int = Field(ge=0)
    shortcuts: list[Shortcut]

    @model_validator(mode="after")
    def check_each_phrase_belongs_to_one_shortcut(self) -> "MusicShortcuts":
        owners = {}
        for shortcut in self.shortcuts:
            for phrase in shortcut.phrases:
                key = phrase_key(phrase)
                if key in owners:
                    raise ValueError(f"“{phrase}” already plays {owners[key]}")
                owners[key] = shortcut.name
        return self

    def next_id(self) -> int:
        return max((shortcut.id for shortcut in self.shortcuts), default=0) + 1


class SpeechNames(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision: int = Field(ge=0)
    names: list[str]

    @field_validator("names")
    @classmethod
    def check_names_are_plain_and_listed_once(cls, names: list[str]) -> list[str]:
        cleaned = [" ".join(name.split()) for name in names]
        for name in cleaned:
            check_plain(name, PLAIN_NAME, MAX_NAME_CHARACTERS, "name")
        repeated = repeated_keys(cleaned)
        if repeated:
            raise ValueError(f"{repeated[0]} is already on the list")
        return cleaned


def check_plain(text: str, allowed: re.Pattern[str], max_characters: int, what: str) -> None:
    if len(text) > max_characters:
        raise ValueError(f"a {what} may have at most {max_characters} characters: {text}")
    if not allowed.match(text):
        raise ValueError(f"a {what} may hold only letters, digits, spaces, apostrophes and hyphens: {text}")


def song_title_phrases(shortcut: ShortcutDraft) -> list[str]:
    """ "play the song Fight Together" three ways (TITLE_QUOTES), for a song whose spoken title is plain words; none for anything else."""
    title = spoken_title(shortcut.name)
    if shortcut.kind != "Song" or not title:
        return []
    return [f"play the song {quote}{title}{quote}" for quote in TITLE_QUOTES]


def spoken_title(name: str) -> str:
    """The title as said aloud, or "" when what is left is not plain words or too long for a phrase."""
    title = name
    while (shorter := TITLE_ADDITION.sub("", title)) != title:
        title = shorter
    title = " ".join(DROPPED_MARKS.sub("", title).split())
    fits = len(f"play the song '{title}'") <= MAX_PHRASE_CHARACTERS
    return title if fits and PLAIN_PHRASE.match(title) else ""


def trigger_phrases(shortcuts: list[Shortcut]) -> dict[int, list[str]]:
    """Each shortcut's sentences: its typed phrases, then its song title's, in id order. A title phrase another shortcut already says is left to
    that shortcut, since Home Assistant would run both: two saved versions of one song answer to the first one's title."""
    taken = {phrase.lower() for shortcut in shortcuts for phrase in shortcut.phrases}
    sentences = {}
    for shortcut in sorted(shortcuts, key=lambda saved: saved.id):
        title_phrases = [phrase for phrase in song_title_phrases(shortcut) if phrase.lower() not in taken]
        taken.update(phrase.lower() for phrase in title_phrases)
        sentences[shortcut.id] = [*shortcut.phrases, *title_phrases]
    return sentences


def phrase_key(phrase: str) -> str:
    """How Home Assistant compares sentences: case, apostrophes and extra spaces do not count, and a hyphen reads as a space."""
    return " ".join(phrase.lower().replace("’", "").replace("'", "").replace("-", " ").split())


def repeated_keys(texts: list[str]) -> list[str]:
    keys = [phrase_key(text) for text in texts]
    return [text for index, text in enumerate(texts) if phrase_key(text) in keys[:index]]


def shortcut_store(live_dir: Path = LIVE_DIR, versioned_dir: Path = VERSIONED_DIR) -> RevisionedStore[MusicShortcuts]:
    paths = StorePaths(live_dir / SHORTCUTS_FILE, live_dir / "history" / "shortcuts", versioned_dir / SHORTCUTS_FILE)
    return RevisionedStore(paths, MusicShortcuts, MusicShortcuts(revision=0, shortcuts=[]))


def name_store(live_dir: Path = LIVE_DIR, versioned_dir: Path = VERSIONED_DIR) -> RevisionedStore[SpeechNames]:
    paths = StorePaths(live_dir / NAMES_FILE, live_dir / "history" / "names", versioned_dir / NAMES_FILE)
    return RevisionedStore(paths, SpeechNames, SpeechNames(revision=0, names=[]))


def live_names(names_limit: int, live_dir: Path = LIVE_DIR, versioned_dir: Path = VERSIONED_DIR) -> LiveCopy[SpeechNames, list[str]]:
    """The names the speech recognizer is given, reread on each save; capped here too, so a hand-edited list cannot slow every question."""
    return LiveCopy(name_store(live_dir, versioned_dir), lambda saved: saved.names[:names_limit], [])


def versioned_json(snapshot: MusicShortcuts | SpeechNames) -> str:
    """Git's layout: one shortcut or name per line, so a pull request's diff shows each added, changed or removed one as one line."""
    items_field = "shortcuts" if isinstance(snapshot, MusicShortcuts) else "names"
    items = snapshot.model_dump(mode="json")[items_field]
    lines = [f"    {json.dumps(item, ensure_ascii=False)}" for item in items]
    listed = "[\n" + ",\n".join(lines) + "\n  ]" if lines else "[]"
    return f'{{\n  "revision": {snapshot.revision},\n  "{items_field}": {listed}\n}}\n'
