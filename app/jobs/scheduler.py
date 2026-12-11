"""Starts the jobs that run on their own: the daily IMDb ratings check and
the Apple TV id lookup. Everything else (the full fill-in pass, the
Wikipedia harvest, age ratings) is started by an admin from the Jobs screen
or by a title being added.

The scheduler only decides *when*; each job decides *whether* (Job.due), so
the schedule lives next to the work it schedules. Container-wide jobs are
checked once; an instance job once for each active instance, as that
instance's own job (runner.for_instance).
"""
from __future__ import annotations

import asyncio

from app.core.config import Config
from app.core.instances import Manager
from app.jobs import runner

CHECK_SECONDS = 60
# A minute after start, not at once: a restart should not open with a burst
# of outbound calls while the first page is loading.
FIRST_DELAY_SECONDS = 60


def prepare(manager: Manager, cfg: Config) -> None:
    """Tell every job where the instances are and what the config says, once,
    at startup. Importing the job modules is what registers them."""
    from app.jobs import appletv_job, enrich_job, harvest_job, imdb_genres_job, imdb_job  # noqa: F401

    runner.configure(manager, cfg)


def candidates(manager: Manager) -> list[runner.Job]:
    """Every job the scheduler may start now: the container-wide ones, and
    each active instance's own."""
    jobs: list[runner.Job] = list(runner.REGISTRY.values())
    for instance in manager.active():
        jobs.extend(runner.instance_jobs(instance.iid))
    return jobs


async def loop(manager: Manager, cfg: Config) -> None:
    if not cfg.providers.network:
        return
    await asyncio.sleep(FIRST_DELAY_SECONDS)
    while True:
        for job in candidates(manager):
            try:
                if not job.running and job.due():
                    job.start()
            except Exception as error:  # noqa: BLE001 -- scheduling must never take the server down
                print(f"[jobs] could not start {job.name}: {error}", flush=True)
        await asyncio.sleep(CHECK_SECONDS)
