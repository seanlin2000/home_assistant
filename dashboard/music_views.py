"""The Music tab's API (design doc v2/07 §3.6 and §3.7): shortcuts and speech names read, added to, edited, deleted from and restored; search, an
album's songs or a podcast's episodes, playback on the Sonos, and what Home Assistant would match for a sentence.

Every change names the revision the page last read, and one made against an older revision is refused with 409, as on the Pronunciation tab. A
saved change to the shortcuts is written to Home Assistant at once; when Home Assistant does not answer, the live copy is still saved, the page says
the automation is not in Home Assistant yet, and the dashboard writes it when it next starts.
"""

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from websockets.exceptions import WebSocketException

from music import home_assistant as music_home_assistant
from music.home_assistant import MusicItem, SearchQuery
from music.music_assistant import Episode, MusicAssistant
from music.settings import MusicSettings
from music.store import LIVE_DIR, MUSIC_URI, VERSIONED_DIR, MusicShortcuts, Shortcut, ShortcutDraft, SpeechNames, name_store, phrase_key, shortcut_store, song_title_phrases, trigger_phrases
from ops.ha_client import HomeAssistant
from utils.revisioned_store_utils import RevisionedStore, revision_of, saved_time
from utils.snapshot_utils import SnapshotMissing

HOME_ASSISTANT_ERRORS = (httpx.HTTPError, OSError, RuntimeError, LookupError, WebSocketException)
HomeAssistantState = Literal["in sync", "differs", "unreachable"]
MAX_SENTENCES = 20

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class MusicAccess:
    settings: MusicSettings
    home_assistant: Callable[[], HomeAssistant]  # a new client for each request, closed after it
    music_assistant: Callable[[], MusicAssistant | None]  # None while no Music Assistant token is in the Keychain
    live_dir: Path = LIVE_DIR
    versioned_dir: Path = VERSIONED_DIR

    def shortcut_store(self) -> RevisionedStore[MusicShortcuts]:
        return shortcut_store(self.live_dir, self.versioned_dir)

    def name_store(self) -> RevisionedStore[SpeechNames]:
        return name_store(self.live_dir, self.versioned_dir)


class Refused(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class ShortcutChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision: int
    shortcut: ShortcutDraft
    replaces: int | None = None  # the id of the shortcut being edited; None adds a new one


class ShortcutRemoval(BaseModel):
    revision: int
    id: int


class VersionRestore(BaseModel):
    revision: int
    version: int


class NameChange(BaseModel):
    revision: int
    name: str = Field(min_length=1, max_length=100)


class BrowseRequest(BaseModel):
    uri: str = Field(pattern=MUSIC_URI.pattern)
    search: str = Field(default="", max_length=100)


class PlayRequest(BaseModel):
    uri: str = Field(pattern=MUSIC_URI.pattern)
    latest_episode: bool = False


class CheckRequest(BaseModel):
    sentences: list[str] = Field(min_length=1, max_length=MAX_SENTENCES)


class SavedVersion(BaseModel):
    revision: int
    saved_at: str
    changes: list[str]  # what this version changed from the one before it, e.g. "+ play my eill song → Pre-Romance"


class MusicView(BaseModel):
    revision: int
    source: str  # which copy was read: "live", "history", "git" or "empty"
    shortcuts: list[Shortcut]
    title_phrases: dict[int, list[str]]  # by shortcut id: the "play the song …" sentences a song answers to besides its typed phrases
    in_git: bool
    git_revision: int | None
    history: list[SavedVersion]
    names_revision: int
    names_source: str
    names: list[str]
    names_limit: int
    names_in_git: bool
    home_assistant: HomeAssistantState  # whether Home Assistant's automation holds these shortcuts


class SearchResults(BaseModel):
    items: list[MusicItem]


class Listing(BaseModel):
    songs: list[MusicItem] = []
    episodes: list[Episode] = []


class SentenceMatch(BaseModel):
    sentence: str
    kind: Literal["shortcut", "sentence", "builtin", "none"]
    detail: str


class SentenceMatches(BaseModel):
    matches: list[SentenceMatch]


def music_routes(access: MusicAccess) -> list[Route]:
    async def music(_request: Request) -> Response:
        return await answered(lambda: music_view(access))

    async def change_shortcut(request: Request) -> Response:
        body = await request.body()
        return await answered(lambda: shortcuts_saved(access, ShortcutChange.model_validate_json(body), shortcuts_after_change))

    async def remove_shortcut(request: Request) -> Response:
        body = await request.body()
        return await answered(lambda: shortcuts_saved(access, ShortcutRemoval.model_validate_json(body), shortcuts_after_removal))

    async def restore(request: Request) -> Response:
        body = await request.body()
        return await answered(lambda: shortcuts_saved(access, VersionRestore.model_validate_json(body), shortcuts_of_version))

    async def write_again(_request: Request) -> Response:
        return await answered(lambda: view_after_writing(access))

    async def add_name(request: Request) -> Response:
        body = await request.body()
        return await answered(lambda: names_saved(access, NameChange.model_validate_json(body), names_after_adding))

    async def remove_name(request: Request) -> Response:
        body = await request.body()
        return await answered(lambda: names_saved(access, NameChange.model_validate_json(body), names_after_removing))

    async def search(request: Request) -> Response:
        body = await request.body()
        return await answered(lambda: search_results(access, SearchQuery.model_validate_json(body)))

    async def browse(request: Request) -> Response:
        body = await request.body()
        return await answered(lambda: listing(access, BrowseRequest.model_validate_json(body)))

    async def play(request: Request) -> Response:
        body = await request.body()
        return await answered(lambda: played(access, PlayRequest.model_validate_json(body)))

    async def check(request: Request) -> Response:
        body = await request.body()
        return await answered(lambda: sentence_matches(access, CheckRequest.model_validate_json(body)))

    return [
        Route("/api/music", music),
        Route("/api/music/shortcuts", change_shortcut, methods=["PUT"]),
        Route("/api/music/shortcuts", remove_shortcut, methods=["DELETE"]),
        Route("/api/music/restore", restore, methods=["POST"]),
        Route("/api/music/write", write_again, methods=["POST"]),
        Route("/api/music/names", add_name, methods=["PUT"]),
        Route("/api/music/names", remove_name, methods=["DELETE"]),
        Route("/api/music/search", search, methods=["POST"]),
        Route("/api/music/browse", browse, methods=["POST"]),
        Route("/api/music/play", play, methods=["POST"]),
        Route("/api/music/check", check, methods=["POST"]),
    ]


async def answered(view: Callable[[], Awaitable[BaseModel]]) -> Response:
    try:
        return Response((await view()).model_dump_json(), media_type="application/json")
    except ValidationError as error:
        return JSONResponse({"error": first_problem(error)}, status_code=422)
    except Refused as refusal:
        return JSONResponse({"error": str(refusal)}, status_code=refusal.status)
    except SnapshotMissing as error:
        return JSONResponse({"error": str(error)}, status_code=500)
    except HOME_ASSISTANT_ERRORS as error:
        return JSONResponse({"error": f"Home Assistant or Music Assistant did not answer: {type(error).__name__}: {error}"}, status_code=503)


async def music_view(access: MusicAccess, home_assistant: HomeAssistantState | None = None) -> MusicView:
    """Home Assistant is asked whether its automation matches, unless the caller has just written it and knows."""
    store, names = access.shortcut_store(), access.name_store()
    current, names_now = store.load(), names.load()
    git_copy, names_in_git = store.versioned(), names.versioned()
    return MusicView(
        revision=current.revision,
        source=store.source_name(),
        shortcuts=current.shortcuts,
        title_phrases=title_phrases_of(current.shortcuts),
        in_git=git_copy is not None and git_copy.shortcuts == current.shortcuts,
        git_revision=git_copy.revision if git_copy else None,
        history=saved_versions(store),
        names_revision=names_now.revision,
        names_source=names.source_name(),
        names=names_now.names,
        names_limit=access.settings.tab.names_limit,
        names_in_git=names_in_git is not None and names_in_git.names == names_now.names,
        home_assistant=home_assistant or await home_assistant_state(access, current.shortcuts),
    )


def title_phrases_of(shortcuts: list[Shortcut]) -> dict[int, list[str]]:
    sentences = trigger_phrases(shortcuts)
    return {shortcut.id: sentences[shortcut.id][len(shortcut.phrases) :] for shortcut in shortcuts}


def saved_versions(store: RevisionedStore[MusicShortcuts]) -> list[SavedVersion]:
    """Newest first, each with what it changed from the version before it; the oldest kept version has nothing to compare with."""
    described, earlier = [], None
    for path in store.history_paths():
        lines = shortcut_lines(store.read_version(revision_of(path)))
        described.append(SavedVersion(revision=revision_of(path), saved_at=saved_time(path), changes=changes_between(earlier, lines)))
        earlier = lines
    return described[::-1]


def shortcut_lines(shortcuts: MusicShortcuts) -> set[str]:
    """A song's title phrases differ only in quotation marks, so a version lists the plain one."""
    title_phrases = title_phrases_of(shortcuts.shortcuts)
    return {f"{phrase} → {shortcut.name}" for shortcut in shortcuts.shortcuts for phrase in [*shortcut.phrases, *title_phrases[shortcut.id][:1]]}


def changes_between(earlier: set[str] | None, later: set[str]) -> list[str]:
    if earlier is None:
        return ["the oldest version kept"]
    return [f"− {line}" for line in sorted(earlier - later)] + [f"+ {line}" for line in sorted(later - earlier)]


async def home_assistant_state(access: MusicAccess, shortcuts: list[Shortcut]) -> HomeAssistantState:
    try:
        async with home_assistant_session(access) as ha:
            player = (await music_home_assistant.entities_of(ha, access.settings.home_assistant)).player
            return "in sync" if await music_home_assistant.shortcuts_match_home_assistant(ha, shortcuts, player) else "differs"
    except HOME_ASSISTANT_ERRORS as error:
        _LOGGER.warning("could not compare Home Assistant's music shortcuts: %s: %s", type(error).__name__, error)
        return "unreachable"


@asynccontextmanager
async def home_assistant_session(access: MusicAccess) -> AsyncIterator[HomeAssistant]:
    ha = access.home_assistant()
    try:
        yield ha
    finally:
        await ha.close()


async def shortcuts_saved(access: MusicAccess, change: ShortcutChange | ShortcutRemoval | VersionRestore, shortcuts_after: Callable) -> MusicView:
    store = access.shortcut_store()
    current = store.load()
    if change.revision != current.revision:
        raise Refused(409, f"the shortcuts changed since this page read them (now revision {current.revision}); the page has been reloaded")
    after = MusicShortcuts(revision=current.revision, shortcuts=await shortcuts_after(access, store, current, change))
    saved = store.save_snapshot(after)
    return await music_view(access, await written_to_home_assistant(access, saved.shortcuts))


async def shortcuts_after_change(access: MusicAccess, _store: RevisionedStore, current: MusicShortcuts, change: ShortcutChange) -> list[Shortcut]:
    if change.replaces is not None and all(shortcut.id != change.replaces for shortcut in current.shortcuts):
        raise Refused(404, "that shortcut is no longer saved; the page has been reloaded")
    shortcut = Shortcut(id=change.replaces or current.next_id(), **change.shortcut.model_dump())
    kept = [existing for existing in current.shortcuts if existing.id != change.replaces]
    MusicShortcuts(revision=current.revision, shortcuts=[*kept, shortcut])  # refuses a phrase another shortcut already has
    await refuse_clashes(access, [*shortcut.phrases, *song_title_phrases(shortcut)], current.shortcuts)
    return sorted([*kept, shortcut], key=lambda saved: saved.id)


async def shortcuts_after_removal(_access: MusicAccess, _store: RevisionedStore, current: MusicShortcuts, removal: ShortcutRemoval) -> list[Shortcut]:
    kept = [shortcut for shortcut in current.shortcuts if shortcut.id != removal.id]
    if len(kept) == len(current.shortcuts):
        raise Refused(404, "that shortcut is no longer saved; the page has been reloaded")
    return kept


async def shortcuts_of_version(_access: MusicAccess, store: RevisionedStore, _current: MusicShortcuts, restore: VersionRestore) -> list[Shortcut]:
    try:
        return store.read_version(restore.version).shortcuts
    except SnapshotMissing as error:
        raise Refused(404, str(error)) from error


async def refuse_clashes(access: MusicAccess, phrases: list[str], saved: list[Shortcut]) -> None:
    """Home Assistant runs every automation whose sentence matches, so a phrase another automation already answers would play twice over. The
    shortcuts' own sentences are not a clash: they are the ones being rewritten. When Home Assistant does not answer, the check waits for the write."""
    own = {phrase_key(phrase) for sentences in trigger_phrases(saved).values() for phrase in sentences}
    for phrase, match in zip(phrases, await matches_or_unknown(access, phrases)):
        template = (match or {}).get("sentence_template", "")
        if (match or {}).get("source") == "trigger" and phrase_key(template) not in own:
            raise Refused(422, f"“{phrase}” already matches another automation's sentence, “{template}”, and both would run; choose another phrase")


async def matches_or_unknown(access: MusicAccess, sentences: list[str]) -> list[dict | None]:
    try:
        async with home_assistant_session(access) as ha:
            return await music_home_assistant.sentence_matches(ha, sentences)
    except HOME_ASSISTANT_ERRORS as error:
        _LOGGER.warning("could not check new phrases with Home Assistant: %s: %s", type(error).__name__, error)
        return [None] * len(sentences)


async def written_to_home_assistant(access: MusicAccess, shortcuts: list[Shortcut]) -> HomeAssistantState:
    try:
        async with home_assistant_session(access) as ha:
            player = (await music_home_assistant.entities_of(ha, access.settings.home_assistant)).player
            await music_home_assistant.write_shortcuts(ha, shortcuts, player)
            return "in sync"
    except HOME_ASSISTANT_ERRORS as error:
        _LOGGER.warning("music shortcuts saved here but not written to Home Assistant: %s: %s", type(error).__name__, error)
        return "unreachable"


async def view_after_writing(access: MusicAccess) -> MusicView:
    return await music_view(access, await written_to_home_assistant(access, access.shortcut_store().load().shortcuts))


async def write_shortcuts_if_changed(access: MusicAccess) -> None:
    """Run once when the dashboard starts, so a rebuilt Home Assistant, or a save it missed, gets the live shortcuts back."""
    shortcuts = access.shortcut_store().load().shortcuts
    if await home_assistant_state(access, shortcuts) == "differs":
        _LOGGER.info("Home Assistant's music shortcuts differ from the live copy; writing them: %s", await written_to_home_assistant(access, shortcuts))


async def names_saved(access: MusicAccess, change: NameChange, names_after: Callable[[list[str], str, int], list[str]]) -> MusicView:
    store = access.name_store()
    current = store.load()
    if change.revision != current.revision:
        raise Refused(409, f"the names changed since this page read them (now revision {current.revision}); the page has been reloaded")
    store.save_snapshot(SpeechNames(revision=current.revision, names=names_after(current.names, change.name, access.settings.tab.names_limit)))
    return await music_view(access)


def names_after_adding(names: list[str], name: str, limit: int) -> list[str]:
    if len(names) >= limit:
        raise Refused(422, f"the list holds at most {limit} names, because it is sent with every question; remove one first")
    return [*names, name]


def names_after_removing(names: list[str], name: str, _limit: int) -> list[str]:
    kept = [listed for listed in names if phrase_key(listed) != phrase_key(name)]
    if len(kept) == len(names):
        raise Refused(404, f"{name} is not on the list")
    return kept


async def search_results(access: MusicAccess, query: SearchQuery) -> SearchResults:
    async with home_assistant_session(access) as ha:
        return SearchResults(items=await music_home_assistant.search(ha, query, access.settings.tab.search_limit))


async def listing(access: MusicAccess, asked: BrowseRequest) -> Listing:
    """An album's songs come through Home Assistant; a podcast's episodes from Music Assistant itself, which Home Assistant cannot list."""
    if MUSIC_URI.match(asked.uri).group(1) == "podcast":
        return Listing(episodes=await podcast_episodes(access, asked))
    async with home_assistant_session(access) as ha:
        player = (await music_home_assistant.entities_of(ha, access.settings.home_assistant)).player
        return Listing(songs=await music_home_assistant.album_tracks(ha, player, asked.uri))


async def podcast_episodes(access: MusicAccess, asked: BrowseRequest) -> list[Episode]:
    client = access.music_assistant()
    if client is None:
        raise Refused(503, "no Music Assistant token in the Keychain, so podcast episodes cannot be listed (design doc v2/07 §3.2, step 4)")
    try:
        return await client.podcast_episodes(asked.uri, asked.search)
    finally:
        await client.close()


async def played(access: MusicAccess, asked: PlayRequest) -> MusicView:
    async with home_assistant_session(access) as ha:
        player = (await music_home_assistant.entities_of(ha, access.settings.home_assistant)).player
        await music_home_assistant.play(ha, player, asked.uri, asked.latest_episode)
    return await music_view(access, "in sync")


async def sentence_matches(access: MusicAccess, asked: CheckRequest) -> SentenceMatches:
    async with home_assistant_session(access) as ha:
        results = await music_home_assistant.sentence_matches(ha, asked.sentences)
    shortcuts = access.shortcut_store().load().shortcuts
    return SentenceMatches(matches=[described_match(sentence, result, shortcuts) for sentence, result in zip(asked.sentences, results)])


def described_match(sentence: str, result: dict | None, shortcuts: list[Shortcut]) -> SentenceMatch:
    if result is None or not result.get("match", True):
        return SentenceMatch(sentence=sentence, kind="none", detail="No sentence Home Assistant knows: Jarvis's model answers it.")
    if result.get("source") == "trigger":
        return trigger_match(sentence, result["sentence_template"], shortcuts)
    slots = ", ".join(f"{name}: {value}" for name, value in (result.get("slots") or {}).items())
    return SentenceMatch(sentence=sentence, kind="builtin", detail=f"{result['intent']['name']}" + (f" ({slots})" if slots else ""))


def trigger_match(sentence: str, template: str, shortcuts: list[Shortcut]) -> SentenceMatch:
    sentences = trigger_phrases(shortcuts)
    owner = next((shortcut for shortcut in shortcuts if phrase_key(template) in {phrase_key(phrase) for phrase in sentences[shortcut.id]}), None)
    if owner is not None:
        plays = f"the latest episode of {owner.name}" if owner.latest_episode else f"{owner.name} ({owner.kind.lower()}, {owner.line})"
        return SentenceMatch(sentence=sentence, kind="shortcut", detail=f"Plays {plays}.")
    return SentenceMatch(sentence=sentence, kind="sentence", detail=f"Another automation's sentence: {template}")


def first_problem(error: ValidationError) -> str:
    """The message alone, without pydantic's "Value error, " prefix: the page shows it as a sentence."""
    problem = error.errors(include_url=False)[0]
    message = problem["msg"].removeprefix("Value error, ")
    return f"{'.'.join(str(part) for part in problem['loc'])}: {message}" if problem["loc"] else message
