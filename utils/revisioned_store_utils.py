"""A file the dashboard edits live, with three copies, read in this order:
  - the live copy, outside the git checkout, so edits never dirty it;
  - its last ten versions, written beside it on every save, to undo an edit and to restore a lost live copy;
  - the versioned copy in config/, which changes only through a pull request made from the live copy.

Changes flow one way, from the live copy to git. Nothing ever writes git's copy over the live one, so an entry deleted in the dashboard cannot come
back from an older copy; git's copy is read only when there is no live copy and no history at all (a new Mac), and that start is logged.
The pronunciation dictionaries and the music shortcuts and names are kept this way.
"""

import logging
import re
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Generic, NamedTuple, TypeVar

from pydantic import BaseModel

from utils.snapshot_utils import SnapshotMissing, read_snapshot, write_snapshot

HISTORY_VERSIONS_KEPT = 10
HISTORY_NAME = re.compile(r"^r(\d+)-(\d{8}T\d{6})\.json$")
HISTORY_TIME_FORMAT = "%Y%m%dT%H%M%S"

_LOGGER = logging.getLogger(__name__)


Snapshot = TypeVar("Snapshot", bound=BaseModel)  # a model with an integer `revision` field
Built = TypeVar("Built")


class StorePaths(NamedTuple):
    live_path: Path
    history_dir: Path
    versioned_path: Path


class RevisionedStore(Generic[Snapshot]):
    """One file's three copies. Every save raises the revision by one, so two copies show which is newer."""

    def __init__(self, paths: StorePaths, shape: type[Snapshot], empty: Snapshot) -> None:
        self.live_path, self.history_dir, self.versioned_path = paths
        self.shape = shape
        self.empty = empty

    def source_path(self) -> Path | None:
        candidates = (self.live_path, self.newest_history_path(), self.versioned_path)
        return next((path for path in candidates if path is not None and path.exists()), None)

    def newest_history_path(self) -> Path | None:
        versions = self.history_paths()
        return versions[-1] if versions else None

    def history_paths(self) -> list[Path]:
        """Oldest first. Names start with the zero-padded revision, so they sort in the order they were saved."""
        return sorted(path for path in self.history_dir.glob("r*.json") if HISTORY_NAME.match(path.name))

    def read_version(self, revision: int) -> Snapshot:
        path = next((path for path in self.history_paths() if revision_of(path) == revision), None)
        if path is None:
            raise SnapshotMissing(f"revision {revision} is not among the last {HISTORY_VERSIONS_KEPT} saved versions")
        return read_snapshot(path, self.shape)

    def versioned(self) -> Snapshot | None:
        """Git's copy, to show whether the live copy has changes not yet in git; None when git has no copy."""
        return read_snapshot(self.versioned_path, self.shape) if self.versioned_path.exists() else None

    def load(self) -> Snapshot:
        path = self.source_path()
        if path is None:
            return self.empty
        snapshot = read_snapshot(path, self.shape)
        if path != self.live_path:
            _LOGGER.warning("no live copy at %s; reading revision %d from %s", self.live_path, snapshot.revision, path)
        return snapshot

    def source_name(self) -> str:
        path = self.source_path()
        if path is None:
            return "empty"
        return {self.live_path: "live", self.versioned_path: "git"}.get(path, "history")

    def save_snapshot(self, snapshot: Snapshot) -> Snapshot:
        """Writes the snapshot as the next revision, keeps a copy among the saved versions, and drops versions beyond the newest ten."""
        saved = snapshot.model_copy(update={"revision": self.load().revision + 1})
        write_snapshot(self.live_path, saved)
        write_snapshot(self.history_dir / f"r{saved.revision:06d}-{datetime.now():{HISTORY_TIME_FORMAT}}.json", saved)
        for old_version in self.history_paths()[:-HISTORY_VERSIONS_KEPT]:
            old_version.unlink()
        return saved


class LiveCopy(Generic[Snapshot, Built]):
    """What a server builds from a store, rebuilt when the file it was read from changes, so a save in the dashboard applies from the next use
    with no restart. A file that does not read keeps the last good build: a broken file must never stop the server."""

    def __init__(self, store: RevisionedStore[Snapshot], build: Callable[[Snapshot], Built], initial: Built) -> None:
        self._store = store
        self._build = build
        self._loaded_from: tuple[Path, int] | None = None
        self.built = initial

    def refresh(self) -> None:
        path = self._store.source_path()
        signature = (path, path.stat().st_mtime_ns) if path is not None else None
        if signature == self._loaded_from:
            return
        try:
            self.built = self._build(self._store.load())
        except SnapshotMissing as error:
            _LOGGER.error("keeping the previous copy of %s: %s", self._store.live_path.name, error)
        self._loaded_from = signature


def revision_of(history_path: Path) -> int:
    return int(HISTORY_NAME.match(history_path.name).group(1))


def saved_time(history_path: Path) -> str:
    return datetime.strptime(HISTORY_NAME.match(history_path.name).group(2), HISTORY_TIME_FORMAT).isoformat()
