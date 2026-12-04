from pathlib import Path

import pytest

from music.store import MusicShortcuts, Shortcut, SpeechNames, versioned_json
from ops.music import VERSIONED_FOLDER, FilePull, LiveCopy, item_lines, pull_request_body, skip_reason
from pr_references.lint import lint
from pr_references.references import find_references, mismatches
from utils.live_pull_utils import PullRefused

PRE_ROMANCE = Shortcut(id=1, phrases=["play my eill song"], uri="spotify--uq5N3SwD://track/abc", name='Pre-Romance "live"', line="eill", kind="Song")
DAILY = Shortcut(id=2, phrases=["play the daily"], uri="spotify--uq5N3SwD://podcast/def", name="The Daily", line="podcast", kind="Podcast", latest_episode=True)


def live_copy(source: str, shortcuts: MusicShortcuts) -> LiveCopy:
    return LiveCopy("shortcuts.json", source, shortcuts, item_lines(shortcuts))


def test_only_a_copy_the_studio_alone_has_is_pulled() -> None:
    live = MusicShortcuts(revision=4, shortcuts=[PRE_ROMANCE, DAILY])

    assert "no live copy" in skip_reason(live_copy("git", live), None)
    assert "already has" in skip_reason(live_copy("live", live), live.model_copy(update={"revision": 2}))
    assert skip_reason(live_copy("history", live), MusicShortcuts(revision=2, shortcuts=[PRE_ROMANCE])) is None
    with pytest.raises(PullRefused, match="changed in git directly"):
        skip_reason(live_copy("live", live), MusicShortcuts(revision=5, shortcuts=[DAILY]))


def test_the_pull_request_body_passes_pr_refs_check_and_lint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shortcuts = MusicShortcuts(revision=4, shortcuts=[PRE_ROMANCE, DAILY])
    names = SpeechNames(revision=2, names=["eill", "Mr. Children"])
    pulls = [
        FilePull(VERSIONED_FOLDER / "shortcuts.json", shortcuts, MusicShortcuts(revision=1, shortcuts=[PRE_ROMANCE]), ["play the daily → The Daily"], []),
        FilePull(VERSIONED_FOLDER / "names.json", names, SpeechNames(revision=1, names=["Yorushika"]), ["Mr. Children", "eill"], ["Yorushika"]),
    ]
    for each in pulls:
        (tmp_path / each.path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / each.path).write_text(versioned_json(each.live))
    monkeypatch.chdir(tmp_path)

    body = pull_request_body(pulls, "192.168.1.162", tmp_path)

    assert lint(body) == []
    assert len(find_references(body)) == 4 and mismatches(find_references(body)) == []
    assert "## shortcuts.json (revision 1 to 4)" in body and "**Removed.** Yorushika" in body
