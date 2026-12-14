"""Web lists: RetroFlix list pages read into catalogue rows, imported lists
offered as Discover topics, and a listed film joining the Wikipedia film of
the same name and year instead of standing beside it."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.discover import catalogue, weblists

CARD = (
    '<article id="post-{n}" class="dynamic-content-template post-{n} watch {classes}">'
    '<a class="gb-element-4f9ab10b watch-card" href="https://retroflix.org/watch/{slug}/">'
    '<img class="watch-card-blur" src="https://retroflix.org/wp-content/uploads/{slug}.webp" alt="{title} ({year}) Cover" />'
    '<img class="watch-card-image" src="https://retroflix.org/wp-content/uploads/{slug}.webp" alt="{title} ({year}) Cover" />'
    '<div class="watch-card-overlay"><h3 class="gb-text">{title}</h3></div>'
    "</a></article>"
)


def page(cards: list[dict], next_url: str = "") -> str:
    body = "".join(CARD.format(n=index, **card) for index, card in enumerate(cards))
    more = f'<a class="next page-numbers" href="{next_url}">Next</a>' if next_url else ""
    return f"<html><head><title>Old Romance Movies - Watch on RetroFlix</title></head><body><h1 class=\"page-title\">Old Romance Movies</h1>{body}{more}</body></html>"


TWIN = {"slug": "bride-talk-abc", "title": "Bride Talk", "year": 1940,
        "classes": "genre-romance genre-comedy director-jane-doe country-united-states"}
ALONE = {"slug": "lost-reel-xyz", "title": "Lost Reel &amp; Co", "year": 1931,
         "classes": "genre-sci-fi genre-film-noir"}


class ParseTest(unittest.TestCase):
    def test_a_card_becomes_a_row(self) -> None:
        rows = weblists.parse_page(page([TWIN, ALONE]))
        self.assertEqual([row["title"] for row in rows], ["Bride Talk", "Lost Reel & Co"])
        first = rows[0]
        self.assertEqual(first["year"], 1940)
        self.assertEqual(first["director"], "Jane Doe")
        self.assertEqual(first["genreText"], "Romance, Comedy")
        self.assertEqual(first["watch"], "https://retroflix.org/watch/bride-talk-abc/")
        self.assertEqual(rows[1]["genreText"], "Science Fiction, Film Noir")

    def test_title_and_next_page(self) -> None:
        text = page([TWIN], "https://retroflix.org/genre/romance/page/2/")
        self.assertEqual(weblists.page_title(text), "Old Romance Movies")
        self.assertEqual(weblists.next_page(text), "https://retroflix.org/genre/romance/page/2/")
        self.assertEqual(weblists.next_page(page([TWIN])), "")

    def test_addresses(self) -> None:
        self.assertEqual(weblists.normalize_url("retroflix.org/genre/romance/page/4/"),
                         ("https://retroflix.org/genre/romance/", "rf-genre-romance"))
        with self.assertRaisesRegex(ValueError, "unsupported_site"):
            weblists.normalize_url("https://example.com/genre/romance/")
        with self.assertRaisesRegex(ValueError, "not_a_list"):
            weblists.normalize_url("https://retroflix.org/watch/never-say-die-8dn/")

    def test_the_direct_link_is_read_from_the_watch_page(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        before = catalogue.LISTS_DIR
        self.addCleanup(catalogue.configure, before)
        catalogue.configure(Path(folder.name))
        watch = ('<a href="https://archive.org/details/never-say-die-1939_202507">x</a>'
                 '<script>{"src":"https:\\/\\/archive.org\\/download\\/never-say-die-1939_202507\\/Never%20Say%20Die%20%281939%29.mp4"}</script>')
        with mock.patch.object(weblists, "fetch_text", return_value=watch) as fetched:
            link = weblists.direct_link("https://retroflix.org/watch/never-say-die-8dn/")
            again = weblists.direct_link("https://retroflix.org/watch/never-say-die-8dn/")
        self.assertEqual(link["file"], "https://archive.org/download/never-say-die-1939_202507/Never%20Say%20Die%20%281939%29.mp4")
        self.assertEqual(link["item"], "https://archive.org/details/never-say-die-1939_202507")
        self.assertEqual(again, link)
        self.assertEqual(fetched.call_count, 1)


class ImportTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        before = catalogue.LISTS_DIR
        self.addCleanup(catalogue.configure, before)
        self.lists = Path(folder.name)
        catalogue.configure(self.lists)
        (self.lists / "raw").mkdir()
        rows = [{"title": "Bride Talk", "year": 1940, "article": "Bride Talk (film)", "genres": ["Romance"]}]
        wiki = {"page": "p", "title": "p", "set": "american", "topic": "", "year": 1940, "rows": rows}
        (self.lists / "raw" / "american-1940.json").write_text(json.dumps(wiki), encoding="utf-8")

    def test_an_imported_list_is_a_topic_and_joins_wikipedias_film(self) -> None:
        entry = weblists.add("https://retroflix.org/genre/romance/")
        pages = {"https://retroflix.org/genre/romance/": page([TWIN], "https://retroflix.org/genre/romance/page/2/"),
                 "https://retroflix.org/genre/romance/page/2/": page([ALONE])}
        with mock.patch.object(weblists, "fetch_text", side_effect=lambda url, **_: pages[url]), \
                mock.patch.object(weblists, "PAGE_PAUSE", 0):
            rows = weblists.fetch_list(entry["id"])
        self.assertEqual(len(rows), 2)
        saved = weblists.get(entry["id"])
        self.assertEqual((saved["films"], saved["pages"], saved["label"]), (2, 2, "RetroFlix: Old Romance Movies"))
        self.assertIn(entry["id"], catalogue.source_catalogue()["topics"][-1]["id"])

        catalogue.rebuild()
        films = catalogue.query(topic=entry["id"])["films"]
        self.assertEqual(sorted(film["title"] for film in films), ["Bride Talk", "Lost Reel & Co"])
        twin = next(film for film in films if film["title"] == "Bride Talk")
        self.assertEqual(twin["article"], "Bride Talk (film)")
        self.assertEqual(twin["watch"], "https://retroflix.org/watch/bride-talk-abc/")
        self.assertEqual(catalogue.coverage()["films"], 2)

        self.assertTrue(weblists.remove(entry["id"]))
        catalogue.rebuild()
        self.assertEqual(catalogue.query(topic=entry["id"])["films"], [])
        self.assertEqual(catalogue.coverage()["films"], 1)

    def test_cartoons_are_kept_apart_unless_chosen(self) -> None:
        toon = {"slug": "popeye-u3i", "title": "Popeye the Sailor", "year": 1933,
                "classes": "genre-animation genre-short cartoon-series-popeye-the-sailor watch-type-cartoons"}
        shared = dict(TWIN, classes="genre-animation cartoon-series-one-shot-terrytoons")
        entry = weblists.add("https://retroflix.org/cartoons/")
        self.assertTrue(entry["isolated"])
        with mock.patch.object(weblists, "fetch_text", return_value=page([toon, shared])), \
                mock.patch.object(weblists, "PAGE_PAUSE", 0):
            rows = weblists.fetch_list(entry["id"])
        self.assertEqual(rows[0]["series"], "Popeye The Sailor")
        self.assertNotIn("series", rows[1])
        # A genre list carrying the same cartoon does not bring it out.
        romance = weblists.add("https://retroflix.org/genre/romance/")
        with mock.patch.object(weblists, "fetch_text", return_value=page([toon])), \
                mock.patch.object(weblists, "PAGE_PAUSE", 0):
            weblists.fetch_list(romance["id"])
        catalogue.rebuild()
        everything = sorted(film["title"] for film in catalogue.query()["films"])
        # Bride Talk is also a Wikipedia film, so it stays; the cartoon does not.
        self.assertEqual(everything, ["Bride Talk"])
        chosen = sorted(film["title"] for film in catalogue.query(topic=entry["id"])["films"])
        self.assertEqual(chosen, ["Bride Talk", "Popeye the Sailor"])
        self.assertEqual(len(catalogue.query(topic=entry["id"], text="popeye")["films"]), 1)

    def test_the_shipped_lists_can_be_fetched_from_scratch(self) -> None:
        from app.jobs.harvest_job import HARVEST
        with mock.patch.object(catalogue.HARVESTER, "start") as start:
            HARVEST.start("retroflix")
        ids = start.call_args.args[3]
        self.assertEqual(len(ids), len(weblists.DEFAULT_LISTS))
        self.assertIn("rf-genre-romance", ids)
        self.assertTrue(weblists.get("rf-cartoons")["isolated"])
        self.assertNotIn("rf-genre-horror", ids)
        # Seeding again adds nothing.
        self.assertEqual(weblists.seed_defaults(), ids)


if __name__ == "__main__":
    unittest.main()
