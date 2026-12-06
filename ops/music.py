"""Bring the Studio's music shortcuts and speech names into git, from the laptop: uv run music pull (design doc v2/07 §3.9).

The same one-way flow as `uv run pronunciations pull` (utils/live_pull_utils.py): read the Studio dashboard's live copies, compare each with git's
copy on origin/main, show the diff, and on a yes open a pull request. Nothing on the Studio changes.

    uv run music pull --studio 192.168.1.162     # or set STUDIO_HOST in .env and leave --studio out
"""

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

import httpx

from dashboard.music_views import MusicView
from dashboard.settings import DASHBOARD_PORT
from music.store import NAMES_FILE, SHORTCUTS_FILE, MusicShortcuts, SpeechNames, versioned_json
from utils.live_pull_utils import (
    STUDIO_HOST_VARIABLE,
    PullRefused,
    PullRequestDraft,
    confirmed,
    dashboard_url,
    fetch_main,
    file_diff,
    line_reference,
    open_pull_request,
    studio_host_or_exit,
    studio_json,
    studio_reader,
    text_on_main,
)

VERSIONED_FOLDER = Path("config") / "music"
LIVE_SOURCES = frozenset({"live", "history"})  # the copies only the Studio has; "git" and "empty" mean it reads git's own copy
REVISION_LINE_TEXT = "revision"


class LiveCopy(NamedTuple):
    file_name: str
    source: str
    live: MusicShortcuts | SpeechNames
    lines: set[str]  # one per item, to compare and to list what changed


class FilePull(NamedTuple):
    path: Path
    live: MusicShortcuts | SpeechNames
    in_git: MusicShortcuts | SpeechNames | None
    added: list[str]
    removed: list[str]


def main() -> None:
    arguments = parse_args()
    studio_host = studio_host_or_exit("music", arguments.studio)
    try:
        pull(studio_host, arguments.yes)
    except PullRefused as refusal:
        sys.exit(f"music: {refusal}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="music", description="Bring the Studio's live music shortcuts and speech names into git.")
    commands = parser.add_subparsers(dest="command", required=True)
    pull_command = commands.add_parser("pull", help="open a pull request that makes git's copies match the Studio's live ones")
    pull_command.add_argument("--studio", help=f"the Studio's address or name (default: {STUDIO_HOST_VARIABLE} from .env)")
    pull_command.add_argument("--yes", action="store_true", help="open the pull request without asking after the diff")
    return parser.parse_args()


def pull(studio_host: str, assume_yes: bool) -> None:
    fetch_main()
    pulls = [decision for decision in map(decision_against_main, live_copies(studio_music(studio_host))) if decision is not None]
    if not pulls:
        print("Git already has the live shortcuts and names; nothing to pull.")
        return
    print("".join(file_diff(each.path, versioned_json(each.in_git) if each.in_git else None, versioned_json(each.live)) for each in pulls))
    if not confirmed(assume_yes):
        print("Nothing written.")
        return
    print(f"Opened {open_pull_request(pull_request_draft(pulls, studio_host))}")


def studio_music(studio_host: str) -> MusicView:
    try:
        with studio_reader(studio_host) as client:
            return MusicView.model_validate(studio_json(client, "/api/music"))
    except httpx.HTTPError as error:
        raise PullRefused(f"the Studio's dashboard did not answer at {dashboard_url(studio_host)}: {type(error).__name__}: {error}") from error


def live_copies(view: MusicView) -> list[LiveCopy]:
    shortcuts = MusicShortcuts(revision=view.revision, shortcuts=view.shortcuts)
    names = SpeechNames(revision=view.names_revision, names=view.names)
    return [LiveCopy(SHORTCUTS_FILE, view.source, shortcuts, item_lines(shortcuts)), LiveCopy(NAMES_FILE, view.names_source, names, item_lines(names))]


def item_lines(snapshot: MusicShortcuts | SpeechNames) -> set[str]:
    if isinstance(snapshot, MusicShortcuts):
        return {f"{phrase} → {shortcut.name}" for shortcut in snapshot.shortcuts for phrase in shortcut.phrases}
    return set(snapshot.names)


def decision_against_main(copy: LiveCopy) -> FilePull | None:
    path = VERSIONED_FOLDER / copy.file_name
    text = text_on_main(path)
    in_git = type(copy.live).model_validate(json.loads(text)) if text is not None else None
    reason = skip_reason(copy, in_git)
    if reason:
        print(f"{copy.file_name}: {reason}")
        return None
    before = item_lines(in_git) if in_git else set()
    return FilePull(path, copy.live, in_git, sorted(copy.lines - before), sorted(before - copy.lines))


def skip_reason(copy: LiveCopy, in_git: MusicShortcuts | SpeechNames | None) -> str | None:
    """Pull only what the Studio alone has. Git's copy at the live revision or later, with other contents, was changed in git directly: refused,
    because pulling would quietly undo that change."""
    if copy.source not in LIVE_SOURCES:
        return f"the Studio has no live copy and reads git's (revision {copy.live.revision}); nothing to pull"
    if in_git is not None and in_git.model_dump(exclude={"revision"}) == copy.live.model_dump(exclude={"revision"}):
        return f"git already has these (live revision {copy.live.revision}, git revision {in_git.revision})"
    if in_git is not None and in_git.revision >= copy.live.revision:
        raise PullRefused(
            f"{copy.file_name}: git's copy is at revision {in_git.revision} with other contents than the Studio's live revision {copy.live.revision}, "
            "so it was changed in git directly; make that change in the dashboard's Music tab, then pull again"
        )
    return None


def pull_request_draft(pulls: list[FilePull], studio_host: str) -> PullRequestDraft:
    return PullRequestDraft(
        branch_prefix="music",
        files={each.path: versioned_json(each.live) for each in pulls},
        title=pull_request_title(pulls),
        commit_message=pull_request_title(pulls) + "\n\n" + "\n".join(f"{each.path.name}: {line}" for each in pulls for line in change_lines(each)) + "\n",
        body=lambda worktree: pull_request_body(pulls, studio_host, worktree),
    )


def pull_request_title(pulls: list[FilePull]) -> str:
    return "Pull music from the Studio: " + ", ".join(f"{each.path.name} revision {each.live.revision}" for each in pulls)


def change_lines(each: FilePull) -> list[str]:
    return [f"added {line}" for line in each.added] + [f"removed {line}" for line in each.removed]


def pull_request_body(pulls: list[FilePull], studio_host: str, checkout: Path) -> str:
    """In the template's shape, each added item cited at its own line in the written file and each removed one at the revision line."""
    summary = (
        f"Brings git's copy of the music shortcuts and speech names up to the Studio's live copy, read from its dashboard at {studio_host}:{DASHBOARD_PORT} "
        f"on {datetime.now():%Y-%m-%d %H:%M}. Merging changes nothing Jarvis does, because the Studio already reads its live copy."
    )
    sections = [file_section(each, (checkout / each.path).read_text().splitlines()) for each in pulls]
    verify = "```\nuv run pytest tests/test_music_store.py -q\n```"
    notes = "Written by `uv run music pull`. To change a shortcut or a name, change it in the dashboard's Music tab and pull again, rather than editing this file."
    return "\n\n".join(["## Summary", summary, *sections, "## How to verify", verify, "## Review notes", notes]) + "\n"


def file_section(each: FilePull, lines: list[str]) -> str:
    since = f"revision {each.in_git.revision} to {each.live.revision}" if each.in_git else f"new, revision {each.live.revision}"
    added = [f"- {line_reference(each.path, anchor_text(line), lines)} **Added.** {line}" for line in each.added]
    removed = [f"- {line_reference(each.path, REVISION_LINE_TEXT, lines)} **Removed.** {line}" for line in each.removed]
    return f"## {each.path.name} ({since})\n\n" + "\n".join(added + removed)


def anchor_text(item_line: str) -> str:
    """The phrase or name: plain words, which a reference can quote and JSON writes unescaped."""
    return item_line.split(" → ", 1)[0]


if __name__ == "__main__":
    main()
