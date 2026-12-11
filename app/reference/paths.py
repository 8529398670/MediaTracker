"""Where reference data lives. One place, so the importer, the jobs and the
routes cannot disagree about a path.

Reference data is public and rebuildable: the Wikipedia catalogue, its age
ratings, the IMDb tables and the poster cache. It holds nothing of any one
instance, so the whole container shares one copy, in <app dir>/shared
(SHARED_DIR_NAME), beside control.db and instances/ rather than inside any
instance's storage. A server from before instances kept it under
<app dir>/storage, which the move into instances carries into the first
instance; adopt takes it back out from there, once.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

SHARED_DIR_NAME = "shared"


@dataclass(frozen=True)
class Paths:
    root: Path

    @property
    def reference(self) -> Path:
        return self.root / "reference"

    @property
    def lists(self) -> Path:
        return self.reference / "lists"

    @property
    def certs(self) -> Path:
        return self.reference / "certs.json"

    @property
    def imdb(self) -> Path:
        return self.reference / "imdb"

    @property
    def images(self) -> Path:
        return self.root / "cache" / "img"

    def ensure(self) -> None:
        for folder in (self.lists, self.imdb, self.images):
            folder.mkdir(parents=True, exist_ok=True)


def shared_dir(app_dir: Path) -> Path:
    """The container-wide reference directory."""
    return app_dir / SHARED_DIR_NAME


def _empty_dir(path: Path) -> bool:
    try:
        return path.is_dir() and not any(path.iterdir())
    except OSError:
        return False


def adopt(paths: Paths, old_root: Path) -> list[str]:
    """Move reference data a server from before instances kept under
    old_root (its storage directory, now the first instance's) into paths,
    where nothing holds it yet. Renamed, not copied: nothing is ever in two
    places, and the harvested catalogue is not fetched again. Returns what
    moved, for the startup log."""
    moved: list[str] = []
    for source, target in ((old_root / "reference", paths.reference), (old_root / "cache" / "img", paths.images)):
        if not source.is_dir():
            continue
        if _empty_dir(target):
            target.rmdir()
        if target.exists():
            continue
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.rename(source, target)
        moved.append(f"{source} -> {target}")
    return moved


_paths: Paths | None = None


def configure(root: Path) -> Paths:
    global _paths
    _paths = Paths(root)
    _paths.ensure()
    return _paths


def get() -> Paths:
    if _paths is None:
        raise RuntimeError("reference.paths.configure() was not called")
    return _paths
