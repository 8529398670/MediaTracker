"""Makes one instance's database ready for the media screens: Movies and TV
exist, and the startup repairs (queue order, genre folding) have run.

A server from before instances did this once, at startup, on its one
database. Now every active instance gets it at startup (prepare, from
app/main.py), and an instance made or restored while the server runs gets it
the first time its library is read (ensure, from library_cache.get and
types.list_types). Each database is done once per process, keyed by its
file, which is its instance's own.
"""
from __future__ import annotations

import threading

from app.core.db import Store

_lock = threading.Lock()
_ready: set[str] = set()


def prepare(store: Store) -> None:
    """Every step, now. Each is safe to repeat."""
    from app.models import playlists, titles, types

    types.ensure_builtin(store)
    playlists.migrate_queue_order(store)
    titles.refold_genres(store)
    with _lock:
        _ready.add(str(store.path))


def ensure(store: Store) -> None:
    """prepare, unless this database has had it in this process."""
    key = str(store.path)
    if key in _ready:
        return
    with _lock:
        if key in _ready:
            return
    prepare(store)
