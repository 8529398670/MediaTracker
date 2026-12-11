"""One shape for every background job: a daemon thread, a stop flag, and a
status anyone can read.

At most one run of a job at a time. A job's work is network-bound and slow;
its writes go through short model calls (titles.fill_title and friends), never
one long transaction, so the app stays responsive while it runs and a person
editing a title always wins over a job that read it a moment earlier.

Two kinds, because one server hosts several instances (spec 14-instances.md):

- A container-wide job (REGISTRY: the IMDb tables, the Discover catalogue and
  its age ratings) keeps the shared reference data fresh. It holds no
  instance's data, so one copy serves every instance.
- An instance job (InstanceJob: filling in titles, Apple TV links) works on
  one instance's library. There is one object per instance and job, made on
  first use (for_instance), so its queue, progress and status never mix two
  instances' titles. It borrows its instance's database for each piece of
  work (InstanceJob.borrow) and never keeps one.
"""
from __future__ import annotations

import threading
import time
import traceback
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Callable, Iterator

from app.models import to_iso, utc_now

if TYPE_CHECKING:
    from app.core.config import Config
    from app.core.db import Store
    from app.core.instances import Manager


class Job:
    name = "job"
    # Admins may start and stop it from the Jobs screen.
    manual = True

    def __init__(self) -> None:
        self.thread: threading.Thread | None = None
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.done = 0
        self.total = 0
        self.message = ""
        self.started_at: str | None = None
        self.finished_at: str | None = None
        self.last_error = ""
        self.last_result: dict[str, Any] = {}
        self.last_started = 0.0

    @property
    def running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def status(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "manual": self.manual,
            "running": self.running,
            "done": self.done,
            "total": self.total,
            "message": self.message,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "last_error": self.last_error,
            "last_result": self.last_result,
            **self.extra_status(),
        }

    def extra_status(self) -> dict[str, Any]:
        return {}

    def start(self, **options: Any) -> bool:
        """False if it is already running."""
        with self.lock:
            if self.running:
                return False
            self.stop_event.clear()
            self.done = 0
            self.total = 0
            self.message = ""
            self.last_error = ""
            self.started_at = to_iso(utc_now())
            self.finished_at = None
            self.last_started = time.time()
            self.thread = threading.Thread(target=self._main, kwargs=options, name=f"job-{self.name}", daemon=True)
            self.thread.start()
            return True

    def stop(self) -> None:
        self.stop_event.set()

    @property
    def stopping(self) -> bool:
        return self.stop_event.is_set()

    def _main(self, **options: Any) -> None:
        try:
            self.last_result = self.run(**options) or {}
        except Exception as error:  # noqa: BLE001 -- a job failing must never take the server down
            self.last_error = f"{type(error).__name__}: {error}"
            print(f"[job:{self.name}] failed: {self.last_error}", flush=True)
            traceback.print_exc()
        finally:
            self.finished_at = to_iso(utc_now())

    def run(self, **options: Any) -> dict[str, Any] | None:  # pragma: no cover - overridden
        raise NotImplementedError

    def due(self) -> bool:
        """Whether the scheduler should start it now on its own."""
        return False


class InstanceJob(Job):
    """A job over one instance's library. Made by for_instance, never
    directly: iid is the instance it belongs to, for the life of the
    process."""

    def __init__(self, iid: str) -> None:
        super().__init__()
        self.iid = iid
        self.cfg: Config | None = _cfg

    @contextmanager
    def borrow(self) -> Iterator[Store]:
        """This instance's database, for one piece of work. It raises when
        the instance has been archived or is being restored, which ends the
        run with that as its error."""
        if _manager is None:
            raise RuntimeError("the jobs were not prepared (scheduler.prepare)")
        with _manager.borrow(self.iid) as store:
            yield store


# Container-wide jobs, by name.
REGISTRY: dict[str, Job] = {}
# Instance jobs: the class of each, by name, and the objects made so far.
INSTANCE_KINDS: dict[str, type[InstanceJob]] = {}
_instance_jobs: dict[tuple[str, str], InstanceJob] = {}
_instance_lock = threading.Lock()
# Every job's name, in the order the Jobs screen lists them.
ORDER: list[str] = []
# What instance jobs borrow databases from, set once at startup.
_manager: Manager | None = None
_cfg: Config | None = None


def register(job: Job) -> Job:
    REGISTRY[job.name] = job
    if job.name not in ORDER:
        ORDER.append(job.name)
    return job


def register_instance(kind: type[InstanceJob]) -> type[InstanceJob]:
    INSTANCE_KINDS[kind.name] = kind
    if kind.name not in ORDER:
        ORDER.append(kind.name)
    return kind


def configure(manager: Manager | None, cfg: Config | None) -> None:
    """Where instance jobs borrow their databases from, and the config every
    job reads. Called once at startup (scheduler.prepare)."""
    global _manager, _cfg
    _manager, _cfg = manager, cfg
    for job in REGISTRY.values():
        job.cfg = cfg  # type: ignore[attr-defined]
    with _instance_lock:
        for job in _instance_jobs.values():
            job.cfg = cfg


def configured() -> bool:
    return _manager is not None


def for_instance(iid: str, name: str) -> InstanceJob | None:
    """The instance's own job of this name, made on first use; None for a
    name that is not an instance job."""
    kind = INSTANCE_KINDS.get(name)
    if kind is None or not iid:
        return None
    with _instance_lock:
        job = _instance_jobs.get((iid, name))
        if job is None:
            job = _instance_jobs[(iid, name)] = kind(iid)
        return job


def instance_jobs(iid: str) -> list[InstanceJob]:
    return [job for job in (for_instance(iid, name) for name in INSTANCE_KINDS) if job is not None]


def get(iid: str, name: str) -> Job | None:
    """The job a request in instance iid means by name: a container-wide one,
    or that instance's own."""
    return REGISTRY.get(name) or for_instance(iid, name)


def statuses(iid: str) -> list[dict[str, Any]]:
    """The container-wide jobs and instance iid's own, never another
    instance's."""
    return [job.status() for job in (get(iid, name) for name in ORDER) if job is not None]


def each_instance(visit: Callable[[Store], None]) -> dict[str, BaseException]:
    """For a container-wide job that offers every library what it found: visit
    runs once per active instance, with that instance's database, and one
    failing does not stop the others (instances.Manager.each)."""
    if _manager is None:
        return {}
    return _manager.each(lambda _instance, store: visit(store))


def stop_all() -> None:
    for job in REGISTRY.values():
        job.stop()
    with _instance_lock:
        made = list(_instance_jobs.values())
    for job in made:
        job.stop()


def wait(predicate: Callable[[], bool], seconds: float) -> None:
    """Sleep in short steps so a stop is noticed quickly."""
    end = time.monotonic() + seconds
    while time.monotonic() < end and not predicate():
        time.sleep(min(0.5, end - time.monotonic()))
