"""Bring the Studio's pronunciation dictionaries into git, from the laptop: uv run pronunciations pull.

The dashboard edits the live copy on the Studio, and deploys never write it, so changes travel one way: live to git, through this command. It
reads the Studio dashboard's API over the home network (no SSH), compares each live dictionary with git's copy on origin/main, shows the
diff, and on a yes writes the changed files on a new branch in its own worktree, commits through the pre-commit hook, and opens a pull request.
Nothing on the Studio changes.

    uv run pronunciations pull --studio 192.168.1.162     # or set STUDIO_HOST in .env and leave --studio out
"""

import argparse
import json
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

import httpx

from dashboard.pronunciation_views import DictionaryView
from dashboard.settings import DASHBOARD_PORT
from pr_references.references import Reference, TextAnchor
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
from utils.pronunciation_utils import PronunciationDictionary, matching_key, versioned_json

LIVE_SOURCES = frozenset({"live", "history"})  # the copies only the Studio has; "git" and "empty" mean the voice reads git's own copy
VERSIONED_FOLDER = Path("config") / "pronunciations"
REVISION_LINE_TEXT = "revision"


class Skip(NamedTuple):
    reason: str


class WordChange(NamedTuple):
    written: str
    say_as: str
    was: str | None  # git's say-as before; None for a new word
    removed: bool = False


@dataclass(frozen=True)
class DictionaryPull:
    live: PronunciationDictionary
    in_git: PronunciationDictionary | None

    @property
    def path(self) -> Path:
        return VERSIONED_FOLDER / self.live.model / f"{self.live.voice}.json"

    @property
    def name(self) -> str:
        return f"{self.live.model.capitalize()} · {self.live.voice}"

    def word_changes(self) -> list[WordChange]:
        before = {matching_key(entry.written): entry for entry in self.in_git.entries} if self.in_git else {}
        after = {matching_key(entry.written): entry for entry in self.live.entries}
        added_or_changed = [WordChange(entry.written, entry.say_as, before[key].say_as if key in before else None) for key, entry in after.items() if before.get(key) != entry]
        removed = [WordChange(entry.written, entry.say_as, entry.say_as, removed=True) for key, entry in before.items() if key not in after]
        return sorted(added_or_changed + removed, key=lambda change: matching_key(change.written))


def main() -> None:
    arguments = parse_args()
    studio_host = studio_host_or_exit("pronunciations", arguments.studio)
    try:
        pull(studio_host, arguments.yes)
    except PullRefused as refusal:
        sys.exit(f"pronunciations: {refusal}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="pronunciations", description="Bring the Studio's live pronunciation dictionaries into git.")
    commands = parser.add_subparsers(dest="command", required=True)
    pull_command = commands.add_parser("pull", help="open a pull request that makes git's copies match the Studio's live ones")
    pull_command.add_argument("--studio", help=f"the Studio's address or name (default: {STUDIO_HOST_VARIABLE} from .env)")
    pull_command.add_argument("--yes", action="store_true", help="open the pull request without asking after the diff")
    return parser.parse_args()


def pull(studio_host: str, assume_yes: bool) -> None:
    fetch_main()
    pulls = [decision for decision in map(decision_against_main, studio_dictionaries(studio_host)) if isinstance(decision, DictionaryPull)]
    if not pulls:
        print("Git already has every live dictionary; nothing to pull.")
        return
    print(diff_of(pulls))
    if not confirmed(assume_yes):
        print("Nothing written.")
        return
    print(f"Opened {open_pull_request(pull_request_draft(pulls, studio_host))}")


def studio_dictionaries(studio_host: str) -> list[DictionaryView]:
    try:
        with studio_reader(studio_host) as client:
            return dictionaries_from(client)
    except httpx.HTTPError as error:
        raise PullRefused(f"the Studio's dashboard did not answer at {dashboard_url(studio_host)}: {type(error).__name__}: {error}") from error


def dictionaries_from(client: httpx.Client) -> list[DictionaryView]:
    keys = studio_json(client, "/api/pronunciations")
    return [DictionaryView.model_validate(studio_json(client, f"/api/pronunciations/{key['model']}/{key['voice']}")) for key in keys]


def decision_against_main(view: DictionaryView) -> DictionaryPull | Skip:
    decision = pull_decision(view, dictionary_on_main(view.model, view.voice))
    if isinstance(decision, Skip):
        print(f"{view.model}/{view.voice}: {decision.reason}")
    return decision


def dictionary_on_main(model: str, voice: str) -> PronunciationDictionary | None:
    text = text_on_main(VERSIONED_FOLDER / model / f"{voice}.json")
    return PronunciationDictionary.model_validate(json.loads(text)) if text is not None else None


def pull_decision(view: DictionaryView, in_git: PronunciationDictionary | None) -> DictionaryPull | Skip:
    """Pull only what the Studio alone has. Git's copy at the live revision or later, with other words, was changed in git directly: refused,
    because pulling would quietly undo that change. Put those words in through the dashboard, then pull again."""
    if view.source not in LIVE_SOURCES:
        return Skip(f"the Studio has no live copy and reads git's (revision {view.revision}); nothing to pull")
    live = PronunciationDictionary(model=view.model, voice=view.voice, revision=view.revision, entries=view.entries)
    if in_git is not None and entry_pairs(in_git) == entry_pairs(live):
        return Skip(f"git already has these words (live revision {live.revision}, git revision {in_git.revision})")
    if in_git is not None and in_git.revision >= live.revision:
        raise PullRefused(
            f"{view.model}/{view.voice}: git's copy is at revision {in_git.revision} with other words than the Studio's live revision {live.revision}, "
            "so it was changed in git directly; add those words in the dashboard's Pronunciation tab, then pull again"
        )
    return DictionaryPull(live=live, in_git=in_git)


def entry_pairs(dictionary: PronunciationDictionary) -> set[tuple[str, str]]:
    return {(entry.written, entry.say_as) for entry in dictionary.entries}


def diff_of(pulls: list[DictionaryPull]) -> str:
    return "".join(file_diff(pull.path, versioned_json(pull.in_git) if pull.in_git else None, versioned_json(pull.live)) for pull in pulls)


def pull_request_draft(pulls: list[DictionaryPull], studio_host: str) -> PullRequestDraft:
    return PullRequestDraft(
        branch_prefix="pronunciations",
        files={pull.path: versioned_json(pull.live) for pull in pulls},
        title=pull_request_title(pulls),
        commit_message=commit_message(pulls),
        body=lambda worktree: pull_request_body(pulls, studio_host, worktree),
    )


def pull_request_title(pulls: list[DictionaryPull]) -> str:
    return "Pull pronunciations from the Studio: " + ", ".join(f"{each.live.model}/{each.live.voice} revision {each.live.revision}" for each in pulls)


def commit_message(pulls: list[DictionaryPull]) -> str:
    lines = [f"{each.live.model}/{each.live.voice}: {change_line(change)}" for each in pulls for change in each.word_changes()]
    return pull_request_title(pulls) + "\n\n" + "\n".join(lines) + "\n"


def change_line(change: WordChange) -> str:
    if change.removed:
        return f"removed {change.written} (was said as {change.was})"
    if change.was is None:
        return f"added {change.written} as {change.say_as}"
    return f"{change.written} is said as {change.say_as}, not {change.was}"


def pull_request_body(pulls: list[DictionaryPull], studio_host: str, checkout: Path) -> str:
    """In the template's shape, with each reference pointing at the word's own line in the written file, so pr-refs check and lint pass."""
    summary = (
        f"Brings git's copy of the pronunciation dictionaries up to the Studio's live copy, read from its dashboard at {studio_host}:{DASHBOARD_PORT} on "
        f"{datetime.now():%Y-%m-%d %H:%M}. Merging changes nothing the voice hears, because the Studio already reads its live copy. After the next deploy, "
        'the Pronunciation tab\'s "Not in git yet" banner goes away.'
    )
    sections = [dictionary_section(each, read_lines(checkout / each.path)) for each in pulls]
    verify = "```\nuv run pytest tests/test_pronunciation.py -q\n```"
    notes = "Written by `uv run pronunciations pull`. The words come from the Studio: to change one, edit it in the dashboard and pull again, rather than editing this file."
    return "\n\n".join(["## Summary", summary, *sections, "## How to verify", verify, "## Review notes", notes]) + "\n"


def dictionary_section(pull: DictionaryPull, lines: list[str]) -> str:
    since = f"revision {pull.in_git.revision} to {pull.live.revision}" if pull.in_git else f"new, revision {pull.live.revision}"
    bullets = [change_bullet(pull.path, change, lines) for change in pull.word_changes()]
    return f"## {pull.name} ({since})\n\n" + "\n".join(bullets)


def change_bullet(path: Path, change: WordChange, lines: list[str]) -> str:
    if change.removed:
        return f'- {line_reference(path, REVISION_LINE_TEXT, lines)} **Removed {change.written}.** It was said as "{change.was}"; the voice reads the word its own way again.'
    if change.was is None:
        return f'- {word_reference(path, change.written, lines)} **Added {change.written}.** Said as "{change.say_as}".'
    return f'- {word_reference(path, change.written, lines)} **Changed {change.written}.** Said as "{change.say_as}", was "{change.was}".'


def word_reference(path: Path, written: str, lines: list[str]) -> str:
    """The word's own entry line. A reference quotes its text between double quotes, so a word containing one is cited by the revision line."""
    if '"' in written:
        return line_reference(path, REVISION_LINE_TEXT, lines)
    entry_start = f'"written": {json.dumps(written, ensure_ascii=False)}'
    line_number = next(number for number, line in enumerate(lines, start=1) if entry_start in line)
    return Reference(TextAnchor(path, written), line_number, line_number).render()


def read_lines(path: Path) -> list[str]:
    return path.read_text().splitlines()


if __name__ == "__main__":
    main()
