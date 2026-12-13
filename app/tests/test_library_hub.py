"""The shared library (app/models/library_hub.py): off by default; with a hub
set, every person's account is mirrored with it two-way, and what reaches the
hub goes on to everyone else."""
from __future__ import annotations

from typing import Any

from app.core.db import BUCKET_USER_STATE
from app.media import normalize
from app.models import library_hub, mirrors, playlists, titles, user_state, users, verdicts
from app.tests.route_support import RoutesTestCase


class LibraryHub(RoutesTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.hub = users.create_user(self.store, "Hub", users.ROLE_ADMIN)
        self.alice = users.create_user(self.store, "Alice", users.ROLE_USER)
        self.bob = users.create_user(self.store, "Bob", users.ROLE_USER)
        self.heat = titles.create_title(self.store, {"title": "Heat"}, None, 1000)
        self.alien = titles.create_title(self.store, {"title": "Alien"}, None, 1000)

    def state(self, user_id: int, title_id: str) -> dict:
        return self.store.get(BUCKET_USER_STATE, user_state.key(user_id, title_id)) or {}

    def mark(self, user_id: int, title_id: str, **changes: Any) -> None:
        user_state.set_state(self.store, user_id, title_id, changes, None, user_id)

    def sync(self, rounds: int = 2) -> None:
        for _ in range(rounds):
            library_hub.ensure_hub_mirrors(self.store)
            mirrors.sync_all_mirrors(self.store)

    def post(self, path: str, cookie: str, **body: Any) -> tuple[int, Any]:
        return self.call("POST", path, cookie=cookie, body={**body, "csrf_token": self.csrf(cookie)})

    # -- off by default --------------------------------------------------------

    def test_off_by_default_makes_no_mirrors_and_keeps_the_no_chain_rule(self) -> None:
        self.assertEqual(library_hub.get(self.store).user_id, 0)
        self.assertEqual(library_hub.ensure_hub_mirrors(self.store), 0)
        self.assertEqual(mirrors.list_mirrors(self.store), [])
        # A hand-made star without a hub: Alice's state reaches the middle
        # account but goes no further.
        mirrors.create_mirror(self.store, self.hub.id, self.alice.id, True, "", None)
        mirrors.create_mirror(self.store, self.hub.id, self.bob.id, True, "", None)
        self.mark(self.alice.id, self.heat["id"], status="watched")
        mirrors.sync_all_mirrors(self.store)
        mirrors.sync_all_mirrors(self.store)
        self.assertEqual(self.state(self.hub.id, self.heat["id"])["status"], "watched")
        self.assertEqual(self.state(self.bob.id, self.heat["id"]), {})

    # -- the hub -----------------------------------------------------------------

    def test_every_person_gets_a_mirror_but_not_the_seat_or_the_hub(self) -> None:
        library_hub.set_hub(self.store, self.hub.id)
        library_hub.ensure_hub_mirrors(self.store)
        paired = set()
        for mirror in mirrors.list_mirrors(self.store):
            self.assertTrue(mirror.two_way)
            self.assertEqual(mirror.from_user_id, self.hub.id)
            paired.add(mirror.to_user_id)
        self.assertIn(self.alice.id, paired)
        self.assertIn(self.bob.id, paired)
        self.assertNotIn(self.owner.id, paired)
        self.assertNotIn(self.hub.id, paired)
        # Run again: nothing new.
        self.assertEqual(library_hub.ensure_hub_mirrors(self.store), 0)
        # Someone who joins later is picked up.
        carol = users.create_user(self.store, "Carol", users.ROLE_USER)
        self.assertEqual(library_hub.ensure_hub_mirrors(self.store), 1)
        self.assertEqual(len(mirrors.list_mirrors(self.store, carol.id)), 1)

    def test_a_change_fans_out_through_the_hub_both_ways(self) -> None:
        self.mark(self.hub.id, self.alien["id"], status="queue")
        library_hub.set_hub(self.store, self.hub.id)
        self.sync()
        # The hub's own library reaches everyone.
        self.assertEqual(self.state(self.alice.id, self.alien["id"])["status"], "queue")
        self.assertEqual(self.state(self.bob.id, self.alien["id"])["status"], "queue")
        # A new mark by Alice reaches the hub and then Bob.
        self.mark(self.alice.id, self.heat["id"], status="watched", rating=8)
        self.sync()
        self.assertEqual(self.state(self.hub.id, self.heat["id"])["rating"], 8)
        self.assertEqual(self.state(self.bob.id, self.heat["id"])["rating"], 8)
        # Bob edits it: back to Alice.
        self.mark(self.bob.id, self.heat["id"], rating=10)
        self.sync()
        self.assertEqual(self.state(self.alice.id, self.heat["id"])["rating"], 10)
        # Bob clears it: everyone's is cleared.
        self.mark(self.bob.id, self.heat["id"], **normalize.STATE_EMPTY)
        self.sync(3)
        self.assertEqual(self.state(self.alice.id, self.heat["id"]).get("status") or "", "")
        self.assertEqual(self.state(self.hub.id, self.heat["id"]).get("status") or "", "")
        # Playlists and verdicts go round the same way.
        playlists.create_playlist(self.store, self.alice.id, "Friday", [self.alien["id"]])
        verdicts.set_verdict(self.store, self.bob.id, "Ronin", "seen")
        self.sync()
        self.assertEqual([each["name"] for each in playlists.list_playlists(self.store, self.bob.id)], ["Friday"])
        self.assertEqual(verdicts.get_verdicts(self.store, self.alice.id)["Ronin"]["v"], "seen")

    def test_nothing_loops(self) -> None:
        library_hub.set_hub(self.store, self.hub.id)
        self.mark(self.alice.id, self.heat["id"], status="watched")
        playlists.create_playlist(self.store, self.alice.id, "Friday", [self.heat["id"]])
        self.sync(5)
        for user in (self.hub, self.alice, self.bob):
            self.assertEqual([each["name"] for each in playlists.list_playlists(self.store, user.id)], ["Friday"], user.display_name)
        reports = [mirrors.sync_mirror(self.store, mirror.id).last_report for mirror in mirrors.list_mirrors(self.store)]
        for report in reports:
            for part in report:
                self.assertEqual((part["copied"], part["updated"], part["deleted"]), (0, 0, 0), part)

    def test_a_deleted_hub_mirror_stays_deleted_until_the_hub_changes(self) -> None:
        library_hub.set_hub(self.store, self.hub.id)
        library_hub.ensure_hub_mirrors(self.store)
        mirror = mirrors.list_mirrors(self.store, self.bob.id)[0]
        status, _ = self.post(f"/api/admin/mirrors/{mirror.id}/delete", self.owner_cookie)
        self.assertEqual(status, 200)
        self.assertEqual(library_hub.get(self.store).opted_out, [self.bob.id])
        self.assertEqual(library_hub.ensure_hub_mirrors(self.store), 0)
        self.assertEqual(mirrors.list_mirrors(self.store, self.bob.id), [])
        library_hub.set_hub(self.store, self.alice.id)
        self.assertEqual(library_hub.get(self.store).opted_out, [])

    # -- the routes ----------------------------------------------------------------

    def test_the_owner_sets_it_and_an_ordinary_admin_may_not(self) -> None:
        status, reply = self.call("GET", "/api/admin/shared-library", cookie=self.owner_cookie)
        self.assertEqual((status, reply["user_id"]), (200, 0))
        status, reply = self.post("/api/admin/shared-library", self.session(self.admin.id), user_id=self.hub.id)
        self.assertEqual(status, 403, reply)
        status, reply = self.post("/api/admin/shared-library", self.owner_cookie, user_id=self.owner.id)
        self.assertEqual(status, 400, reply)
        status, reply = self.post("/api/admin/shared-library", self.owner_cookie, user_id=99999)
        self.assertEqual(status, 404, reply)
        status, reply = self.post("/api/admin/shared-library", self.owner_cookie, user_id=self.hub.id)
        self.assertEqual((status, reply["user_id"]), (200, self.hub.id))
        status, reply = self.post("/api/admin/shared-library", self.session(self.instance_admin.id), user_id=0)
        self.assertEqual((status, reply["user_id"]), (200, 0))

    # -- moving the seat's library -------------------------------------------------

    def test_the_seat_library_moves_to_the_hub(self) -> None:
        self.mark(self.owner.id, self.heat["id"], status="watched", rating=9)
        self.mark(self.owner.id, self.alien["id"], status="queue")
        # The hub's own word on Alien wins.
        self.mark(self.hub.id, self.alien["id"], status="dropped")
        playlists.create_playlist(self.store, self.owner.id, "Up next", [self.heat["id"]])
        verdicts.set_verdict(self.store, self.owner.id, "Ronin", "skip")
        with self.store.transaction() as tx:
            report = library_hub.move_library_tx(tx, self.owner.id, self.hub.id)
        self.assertEqual((report.states, report.playlists, report.verdicts), (1, 1, 1))
        self.assertEqual(self.state(self.hub.id, self.heat["id"])["rating"], 9)
        self.assertEqual(self.state(self.hub.id, self.alien["id"])["status"], "dropped")
        self.assertEqual(self.state(self.owner.id, self.heat["id"]), {})
        self.assertEqual(playlists.list_playlists(self.store, self.owner.id), [])
        self.assertEqual([each["name"] for each in playlists.list_playlists(self.store, self.hub.id)], ["Up next"])
        self.assertEqual(verdicts.get_verdicts(self.store, self.hub.id)["Ronin"]["v"], "skip")
        self.assertEqual(verdicts.get_verdicts(self.store, self.owner.id), {})
