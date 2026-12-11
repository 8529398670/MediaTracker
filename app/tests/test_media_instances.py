"""MediaTracker's own state under instances (spec 14-instances.md): the
background jobs that work on a library are each instance's own, a new
instance gets Movies and TV on its first read, and the shared reference data
lives outside every instance."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from app.jobs import enrich_job, runner
from app.models import titles, types
from app.reference import paths as reference_paths
from app.tests.route_support import RoutesTestCase


class InstanceJobsTest(RoutesTestCase):
    def setUp(self) -> None:
        super().setUp()
        # The job modules register on import, as scheduler.prepare does.
        from app.jobs import appletv_job, harvest_job, imdb_genres_job, imdb_job  # noqa: F401

    def test_each_instance_sees_only_its_own_jobs(self) -> None:
        other, other_store, canary = self.second_instance()
        theirs = runner.for_instance(other.iid, enrich_job.EnrichJob.name)
        ours = runner.for_instance(self.iid, enrich_job.EnrichJob.name)
        self.assertIsNotNone(theirs)
        self.assertIsNot(theirs, ours)
        # What a running fill-in shows is the title it is on.
        theirs.message = canary
        theirs.queue(["t-" + canary])
        status, reply = self.call("GET", "/api/jobs", cookie=self.admin_cookie)
        self.assertEqual(status, 200, reply)
        self.assertNotIn(canary, json.dumps(reply))
        names = [job["name"] for job in reply["jobs"]]
        self.assertIn("enrich", names)
        self.assertIn("imdb", names)
        self.assertEqual(names.count("enrich"), 1)
        mine = next(job for job in reply["jobs"] if job["name"] == "enrich")
        self.assertEqual(mine["queued"], 0)

    def test_a_queued_title_stays_in_its_instance(self) -> None:
        other, other_store, _canary = self.second_instance()
        record = titles.create_title(other_store, {"title": "Heat", "type": "movie"}, 1, 1000)
        enrich_job.queue_titles(other_store, [record["id"]])
        self.assertIn(record["id"], runner.for_instance(other.iid, "enrich").pending)
        self.assertNotIn(record["id"], runner.for_instance(self.iid, "enrich").pending)
        # A database bound to no instance queues nothing.
        enrich_job.queue_titles(self.control, ["x"])
        self.assertNotIn("x", runner.for_instance(self.iid, "enrich").pending)

    def test_stopping_another_instances_job_is_not_possible(self) -> None:
        other, _store, _canary = self.second_instance()
        theirs = runner.for_instance(other.iid, "enrich")
        status, reply = self.call("POST", "/api/jobs/enrich/stop", key=self.admin_key, body={})
        self.assertEqual(status, 200, reply)
        self.assertFalse(theirs.stopping)
        self.assertTrue(runner.for_instance(self.iid, "enrich").stopping)

    def test_a_new_instance_gets_movies_and_tv(self) -> None:
        _other, other_store, _canary = self.second_instance()
        self.assertEqual([row["id"] for row in types.list_types(other_store)][:2], ["movie", "tv"])


class SharedReferenceTest(unittest.TestCase):
    def test_reference_data_moves_out_of_the_first_instance_once(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            old = root / "instances" / "abc" / "storage"
            (old / "reference" / "lists").mkdir(parents=True)
            (old / "reference" / "certs.json").write_text("{}", encoding="utf-8")
            (old / "cache" / "img").mkdir(parents=True)
            (old / "cache" / "img" / "poster.jpg").write_bytes(b"jpg")
            (old / "legacy").mkdir()
            where = reference_paths.Paths(reference_paths.shared_dir(root))
            # A fresh server has made the empty folders already.
            where.images.mkdir(parents=True)
            moved = reference_paths.adopt(where, old)
            self.assertEqual(len(moved), 2)
            self.assertTrue(where.certs.is_file())
            self.assertTrue((where.images / "poster.jpg").is_file())
            self.assertFalse((old / "reference").exists())
            # The instance's own files stay with it.
            self.assertTrue((old / "legacy").is_dir())
            self.assertEqual(reference_paths.adopt(where, old), [])
