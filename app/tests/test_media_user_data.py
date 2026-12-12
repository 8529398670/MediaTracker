"""MediaTracker's parts of a copy and a mirror (app/models/media_user_data.py):
a person's states, playlists, suggestions, saved views, Discover verdicts and
prefs follow them; the family library stays where it is."""
from __future__ import annotations

from app.core.db import BUCKET_USER_STATE
from app.media import normalize
from app.models import mirrors, playlists, prefs, suggestions, titles, user_data, user_state, users, verdicts, views
from app.models.revision import current
from app.tests.route_support import RoutesTestCase


class MediaUserData(RoutesTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.alice = users.create_user(self.store, "Alice", users.ROLE_USER)
        self.bob = users.create_user(self.store, "Bob", users.ROLE_USER)
        self.heat = titles.create_title(self.store, {"title": "Heat"}, None, 1000)
        self.alien = titles.create_title(self.store, {"title": "Alien"}, None, 1000)
        user_state.set_state(self.store, self.alice.id, self.heat["id"], {"status": "watched", "rating": 9}, None, self.alice.id)
        user_state.set_state(self.store, self.alice.id, self.alien["id"], {"status": "queue", "heart": True}, None, self.alice.id)
        # Bob has his own word on Alien: a copy never replaces it.
        user_state.set_state(self.store, self.bob.id, self.alien["id"], {"status": "dropped"}, None, self.bob.id)
        playlists.create_playlist(self.store, self.alice.id, "Friday nights", [self.heat["id"]])
        suggestions.create_list(self.store, self.alice.id, "Like Heat", [{"ref": "cat:Ronin", "note": "same director"}])
        self.view = views.create_view(self.store, self.alice.id, {"name": "Unwatched", "screen": "library", "query": "status:queue"})
        verdicts.set_verdict(self.store, self.alice.id, "Ronin", "seen")
        prefs.save_prefs(self.store, self.alice.id, {"default_view": {"library": self.view["id"]}, "ui": {"dense": True}})

    def copy(self, dry_run: bool = False, clash: str = "") -> dict[str, user_data.PartReport]:
        report = user_data.copy_user_data(self.store, self.bob.id, self.alice.id, None, user_data.CopyOptions(on_name_clash=clash, dry_run=dry_run))
        return {part.name: part for part in report.parts} | {part.name: part for part in report.not_copied}

    def state(self, user_id: int, title_id: str) -> dict:
        return self.store.get(BUCKET_USER_STATE, user_state.key(user_id, title_id)) or {}

    def test_the_parts_and_what_stays_behind(self) -> None:
        names = [part.name for part in user_data.all_parts()]
        self.assertEqual(names, ["themes", "states", "playlists", "suggestions", "views", "verdicts", "prefs", "titles", "types", "sources", "library_history"])

    def test_a_dry_run_counts_and_keeps_nothing(self) -> None:
        parts = self.copy(dry_run=True)
        self.assertEqual((parts["states"].copied, parts["states"].skipped), (1, 1))
        self.assertEqual(parts["states"].clashes, ["Alien"])
        self.assertEqual([parts[name].copied for name in ("playlists", "suggestions", "views", "verdicts", "prefs")], [1, 1, 1, 1, 1])
        self.assertEqual(self.state(self.bob.id, self.heat["id"]), {})
        self.assertEqual(playlists.list_playlists(self.store, self.bob.id), [])

    def test_a_copy_points_at_the_same_titles_and_keeps_bobs_own(self) -> None:
        before = current(self.store)
        self.copy()
        heat = self.state(self.bob.id, self.heat["id"])
        self.assertEqual((heat["status"], heat["rating"], heat["user_id"]), ("watched", 9, self.bob.id))
        self.assertGreater(heat["rev"], before)
        self.assertEqual(self.state(self.bob.id, self.alien["id"])["status"], "dropped")
        self.assertEqual(playlists.list_playlists(self.store, self.bob.id)[0]["items"], [self.heat["id"]])
        self.assertEqual(suggestions.list_lists(self.store, self.bob.id)[0]["name"], "Like Heat")
        copied_view = views.list_views(self.store, self.bob.id)[0]
        self.assertNotEqual(copied_view["id"], self.view["id"])
        self.assertEqual(verdicts.get_verdicts(self.store, self.bob.id)["Ronin"]["v"], "seen")
        self.assertEqual(prefs.get_prefs(self.store, self.bob.id)["default_view"], {"library": copied_view["id"]})

    def test_merge_fills_in_only_what_bob_left_empty(self) -> None:
        parts = self.copy(clash=user_data.CLASH_MERGE)
        self.assertEqual(parts["states"].merged, 1)
        alien = self.state(self.bob.id, self.alien["id"])
        self.assertEqual((alien["status"], alien["heart"]), ("dropped", True))

    def test_a_mirror_follows_and_empties_a_cleared_state(self) -> None:
        mirror = mirrors.create_mirror(self.store, self.alice.id, self.bob.id, False, "", None)
        mirrors.sync_mirror(self.store, mirror.id)
        self.assertEqual(self.state(self.bob.id, self.heat["id"])["rating"], 9)
        self.assertEqual(self.state(self.bob.id, self.alien["id"])["status"], "dropped")
        self.assertEqual(verdicts.get_verdicts(self.store, self.bob.id)["Ronin"]["v"], "seen")
        user_state.set_state(self.store, self.alice.id, self.heat["id"], {"rating": 7}, None, self.alice.id)
        verdicts.set_verdict(self.store, self.alice.id, "Ronin", None)
        mirrors.sync_mirror(self.store, mirror.id)
        self.assertEqual(self.state(self.bob.id, self.heat["id"])["rating"], 7)
        self.assertNotIn("Ronin", verdicts.get_verdicts(self.store, self.bob.id))
        user_state.set_state(self.store, self.alice.id, self.heat["id"], dict(normalize.STATE_EMPTY), None, self.alice.id)
        mirrors.sync_mirror(self.store, mirror.id)
        self.assertIsNone(self.state(self.bob.id, self.heat["id"])["status"])
        self.assertIsNone(self.state(self.bob.id, self.heat["id"])["rating"])
