"""Filling in titles: posters, overview, cast, genres, runtime, age rating,
IMDb and Wikipedia links -- from whichever provider knows (see
app/providers/enrich.py for the chain).

Two ways in. A title added by anyone is queued at once (jobs.enrich_on_add),
and the job drains the queue in the background. An admin can also start a
pass over the whole library from the Jobs screen, choosing a scope:
"missing" (titles with no poster or no details), "all" (every blank on every
title) or "refresh" (re-ask even where something is filled in, for provider
facts only -- a person's own title, tags and notes are never touched).

Each instance has its own job and its own queue (runner.InstanceJob), so a
title id queued in one instance is only ever looked for in that instance's
library.
"""
from __future__ import annotations

import threading
from typing import Any

from app.core import instances
from app.core.db import Store
from app.jobs import runner
from app.jobs.runner import InstanceJob, register_instance
from app.models import library_cache

SCOPES = ("missing", "all", "refresh")


def needs_work(title: dict[str, Any], scope: str) -> bool:
    if scope == "refresh":
        return True
    if scope == "all":
        return any(not title.get(field) for field in ("poster_url", "overview", "genres", "year", "imdb_id", "wiki_url", "runtime", "cast"))
    return not title.get("poster_url") or not title.get("overview") or not title.get("genres") or not title.get("year")


class EnrichJob(InstanceJob):
    name = "enrich"

    def __init__(self, iid: str) -> None:
        super().__init__(iid)
        self.filled = 0
        self.pending: list[str] = []
        self.pending_lock = threading.Lock()

    def extra_status(self) -> dict[str, Any]:
        with self.pending_lock:
            return {"queued": len(self.pending), "filled": self.filled, "scopes": list(SCOPES)}

    def queue(self, ids: list[str]) -> None:
        with self.pending_lock:
            for ident in ids:
                if ident not in self.pending:
                    self.pending.append(ident)

    def run(self, scope: str = "queue", limit: int = 0, **_options: Any) -> dict[str, Any]:
        from app.providers import enrich

        if scope in SCOPES:
            with self.borrow() as store:
                ids = [title["id"] for title in library_cache.get(store).live_titles() if needs_work(title, scope)]
            if limit:
                ids = ids[:limit]
            self.queue(ids)
        self.filled = 0
        while not self.stopping:
            with self.pending_lock:
                if not self.pending:
                    break
                ident = self.pending.pop(0)
                self.total = self.done + len(self.pending) + 1
            # One title at a time, each with the database borrowed only for
            # it, so a long pass never keeps the instance from being restored.
            with self.borrow() as store:
                title = library_cache.get(store).titles.get(ident)
                if title is not None and title.get("deleted_at") is None:
                    self.message = title.get("title", "")
                    changed = enrich.enrich_and_save(store, title, refresh=(scope == "refresh"))
                    if changed:
                        self.filled += 1
            self.done += 1
        return {"checked": self.done, "filled": self.filled}


register_instance(EnrichJob)


def queue_titles(store: Store, ids: list[str]) -> None:
    """Fill these in soon, in the instance store belongs to. Starts that
    instance's job if it is idle. Before the jobs are prepared (scripts,
    tests) the titles are only queued."""
    if not instances.valid_iid(store.scope):
        return
    job = runner.for_instance(store.scope, EnrichJob.name)
    if job is None:
        return
    assert isinstance(job, EnrichJob)
    job.queue(ids)
    if runner.configured() and not job.running:
        job.start(scope="queue")
