"""Web lists: film lists from other sites, imported into the Discover catalogue.

An imported list is a topic, like the Wikipedia articles in catalogue.TOPICS:
its films get the list's id in their topics, so the Topic filter offers it,
and a film Wikipedia already knows is folded into that film rather than
shown twice (catalogue._merge_year matches by title and year).

The lists are kept in <lists>/weblists.json; each fetch is archived like any
other page (raw/web-<id>.json), so a rebuild never needs the network.

Only RetroFlix (retroflix.org) is read for now: its genre, year, collection
and other archive pages all draw the same film cards, 30 to a page.
"""
from __future__ import annotations

import html
import re
import threading
import time
import urllib.parse
from pathlib import Path

from app.discover import catalogue
from app.providers.compat import fetch_text, log

SET_ID = "web"
MAX_PAGES = 150
PAGE_PAUSE = 0.5                     # seconds between pages of one list
MAX_LISTS = 100

_LOCK = threading.Lock()


def _path() -> Path:
    return catalogue.LISTS_DIR / "weblists.json"


def load() -> list[dict]:
    data = catalogue._read_json(_path(), [])
    return [entry for entry in data if isinstance(entry, dict) and entry.get("id")] if isinstance(data, list) else []


def _save(lists: list[dict]) -> None:
    catalogue._write_json(_path(), lists)


def get(list_id: str) -> dict | None:
    return next((entry for entry in load() if entry["id"] == list_id), None)


# --------------------------------------------------------------------------
# addresses
# --------------------------------------------------------------------------

RETROFLIX_HOSTS = {"retroflix.org", "www.retroflix.org"}
PAGED = re.compile(r"/page/\d+/?$")


# Lists of cartoons and shorts run to thousands of seven-minute films. They are
# kept apart: their films are left out of Discover unless the list itself is
# the topic chosen, so they never crowd the feature films.
ISOLATED_PATHS = ("/cartoons/", "/genre/animation/", "/genre/short/")


def is_isolated(entry: dict) -> bool:
    if "isolated" in entry:
        return bool(entry["isolated"])
    path = urllib.parse.urlsplit(entry.get("url") or "").path
    return path in ISOLATED_PATHS


def isolated_ids() -> set[str]:
    return {item["id"] for item in load() if is_isolated(item)}


def normalize_url(address: str) -> tuple[str, str]:
    """(canonical address, list id) for a list page, or ValueError.

    The first page of the list, whichever page was pasted, so the same list
    pasted twice is the same list.
    """
    address = (address or "").strip()
    if address and "://" not in address:
        address = "https://" + address
    parts = urllib.parse.urlsplit(address)
    host = (parts.hostname or "").lower()
    if host not in RETROFLIX_HOSTS:
        raise ValueError("unsupported_site")
    path = PAGED.sub("/", parts.path or "/")
    if not path.endswith("/"):
        path += "/"
    if path.startswith("/watch/"):
        raise ValueError("not_a_list")
    slug = re.sub(r"[^a-z0-9]+", "-", path.lower()).strip("-") or "home"
    return f"https://retroflix.org{path}", f"rf-{slug}"[:80]


# --------------------------------------------------------------------------
# reading a RetroFlix page
# --------------------------------------------------------------------------

CARD = re.compile(
    r'<article\b[^>]*\bclass="([^"]*)"[^>]*>\s*'
    r'<a\b[^>]*\bclass="[^"]*\bwatch-card\b[^"]*"[^>]*\bhref="([^"]+)"[^>]*>'
    r'(.*?)</a>', re.S)
IMG = re.compile(r'<img\b[^>]*\bsrc="([^"]+)"[^>]*\balt="([^"]*)"', re.S)
HEADING = re.compile(r"<h3\b[^>]*>(.*?)</h3>", re.S)
ALT_YEAR = re.compile(r"\((\d{4})\)\s*(?:Cover)?\s*$")
NEXT = re.compile(r'<a\b[^>]*\bclass="next page-numbers"[^>]*\bhref="([^"]+)"')
NEXT_ALT = re.compile(r'<a\b[^>]*\bhref="([^"]+)"[^>]*\bclass="next page-numbers"')
H1 = re.compile(r"<h1\b[^>]*>(.*?)</h1>", re.S)
TITLE = re.compile(r"<title>(.*?)</title>", re.S)
TAGS = re.compile(r"<[^>]+>")

# Slugs whose words are not simply capitalised.
GENRE_NAMES = {"sci-fi": "Science Fiction", "film-noir": "Film Noir",
               "talk-show": "Talk Show"}


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(TAGS.sub("", text or ""))).strip()


def _words(slug: str) -> str:
    return " ".join(part.capitalize() for part in slug.split("-") if part)


def page_title(page: str) -> str:
    found = H1.search(page) or TITLE.search(page)
    title = _clean(found.group(1)) if found else ""
    return re.sub(r"\s*[-–|]\s*Watch on RetroFlix\s*$", "", title, flags=re.I)


def next_page(page: str) -> str:
    found = NEXT.search(page) or NEXT_ALT.search(page)
    return html.unescape(found.group(1)) if found else ""


def parse_page(page: str) -> list[dict]:
    """The films on one list page, as catalogue rows."""
    rows = []
    for classes, href, inner in CARD.findall(page):
        tokens = classes.split()
        heading = HEADING.search(inner)
        image = IMG.search(inner)
        alt = html.unescape(image.group(2)) if image else ""
        title = _clean(heading.group(1)) if heading else ""
        if not title and alt:
            title = re.sub(r"\s*\(\d{4}\)\s*(?:Cover)?\s*$", "", alt).strip()
        if not title:
            continue
        year_match = ALT_YEAR.search(alt)
        year = int(year_match.group(1)) if year_match else None
        genres = [GENRE_NAMES.get(t[6:], _words(t[6:])) for t in tokens if t.startswith("genre-")]
        directors = [_words(t[9:]) for t in tokens if t.startswith("director-")]
        countries = [_words(t[8:]) for t in tokens if t.startswith("country-")]
        # A cartoon's series (Looney Tunes, Popeye the Sailor); "one-shot"
        # series are a studio's stand-alone cartoons, not a series.
        series = [_words(t[15:]) for t in tokens
                  if t.startswith("cartoon-series-") and not t.startswith("cartoon-series-one-shot")]
        notes = []
        if series:
            notes.append("Series: " + series[0])
        if countries:
            notes.append("Country: " + ", ".join(countries))
        cover = html.unescape(image.group(1)) if image else ""
        row = catalogue._row("", title, year=year, genreText=", ".join(genres),
                             director=", ".join(directors[:2]),
                             notes="; ".join(notes))
        if series:
            row["series"] = series[0]
        row["watch"] = html.unescape(href)
        if cover.startswith("https://"):
            row["cover"] = cover
        rows.append(row)
    return rows


# --------------------------------------------------------------------------
# fetching a list
# --------------------------------------------------------------------------

def fetch_list(list_id: str, should_stop=lambda: False, progress=lambda note: None) -> list[dict]:
    """Every page of one list, archived as one raw page, and its record updated."""
    entry = get(list_id)
    if not entry:
        return []
    address = entry["url"]
    rows: list[dict] = []
    seen_pages: set[str] = set()
    seen_films: set[str] = set()
    label = entry.get("label") or ""
    pages = 0
    while address and address not in seen_pages and pages < MAX_PAGES:
        if should_stop():
            break
        seen_pages.add(address)
        progress(f"{label or entry['url']} — page {pages + 1}")
        page = fetch_text(address, timeout=20, limit=2_000_000)
        if not page:
            if pages == 0:
                raise RuntimeError(f"could not read {address}")
            break
        pages += 1
        if pages == 1 and not entry.get("label"):
            label = "RetroFlix: " + (page_title(page) or entry["url"])
        for row in parse_page(page):
            if row["watch"] in seen_films:
                continue
            seen_films.add(row["watch"])
            rows.append(row)
        address = next_page(page)
        if address:
            time.sleep(PAGE_PAUSE)
    if not rows:
        return []
    catalogue._archive(entry["url"], SET_ID, 0, 0, label, rows, topic=list_id)
    # The archive names Wikipedia as the page; this one is not.
    raw = catalogue.load_raw(SET_ID, 0, list_id) or {}
    raw["url"] = entry["url"]
    catalogue._write_json(catalogue.RAW_DIR / f"{catalogue.raw_name(SET_ID, 0, list_id)}.json", raw)
    with _LOCK:
        lists = load()
        for item in lists:
            if item["id"] == list_id:
                item["label"] = item.get("label") or label
                item["films"] = len(rows)
                item["pages"] = pages
                item["fetchedAt"] = catalogue.now_iso()
        _save(lists)
    log(f"weblists: {label} — {len(rows)} films from {pages} pages")
    return rows


# --------------------------------------------------------------------------
# the list of lists
# --------------------------------------------------------------------------

# The RetroFlix lists this app ships with: what "Re-download RetroFlix lists"
# on the Jobs screen fetches on a server that has never imported them, so a
# fresh install can rebuild the same catalogue. Horror is left out on purpose.
DEFAULT_LISTS = (
    "https://retroflix.org/genre/romance/",
    "https://retroflix.org/genre/drama/",
    "https://retroflix.org/genre/film-noir/",
    "https://retroflix.org/genre/comedy/",
    "https://retroflix.org/genre/mystery/",
    "https://retroflix.org/genre/thriller/",
    "https://retroflix.org/genre/crime/",
    "https://retroflix.org/genre/western/",
    "https://retroflix.org/genre/sci-fi/",
    "https://retroflix.org/genre/war/",
    "https://retroflix.org/genre/adventure/",
    "https://retroflix.org/genre/family/",
    "https://retroflix.org/genre/musical/",
    "https://retroflix.org/genre/action/",
    "https://retroflix.org/genre/fantasy/",
    "https://retroflix.org/cartoons/",
)


def seed_defaults() -> list[str]:
    """Add any of DEFAULT_LISTS not already imported; every list's id, in order."""
    for address in DEFAULT_LISTS:
        try:
            add(address)
        except ValueError:
            break
    return [entry["id"] for entry in load()]


def add(address: str, label: str = "") -> dict:
    url, list_id = normalize_url(address)
    with _LOCK:
        lists = load()
        existing = next((item for item in lists if item["id"] == list_id), None)
        if existing:
            return existing
        if len(lists) >= MAX_LISTS:
            raise ValueError("too_many_lists")
        entry = {"id": list_id, "url": url, "label": label.strip()[:120],
                 "site": "retroflix", "addedAt": catalogue.now_iso(),
                 "fetchedAt": "", "films": 0, "pages": 0}
        entry["isolated"] = is_isolated({"url": url})
        lists.append(entry)
        _save(lists)
        return entry


def remove(list_id: str) -> bool:
    with _LOCK:
        lists = load()
        kept = [item for item in lists if item["id"] != list_id]
        if len(kept) == len(lists):
            return False
        _save(kept)
    raw = catalogue.RAW_DIR / f"{catalogue.raw_name(SET_ID, 0, list_id)}.json"
    raw.unlink(missing_ok=True)
    return True


def rename(list_id: str, label: str) -> dict | None:
    with _LOCK:
        lists = load()
        for item in lists:
            if item["id"] == list_id:
                item["label"] = label.strip()[:120] or item.get("label", "")
                _save(lists)
                return item
    return None


def topics() -> dict[str, dict]:
    """The imported lists, shaped like catalogue.TOPICS entries."""
    return {item["id"]: {"page": item["url"], "label": item.get("label") or item["url"],
                         "note": f"{item.get('films', 0)} films from {item['url']}",
                         "web": True, "isolated": is_isolated(item)}
            for item in load()}


# --------------------------------------------------------------------------
# the direct link: where a RetroFlix film actually plays from
# --------------------------------------------------------------------------

ARCHIVE_FILE = re.compile(r"https:(?:\\/|/){2}archive\.org(?:\\/|/)download(?:\\/|/)[^\"'\s<>]+?\.(?:mp4|m4v|webm|ogv|mkv|avi)")
ARCHIVE_ITEM = re.compile(r"https://archive\.org/details/[A-Za-z0-9._-]+")
_DIRECT_LOCK = threading.Lock()


def _direct_path() -> Path:
    return catalogue.LISTS_DIR / "weblinks.json"


def is_watch_url(address: str) -> bool:
    parts = urllib.parse.urlsplit(address or "")
    return (parts.scheme == "https" and (parts.hostname or "").lower() in RETROFLIX_HOSTS
            and parts.path.startswith("/watch/"))


def direct_link(watch_url: str) -> dict:
    """{"file": the archive.org video, "item": its archive.org page}, read
    from the film's RetroFlix page once and remembered after that."""
    if not is_watch_url(watch_url):
        raise ValueError("not_a_watch_page")
    with _DIRECT_LOCK:
        known = catalogue._read_json(_direct_path(), {})
        known = known if isinstance(known, dict) else {}
        if watch_url in known:
            return known[watch_url]
    page = fetch_text(watch_url, timeout=20, limit=2_000_000)
    if not page:
        raise RuntimeError("unreadable")
    found = ARCHIVE_FILE.search(page)
    item = ARCHIVE_ITEM.search(page)
    link = {"file": found.group(0).replace("\\/", "/") if found else "",
            "item": item.group(0) if item else ""}
    if link["file"] or link["item"]:
        with _DIRECT_LOCK:
            known = catalogue._read_json(_direct_path(), {})
            known = known if isinstance(known, dict) else {}
            known[watch_url] = link
            catalogue._write_json(_direct_path(), known)
    return link
