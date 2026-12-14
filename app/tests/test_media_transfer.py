"""MediaTracker's parts of moving an account to another instance
(app/models/media_user_data.py, spec AUTH-79..89, INST-42..46): states and
verdicts and prefs move, and the titles a state, a playlist or a suggestion
list holds are found again in the other instance's library, or added to it.
Uses the app's own parts, as test_media_user_data does."""
from __future__ import annotations

from typing import Any

from app.core.db import BUCKET_TITLES, BUCKET_TYPES, BUCKET_USER_STATE
from app.models import media_user_data, playlists, prefs, suggestions, titles, user_data, user_state, users, verdicts, views
from app.models.transfer import BadBundleError
from app.models.user_data import CopyOptions, IDMap
from app.tests.route_support import RoutesTestCase


class MediaTransfer(RoutesTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(media_user_data.set_library_limit, media_user_data._max_titles)
        other, self.target, _canary = self.second_instance("Target")
        self.to_iid = other.iid
        self.alice = users.create_user(self.store, "Alice", users.ROLE_USER)
        self.bob = users.create_user(self.store, "Bob", users.ROLE_USER)

        self.heat = self.add(self.store, "Heat", 1995, self.alice, imdb_id="tt0113277", tags=["crime"], notes="my own note")
        self.alien = self.add(self.store, "Alien", 1979, self.bob, tags=["scifi"], notes="bob's note", poster_url="https://example.org/alien.jpg")
        self.ronin = self.add(self.store, "Ronin", 1998, self.bob, tags=["bob-tag"], notes="bob's other note")
        self.radio = self.add(self.store, "Radio Hour", 2001, self.alice, type="radio-drama")
        self.gone = self.add(self.store, "Gone", 1990, self.alice)
        types_record = {"id": "radio-drama", "label": "Radio drama", "icon": "mic", "lookup": "other", "position": 5, "builtin": False, "deleted_at": None, "deleted_by": None}
        self.store.put(BUCKET_TYPES, "radio-drama", types_record)

        for title, fields in (
            (self.heat, {"status": "watched", "rating": 9, "heart": True}),
            (self.alien, {"status": "queue", "note": "tonight"}),
            (self.radio, {"status": "watching"}),
            (self.gone, {"status": "watched"}),
        ):
            user_state.set_state(self.store, self.alice.id, title["id"], fields, None, self.alice.id)
        titles.delete_title(self.store, self.gone["id"], self.alice.id)
        # Ronin has no state of Alice's: it is in her playlist only.
        playlists.create_playlist(self.store, self.alice.id, "Friday nights", [self.heat["id"], self.ronin["id"], self.alien["id"]])
        suggestions.create_list(self.store, self.alice.id, "Like Heat", [{"ref": "cat:Ronin", "note": "same director"}, {"ref": self.ronin["id"], "note": "in the library"}])
        self.view = views.create_view(self.store, self.alice.id, {"name": "Unwatched", "screen": "library", "query": "status:queue"})
        verdicts.set_verdict(self.store, self.alice.id, "Collateral", "seen")
        prefs.save_prefs(self.store, self.alice.id, {"default_view": {"library": self.view["id"]}, "ui": {"dense": True}})

        # The other instance already has Alien, under its own id and with its
        # own notes, and nothing else.
        self.their_alien = self.add(self.target, "Alien", 1979, None, notes="the other family's note")

    def add(self, store: Any, name: str, year: int, adder: Any, **fields: Any) -> dict[str, Any]:
        return titles.create_title(store, {"title": name, "year": year, **fields}, adder.id if adder else None, 1000)

    def move(self, user_id: int, **body: Any) -> tuple[int, Any]:
        path = f"/api/owner/instances/{self.iid}/users/{user_id}/move"
        cookie = self.control_cookie
        return self.call("POST", path, cookie=cookie, body={"to_iid": self.to_iid, "csrf_token": self.csrf(cookie), **body})

    def part(self, reply: Any, name: str) -> dict[str, Any]:
        [found] = [each for each in reply["parts"] if each["name"] == name]
        return found

    def live(self, store: Any) -> dict[str, dict[str, Any]]:
        return {record["title"]: record for _key, record in store.all(BUCKET_TITLES) if record.get("deleted_at") is None}

    def states(self, store: Any, user_id: int) -> dict[str, dict[str, Any]]:
        names = {record["id"]: record["title"] for _key, record in store.all(BUCKET_TITLES)}
        return {names[state["title_id"]]: state for _key, state in store.all(BUCKET_USER_STATE) if state["user_id"] == user_id}

    def test_the_media_parts_move_and_nothing_is_left_not_transferred(self) -> None:
        status, reply = self.move(self.alice.id, dry_run=True)
        self.assertEqual(status, 200, reply)
        moving = [each["name"] for each in reply["parts"]]
        self.assertEqual(moving, ["themes", "states", "playlists", "suggestions", "views", "verdicts", "prefs"])
        self.assertEqual(sorted(each["name"] for each in reply["not_transferred"]), ["library_history", "sources", "titles", "types"])

    def test_a_move_finds_titles_adds_the_missing_and_remaps_what_points_at_them(self) -> None:
        before = len(self.live(self.target))
        status, reply = self.move(self.alice.id)
        self.assertEqual(status, 200, reply)
        [made] = [user for user in users.list_users(self.target) if user.display_name == "Alice"]
        states = self.part(reply, "states")
        # Heat, Alien and Radio Hour; the deleted title's state stays behind.
        self.assertEqual((states["imported"], states["skipped"]), (3, 0))

        library = self.live(self.target)
        # Alien was found, not added again, and its own notes are untouched.
        self.assertEqual(library["Alien"]["id"], self.their_alien["id"])
        self.assertEqual(library["Alien"]["notes"], "the other family's note")
        self.assertEqual(sorted(library), ["Alien", "Heat", "Radio Hour", "Ronin"])
        self.assertEqual(len(library), before + 3)
        mine = self.states(self.target, made.id)
        self.assertEqual(sorted(mine), ["Alien", "Heat", "Radio Hour"])
        self.assertEqual((mine["Heat"]["status"], mine["Heat"]["rating"], mine["Heat"]["heart"]), ("watched", 9, True))
        self.assertEqual(mine["Alien"]["note"], "tonight")
        self.assertEqual(mine["Heat"]["user_id"], made.id)

        # What Alice added keeps its tags and notes; what Bob added brings
        # only its facts.
        self.assertEqual((library["Heat"]["tags"], library["Heat"]["notes"], library["Heat"]["added_by"]), (["crime"], "my own note", made.id))
        self.assertEqual((library["Ronin"]["tags"], library["Ronin"]["notes"]), ([], ""))
        self.assertEqual(library["Heat"]["imdb_id"], "tt0113277")
        # A type the family made up comes with its titles.
        self.assertEqual(library["Radio Hour"]["type"], "radio-drama")
        self.assertEqual(self.target.get(BUCKET_TYPES, "radio-drama")["label"], "Radio drama")

        # The playlist and the suggestion list point at the target's ids.
        [playlist] = playlists.list_playlists(self.target, made.id)
        self.assertEqual(playlist["items"], [library["Heat"]["id"], library["Ronin"]["id"], library["Alien"]["id"]])
        [suggested] = suggestions.list_lists(self.target, made.id)
        self.assertEqual([(item["ref"], item["note"]) for item in suggested["items"]], [("cat:Ronin", "same director"), (library["Ronin"]["id"], "in the library")])
        [view] = views.list_views(self.target, made.id)
        self.assertEqual(prefs.get_prefs(self.target, made.id)["default_view"], {"library": view["id"]})
        self.assertEqual(prefs.get_prefs(self.target, made.id)["ui"], {"dense": True})
        self.assertEqual(verdicts.get_verdicts(self.target, made.id)["Collateral"]["v"], "seen")

        # The source: the account and everything of its own went, the family's
        # library stayed as it was.
        self.assertIsNone(users.get_user(self.store, self.alice.id))
        self.assertEqual(self.states(self.store, self.alice.id), {})
        self.assertEqual(playlists.list_playlists(self.store, self.alice.id), [])
        self.assertEqual(suggestions.list_lists(self.store, self.alice.id), [])
        self.assertEqual(views.list_views(self.store, self.alice.id), [])
        self.assertEqual(verdicts.get_verdicts(self.store, self.alice.id), {})
        self.assertEqual(prefs.get_prefs(self.store, self.alice.id), {"cards": {}, "last_query": {}, "default_view": {}, "ui": {}})
        self.assertEqual(sorted(self.live(self.store)), ["Alien", "Heat", "Radio Hour", "Ronin"])
        self.assertEqual(self.live(self.store)["Heat"]["notes"], "my own note")

    def test_a_dry_run_adds_no_title_and_keeps_nothing(self) -> None:
        library = dict(self.live(self.target))
        status, reply = self.move(self.alice.id, dry_run=True)
        self.assertEqual(status, 200, reply)
        self.assertEqual(self.part(reply, "states")["imported"], 3)
        self.assertEqual(self.live(self.target), library)
        self.assertIsNone(self.target.get(BUCKET_TYPES, "radio-drama"))
        self.assertEqual(self.target.all(BUCKET_USER_STATE), [])
        self.assertIsNotNone(users.get_user(self.store, self.alice.id))

    def test_into_an_account_that_has_its_own_marks_they_win(self) -> None:
        there = users.create_user(self.target, "Alice too", users.ROLE_USER)
        user_state.set_state(self.target, there.id, self.their_alien["id"], {"status": "dropped"}, None, there.id)
        status, reply = self.move(self.alice.id, into_user_id=there.id, keep_source=True)
        self.assertEqual(status, 200, reply)
        states = self.part(reply, "states")
        self.assertEqual((states["imported"], states["skipped"], states["clashes"]), (2, 1, ["Alien"]))
        mine = self.states(self.target, there.id)
        self.assertEqual((mine["Alien"]["status"], mine["Alien"]["note"]), ("dropped", ""))
        self.assertIsNotNone(users.get_user(self.store, self.alice.id))
        # Run again with merge: the empty note is filled in, the status stays.
        status, reply = self.move(self.alice.id, into_user_id=there.id, keep_source=True, on_name_clash="merge")
        self.assertEqual(status, 200, reply)
        self.assertEqual(self.part(reply, "states")["merged"], 1)
        mine = self.states(self.target, there.id)
        self.assertEqual((mine["Alien"]["status"], mine["Alien"]["note"]), ("dropped", "tonight"))

    def test_a_full_library_skips_what_it_cannot_add_and_says_so(self) -> None:
        media_user_data.set_library_limit(lambda: 2)  # Alien is there; room for one more
        status, reply = self.move(self.alice.id, keep_source=True)
        self.assertEqual(status, 200, reply)
        states = self.part(reply, "states")
        self.assertEqual((states["imported"], states["skipped"]), (2, 1))
        self.assertEqual(len(self.live(self.target)), 2)
        [made] = [user for user in users.list_users(self.target) if user.display_name == "Alice"]
        # Items whose title could not be added leave the list.
        [playlist] = playlists.list_playlists(self.target, made.id)
        self.assertEqual(len(playlist["items"]), len(set(playlist["items"])))
        self.assertLessEqual(len(playlist["items"]), 2)

    def test_a_title_is_matched_only_when_it_is_certain(self) -> None:
        # Same name, other year: a remake, not the same film.
        self.add(self.target, "Heat", 1986, None)
        status, reply = self.move(self.alice.id, keep_source=True)
        self.assertEqual(status, 200, reply)
        heats = [record for _key, record in self.target.all(BUCKET_TITLES) if record["title"] == "Heat"]
        self.assertEqual(sorted(record["year"] for record in heats), [1986, 1995])

    def test_a_malformed_line_is_a_bad_bundle(self) -> None:
        for part, line in (
            (media_user_data.import_states, {"state": 5}),
            (media_user_data.import_states, {"state": {"status": "watched"}, "title": {"id": "x1", "fields": {"title": ""}}}),
            (media_user_data.import_states, {"state": {"status": "watched"}, "title": {"id": "x1"}}),
            (media_user_data.import_verdicts, {"key": "Heat", "v": "loved"}),
            (media_user_data.import_prefs, {"prefs": []}),
        ):
            with self.subTest(part=part.__name__, line=line):
                with self.target.transaction() as tx:
                    there = users.create_user_tx(tx, "Pat", users.ROLE_USER)
                    with self.assertRaises(BadBundleError):
                        part(tx, there, iter([line]), IDMap(), CopyOptions())

    def test_the_parts_are_registered_with_both_halves(self) -> None:
        for part in user_data.all_parts():
            if part.name in ("titles", "types", "sources", "library_history"):
                self.assertFalse(part.transferable(), part.name)
            else:
                self.assertTrue(part.transferable(), part.name)
