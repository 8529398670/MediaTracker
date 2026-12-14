"""MediaTracker's parts of a copy and a mirror (app/models/user_data.py,
app/models/mirrors.py): what one person keeps in the app, and what is the
family's and stays where it is.

Copied and mirrored, in this order:

- states: one person's relationship with each title (queue, rating, heart,
  note). A title is the family's, so a copy points at the same title. The
  target's own state for a title is never replaced: a copy skips that title
  (merge fills in only what the target left empty), and a mirror leaves it
  alone and tries again next sync. Every write bumps the library revision and
  stamps the state with it, so the library snapshot and open pages see it.
  A mirror "deletes" a state by emptying it, which is what "not on my list"
  already looks like (app/models/user_state.py).
- playlists, suggestions, views: named records owned through owner_id; their
  items are title ids and catalogue keys, which are the family's, so they
  are copied as they are.
- verdicts: Discover's "skip" and "seen", one per catalogue film. The
  target's own verdict on a film wins.

Copied, not mirrored:

- prefs: card layouts, last queries and default views. Copied only to an
  account that has none; a setting, so each account keeps its own after.

Not copied: the family library (titles, types, sources) and its undo
book-keeping (duplicate dismissals, merges, import batches), which belong to
everyone.

Moving an account to another instance (app/models/transfer.py, the same
parts, exported and imported) cannot point at the same titles: the other
instance has a library of its own. So a state, and each title a playlist or
suggestion list holds, travels with a snapshot of its title, and the import
finds that title in the target library or adds it there:

- Found by the app's own duplicate rules (app/media/dupes.py), at the level
  of "certain" (the same IMDb, Wikipedia or provider record, or the same name
  and a year that fits) or "likely" (the same name, no year on one side) when
  only one title is that alike. Nothing looser: a wrong match would put a
  mark on the wrong film.
- Otherwise added to the target library, within library.max_titles (a
  title that does not fit is skipped and counted). The house rule: what the
  account added is the family's, so the source keeps its title and the target
  gets a copy. A title someone else added is copied too, but only its facts
  (name, year, poster, cast...): their tags, links and notes stay behind.
- Titles are renumbered, and the mapping goes in the IDMap under "titles",
  which the playlists and suggestions imports use to remap their items.

Nothing here needs a Left: deleting the account (credentials.delete_user)
already removes its states, verdicts, prefs, views, playlists and suggestion
lists, and the titles it added stay with the family.
"""
from __future__ import annotations

import copy as copy_module
import json
import weakref
from typing import Any, Callable, Iterator

from app.core.db import (
    BUCKET_PLAYLISTS,
    BUCKET_PREFS,
    BUCKET_SUGGESTIONS,
    BUCKET_TITLES,
    BUCKET_TYPES,
    BUCKET_USER_STATE,
    BUCKET_VERDICTS,
    BUCKET_VIEWS,
    Record,
    Transaction,
)
from app.media import dupes, normalize
from app.models import playlists as playlists_model
from app.models import prefs as prefs_model
from app.models import suggestions as suggestions_model
from app.models import titles as titles_model
from app.models import to_iso, user_state, utc_now
from app.models import verdicts as verdicts_model
from app.models.mirrors import MirrorFields, MirrorSkip, MirrorSync
from app.models.revision import bump
from app.models.transfer import BadBundleError
from app.models.user_data import (
    CLASH_MERGE,
    SETTINGS_NOT_MIRRORED,
    CopyOptions,
    IDMap,
    PartReport,
    all_parts,
    register_user_data,
    register_user_data_not_copied,
    register_user_data_records,
)
from app.models.users import User

SHARED_LIBRARY = "the family library, shared by everyone: the copy sees the same titles"
SHARED_BOOK_KEEPING = "the family library's undo history, shared by everyone"


# --------------------------------------------------------------------------
# states
# --------------------------------------------------------------------------


def _is_empty(state: Record) -> bool:
    """A state that says nothing: the same as having no record."""
    return all(state.get(name) == empty for name, empty in normalize.STATE_EMPTY.items())


def _states_of(tx: Transaction, user_id: int) -> dict[str, Record]:
    prefix = f"{user_id}:"
    return {
        state["title_id"]: state
        for state_key, state in tx.all(BUCKET_USER_STATE)
        if isinstance(state_key, str) and state_key.startswith(prefix) and not _is_empty(state)
    }


def _title_live(tx: Transaction, title_id: str) -> dict[str, Any] | None:
    title = tx.get(BUCKET_TITLES, title_id)
    if title is None or title.get("deleted_at") is not None:
        return None
    return title


def copy_states(tx: Transaction, from_user: User, to_user: User, ids: IDMap, options: CopyOptions) -> PartReport:
    """Gives to_user from_user's state on each title. A title to_user already
    has a state on is a clash, named by the title: skipped, or with merge,
    filled in where to_user's field is still empty."""
    report = PartReport()
    theirs = _states_of(tx, from_user.id)
    if not theirs:
        return report
    mine = _states_of(tx, to_user.id)
    rev = bump(tx)
    for title_id, state in theirs.items():
        title = _title_live(tx, title_id)
        if title is None:
            continue
        own = mine.get(title_id)
        if own is None:
            made = copy_module.deepcopy(state)
            made["user_id"] = to_user.id
            made["rev"] = rev
            tx.put(BUCKET_USER_STATE, user_state.key(to_user.id, title_id), made)
            ids.set("states", user_state.key(from_user.id, title_id), user_state.key(to_user.id, title_id))
            report.copied += 1
            continue
        report.clash(str(title.get("title") or title_id))
        if options.on_name_clash != CLASH_MERGE:
            report.skipped += 1
            continue
        filled = {name: state.get(name) for name, empty in normalize.STATE_EMPTY.items() if own.get(name) == empty and state.get(name) != empty}
        if not filled:
            report.skipped += 1
            continue
        merged = {**own, **filled, "rev": rev}
        tx.put(BUCKET_USER_STATE, user_state.key(to_user.id, title_id), merged)
        report.merged += 1
    return report


class StatesMirror:
    """Keeps states in step, by title. A state has no name, so nothing
    clashes; the target's own state on a title is never overwritten by a new
    copy (MirrorSkip, tried again next sync)."""

    def fields(self) -> MirrorFields:
        return MirrorFields(user_field="user_id", name_field="-")

    def list(self, tx: Transaction, user: User) -> dict[str, Record]:
        return _states_of(tx, user.id)

    def write(self, tx: Transaction, user: User, record_id: str, record: Record, sync: MirrorSync) -> tuple[str, Record]:
        title_id = record["title_id"]
        if _title_live(tx, title_id) is None:
            raise MirrorSkip()
        existing = tx.get(BUCKET_USER_STATE, user_state.key(user.id, title_id))
        if not record_id and existing is not None and not _is_empty(existing):
            raise MirrorSkip()
        stored = copy_module.deepcopy(record)
        stored["user_id"] = user.id
        stored["rev"] = bump(tx)
        tx.put(BUCKET_USER_STATE, user_state.key(user.id, title_id), stored)
        return title_id, stored

    def delete(self, tx: Transaction, user: User, record: Record, sync: MirrorSync) -> None:
        title_id = record["title_id"]
        emptied = {**record, **normalize.STATE_EMPTY, "user_id": user.id, "rev": bump(tx)}
        tx.put(BUCKET_USER_STATE, user_state.key(user.id, title_id), emptied)


# --------------------------------------------------------------------------
# verdicts
# --------------------------------------------------------------------------


def _verdicts_of(tx: Transaction, user_id: int) -> dict[str, dict[str, Any]]:
    return dict((tx.get(BUCKET_VERDICTS, user_id) or {}).get("keys", {}))


def copy_verdicts(tx: Transaction, from_user: User, to_user: User, ids: IDMap, options: CopyOptions) -> PartReport:
    """Adds from_user's verdicts on the films to_user has said nothing about.
    A film to_user has a verdict on keeps it (skipped; merge is the same)."""
    report = PartReport()
    theirs = _verdicts_of(tx, from_user.id)
    if not theirs:
        return report
    mine = _verdicts_of(tx, to_user.id)
    for catalogue_key, verdict in theirs.items():
        if catalogue_key in mine:
            report.skipped += 1
            continue
        mine[catalogue_key] = copy_module.deepcopy(verdict)
        report.copied += 1
    if report.copied:
        tx.put(BUCKET_VERDICTS, to_user.id, {"keys": mine})
    return report


class VerdictsMirror:
    """Keeps verdicts in step, one per film, keyed by its catalogue key."""

    def fields(self) -> MirrorFields:
        return MirrorFields(user_field="user_id", name_field="-")

    def list(self, tx: Transaction, user: User) -> dict[str, Record]:
        return {key: {"key": key, "user_id": user.id, **value} for key, value in _verdicts_of(tx, user.id).items()}

    def write(self, tx: Transaction, user: User, record_id: str, record: Record, sync: MirrorSync) -> tuple[str, Record]:
        key = record["key"]
        mine = _verdicts_of(tx, user.id)
        if not record_id and key in mine:
            raise MirrorSkip()
        mine[key] = {name: value for name, value in record.items() if name not in ("key", "user_id")}
        tx.put(BUCKET_VERDICTS, user.id, {"keys": mine})
        return key, {**record, "user_id": user.id}

    def delete(self, tx: Transaction, user: User, record: Record, sync: MirrorSync) -> None:
        mine = _verdicts_of(tx, user.id)
        if mine.pop(record["key"], None) is not None:
            tx.put(BUCKET_VERDICTS, user.id, {"keys": mine})


# --------------------------------------------------------------------------
# prefs
# --------------------------------------------------------------------------


def copy_prefs(tx: Transaction, from_user: User, to_user: User, ids: IDMap, options: CopyOptions) -> PartReport:
    """Gives to_user from_user's card layouts, last queries and default views,
    only when to_user has none of their own (like the template's themes). A
    default view points at a saved view, so it follows the view's copy, and
    is left out when that view was not copied."""
    report = PartReport()
    theirs = tx.get(BUCKET_PREFS, from_user.id)
    if not theirs:
        return report
    if tx.get(BUCKET_PREFS, to_user.id):
        report.skipped = 1
        return report
    made = copy_module.deepcopy(theirs)
    defaults = made.get("default_view")
    if isinstance(defaults, dict):
        moved = {}
        for screen, view_id in defaults.items():
            new_id = ids.get("views", view_id)
            if new_id is not None:
                moved[screen] = new_id
        made["default_view"] = moved
    tx.put(BUCKET_PREFS, to_user.id, made)
    report.copied = 1
    return report


# --------------------------------------------------------------------------
# moving to another instance: titles are found again, or added, in the target
# --------------------------------------------------------------------------

DEFAULT_MAX_TITLES = 20000
_max_titles: Callable[[], int] = lambda: DEFAULT_MAX_TITLES

# The title fields that are the family's own words about a title. They go with
# the account only for a title the account added itself.
FAMILY_FIELDS = ("tags", "links", "notes")


def set_library_limit(limit: Callable[[], int]) -> None:
    """The app names library.max_titles, which an import keeps to when it has
    to add titles."""
    global _max_titles
    _max_titles = limit


def _snapshot(tx: Transaction, title_id: object, user: User) -> dict[str, Any] | None:
    """A live title as a bundle carries it, enough to find it again in
    another library or to add it there. None for a title that is not there."""
    if not normalize.valid_title_id(title_id):
        return None
    title = _title_live(tx, str(title_id))
    if title is None:
        return None
    own = title.get("added_by") == user.id
    fields = {name: title.get(name) for name in normalize.TITLE_FIELDS if own or name not in FAMILY_FIELDS}
    snapshot: dict[str, Any] = {"id": title["id"], "fields": fields, "added_at": title.get("added_at")}
    kind = tx.get(BUCKET_TYPES, title.get("type"))
    if kind is not None and kind.get("deleted_at") is None and not kind.get("builtin"):
        snapshot["type"] = {name: kind.get(name) for name in ("id", "label", "icon", "lookup")}
    return snapshot


class _Library:
    """The target library as one import sees it: its live titles indexed by
    what identifies them, and what the import has added since. Made once per
    import (library_of) and kept to its transaction."""

    def __init__(self, tx: Transaction) -> None:
        self.by_imdb: dict[str, list[Record]] = {}
        self.by_wiki: dict[str, list[Record]] = {}
        self.by_source: dict[tuple[str, str], list[Record]] = {}
        self.by_key: dict[str, list[Record]] = {}
        self.live = 0
        self.added = 0
        self.rev: int | None = None
        self.types = set(normalize.BUILTIN_TYPES)
        self.types |= {key for key, kind in tx.all(BUCKET_TYPES) if kind.get("deleted_at") is None}
        # old title id -> the id it has in this library, or None if it could
        # not be added.
        self.mapped: dict[str, str | None] = {}
        for _key, title in tx.all(BUCKET_TITLES):
            if title.get("deleted_at") is None:
                self.index(title)
                self.live += 1

    def index(self, title: Record) -> None:
        if title.get("imdb_id"):
            self.by_imdb.setdefault(title["imdb_id"], []).append(title)
        if title.get("wiki_url"):
            self.by_wiki.setdefault(dupes.wiki_key(title["wiki_url"]), []).append(title)
        if title.get("source") and title.get("source_id"):
            self.by_source.setdefault((title["source"], title["source_id"]), []).append(title)
        key = dupes.norm_key(title.get("title"))
        if key:
            self.by_key.setdefault(key, []).append(title)

    def find(self, fields: dict[str, Any], old_id: str) -> Record | None:
        """The title this one already is: the app's own duplicate rules, kept
        to "certain", or "likely" when only one title is that alike."""
        near: dict[str, Record] = {}
        for group in (
            self.by_imdb.get(fields.get("imdb_id") or ""),
            self.by_wiki.get(dupes.wiki_key(fields["wiki_url"])) if fields.get("wiki_url") else None,
            self.by_source.get((fields.get("source") or "", fields.get("source_id") or "")),
            self.by_key.get(dupes.norm_key(fields["title"])),
        ):
            for title in group or []:
                near[title["id"]] = title
        certain: list[Record] = []
        likely: list[Record] = []
        for title in near.values():
            score, why = dupes.similarity(fields, title)
            if score >= dupes.CERTAIN:
                certain.append(title)
            elif score >= dupes.LIKELY and why != "subtitle":
                likely.append(title)
        if certain:
            return sorted(certain, key=lambda title: (title["id"] != old_id, title["id"]))[0]
        return likely[0] if len(likely) == 1 else None

    def resolve(self, tx: Transaction, user: User, ids: IDMap, snapshot: object) -> str | None:
        """The id in this library of the title a bundle carries: found, or
        added as the account's own addition. None when it could not be added
        because the library is full."""
        if not isinstance(snapshot, dict) or not normalize.valid_title_id(snapshot.get("id")):
            raise BadBundleError("a title in the bundle has no id")
        old_id = snapshot["id"]
        if old_id in self.mapped:
            return self.mapped[old_id]
        raw = snapshot.get("fields")
        if not isinstance(raw, dict):
            raise BadBundleError("a title in the bundle has no fields")
        fields = normalize.clean_title_fields(raw)
        if not fields.get("title"):
            raise BadBundleError("a title in the bundle has no name")
        found = self.find(fields, old_id)
        if found is not None:
            self.mapped[old_id] = found["id"]
            ids.set("titles", old_id, found["id"])
            return found["id"]
        if self.live >= _max_titles():
            self.mapped[old_id] = None
            return None
        self.ensure_type(tx, fields, snapshot.get("type"))
        if self.rev is None:
            self.rev = bump(tx)
        record = titles_model.build(fields, user.id, added_at=normalize.iso(snapshot.get("added_at")))
        titles_model.create_title_tx(tx, record, self.rev)
        self.index(record)
        self.live += 1
        self.added += 1
        self.mapped[old_id] = record["id"]
        ids.set("titles", old_id, record["id"])
        return record["id"]

    def ensure_type(self, tx: Transaction, fields: dict[str, Any], carried: object) -> None:
        """A title of a type the family made up needs that type here. The
        type comes along when the bundle describes it; without one the title
        is filed under Movies."""
        wanted = fields.get("type") or "movie"
        if wanted in self.types:
            return
        clean = normalize.clean_type(carried) if isinstance(carried, dict) else None
        if clean is None or clean["id"] != wanted:
            fields["type"] = "movie"
            return
        position = max((kind.get("position", 0) for _key, kind in tx.all(BUCKET_TYPES)), default=0) + 1
        record = {**clean, "position": position, "builtin": False, "deleted_at": None, "deleted_by": None, "created_at": to_iso(utc_now())}
        tx.put(BUCKET_TYPES, wanted, record)
        self.types.add(wanted)
        if self.rev is None:
            self.rev = bump(tx)


_libraries: "weakref.WeakKeyDictionary[IDMap, _Library]" = weakref.WeakKeyDictionary()


def library_of(tx: Transaction, ids: IDMap) -> _Library:
    """The one _Library of this import: its parts share it through the IDMap
    they are all given."""
    library = _libraries.get(ids)
    if library is None:
        library = _libraries[ids] = _Library(tx)
    return library


# --------------------------------------------------------------------------
# states: export and import
# --------------------------------------------------------------------------


def export_states(tx: Transaction, user: User, out: Any) -> None:
    """One line per state with something in it: {state, title}, the title as
    a snapshot (_snapshot). A state on a deleted title is not carried."""
    for title_id, state in _states_of(tx, user.id).items():
        snapshot = _snapshot(tx, title_id, user)
        if snapshot is None:
            continue
        out.write({"state": {**{name: state.get(name) for name in normalize.STATE_EMPTY}, "updated_at": state.get("updated_at")}, "title": snapshot})


def import_states(tx: Transaction, user: User, reader: Any, ids: IDMap, options: CopyOptions) -> PartReport:
    """Each line's title is found in this library or added (_Library), then
    the state is given to the account as copy_states gives it: a title the
    account already has a state on is a clash, skipped, or with merge filled
    in where the account's own field is still empty."""
    report = PartReport()
    library = library_of(tx, ids)
    mine = _states_of(tx, user.id)
    rev = bump(tx)
    for line in reader:
        raw = line.get("state")
        if not isinstance(raw, dict):
            raise BadBundleError("states: a line has no state")
        state = normalize.clean_state_fields(raw)
        if all(state.get(name, empty) == empty for name, empty in normalize.STATE_EMPTY.items()):
            report.skipped += 1
            continue
        title_id = library.resolve(tx, user, ids, line.get("title"))
        if title_id is None:
            report.skipped += 1  # the library is full: library.max_titles
            continue
        own = mine.get(title_id)
        if own is None:
            made = user_state.empty(user.id, title_id)
            made.update(state)
            made["updated_at"] = normalize.iso(raw.get("updated_at")) or to_iso(utc_now())
            made["updated_by"] = user.id
            made["rev"] = rev
            tx.put(BUCKET_USER_STATE, user_state.key(user.id, title_id), made)
            mine[title_id] = made
            report.copied += 1
            continue
        report.clash(str(line["title"]["fields"].get("title") or title_id))
        if options.on_name_clash != CLASH_MERGE:
            report.skipped += 1
            continue
        filled = {name: state[name] for name, empty in normalize.STATE_EMPTY.items() if name in state and own.get(name) == empty and state[name] != empty}
        if not filled:
            report.skipped += 1
            continue
        merged = {**own, **filled, "rev": rev}
        tx.put(BUCKET_USER_STATE, user_state.key(user.id, title_id), merged)
        mine[title_id] = merged
        report.merged += 1
    return report


# --------------------------------------------------------------------------
# verdicts and prefs: export and import
# --------------------------------------------------------------------------


def export_verdicts(tx: Transaction, user: User, out: Any) -> None:
    """One line per film: {key, v, at}. Catalogue keys are the same in every
    instance (the Discover catalogue is the app's), so they need no mapping."""
    for catalogue_key, verdict in _verdicts_of(tx, user.id).items():
        out.write({"key": catalogue_key, **verdict})


def import_verdicts(tx: Transaction, user: User, reader: Any, ids: IDMap, options: CopyOptions) -> PartReport:
    """Adds the verdicts on the films the account has said nothing about; one
    it already has keeps its own (skipped, whatever the clash mode, as in a
    copy)."""
    report = PartReport()
    mine = _verdicts_of(tx, user.id)
    for line in reader:
        catalogue_key = normalize.text(line.get("key"), 300)
        if not catalogue_key or line.get("v") not in verdicts_model.VERDICTS:
            raise BadBundleError("verdicts: a line needs a key and a verdict of skip or seen")
        if catalogue_key in mine:
            report.skipped += 1
            continue
        mine[catalogue_key] = {"v": line["v"], "at": normalize.iso(line.get("at")) or to_iso(utc_now())}
        report.copied += 1
    if report.copied:
        verdicts_model.put_all_tx(tx, user.id, mine)
    return report


def export_prefs(tx: Transaction, user: User, out: Any) -> None:
    """One line, the prefs record, when the account has one."""
    record = tx.get(BUCKET_PREFS, user.id)
    if record:
        out.write({"prefs": record})


def import_prefs(tx: Transaction, user: User, reader: Any, ids: IDMap, options: CopyOptions) -> PartReport:
    """The line given to an account that has no prefs of its own, as copy_prefs
    does. A default view follows its saved view's new id (the views part
    comes before this one), and is left out when that view was not carried."""
    report = PartReport()
    for line in reader:
        theirs = line.get("prefs")
        if not isinstance(theirs, dict):
            raise BadBundleError("prefs: a line has no prefs record")
        made: dict[str, Any] = {}
        for section in prefs_model.SECTIONS:
            values = theirs.get(section)
            if values is None:
                continue
            if not isinstance(values, dict) or len(json_text(values)) > prefs_model.MAX_SECTION_BYTES:
                raise BadBundleError(f"prefs: the {section} section is not an object of a sensible size")
            made[section] = copy_module.deepcopy(values)
        if isinstance(made.get("default_view"), dict):
            made["default_view"] = {screen: ids.get("views", view_id) for screen, view_id in made["default_view"].items() if ids.get("views", view_id) is not None}
        if tx.get(BUCKET_PREFS, user.id):
            report.skipped += 1
            continue
        made["updated_at"] = normalize.iso(theirs.get("updated_at")) or to_iso(utc_now())
        tx.put(BUCKET_PREFS, user.id, made)
        report.copied += 1
    return report


def json_text(value: Any) -> str:
    try:
        return json.dumps(value)
    except (TypeError, ValueError):
        raise BadBundleError("prefs: a section is not JSON") from None


# --------------------------------------------------------------------------
# playlists and suggestions: their records move as they are, and the titles
# they hold are carried beside them
# --------------------------------------------------------------------------


class _Collect:
    def __init__(self) -> None:
        self.records: list[Record] = []

    def write(self, record: Record) -> None:
        self.records.append(record)


def _title_refs(items: object, what: str) -> list[str]:
    """The library title ids in a playlist's items (strings), or a suggestion
    list's (the "ref" of each item that is not a "cat:" film)."""
    if not isinstance(items, list):
        raise BadBundleError(f"{what}: items is not a list")
    out: list[str] = []
    for item in items:
        ref = item.get("ref") if isinstance(item, dict) else item
        if not isinstance(ref, str):
            raise BadBundleError(f"{what}: an item is not a title id")
        if not ref.startswith(suggestions_model.CATALOGUE):
            if not normalize.valid_title_id(ref):
                raise BadBundleError(f"{what}: an item is not a title id")
            out.append(ref)
    return out


def _carry_titles(part_name: str, remap: Callable[[Record, dict[str, str]], None]) -> None:
    """Wraps the export and import of a part that register_user_data_records
    made, so each record carries a snapshot of its titles and the import
    points the record at the titles it found or added. remap changes a
    record's items in place, given {old title id: new id} (a title that could
    not be carried is not in it, and leaves the list)."""
    part = next(part for part in all_parts() if part.name == part_name)
    plain_export, plain_import = part.export, part.import_
    assert plain_export is not None and plain_import is not None

    def export(tx: Transaction, user: User, out: Any) -> None:
        collected = _Collect()
        plain_export(tx, user, collected)
        for record in collected.records:
            held = {}
            for title_id in _title_refs(record.get("items"), part_name):
                snapshot = _snapshot(tx, title_id, user)
                if snapshot is not None:
                    held[title_id] = snapshot
            out.write({**record, "titles": held})

    def import_(tx: Transaction, user: User, reader: Any, ids: IDMap, options: CopyOptions) -> PartReport:
        library = library_of(tx, ids)

        def lines() -> Iterator[Record]:
            for record in reader:
                held = record.pop("titles", {})
                if not isinstance(held, dict):
                    raise BadBundleError(f"{part_name}: titles is not an object")
                moved: dict[str, str] = {}
                for title_id in _title_refs(record.get("items"), part_name):
                    if title_id in held and title_id not in moved:
                        new_id = library.resolve(tx, user, ids, held[title_id])
                        if new_id is not None:
                            moved[title_id] = new_id
                remap(record, moved)
                yield record

        return plain_import(tx, user, lines(), ids, options)

    part.export, part.import_ = export, import_


def _remap_playlist(record: Record, moved: dict[str, str]) -> None:
    record["items"] = playlists_model.clean_ids([moved[ident] for ident in record["items"] if ident in moved])


def _remap_suggestions(record: Record, moved: dict[str, str]) -> None:
    items: list[Any] = []
    for item in record["items"]:
        entry = {"ref": item} if isinstance(item, str) else dict(item)
        if entry["ref"].startswith(suggestions_model.CATALOGUE):
            items.append(entry)
        elif entry["ref"] in moved:
            items.append({**entry, "ref": moved[entry["ref"]]})
    record["items"] = suggestions_model.clean_items(items)


# --------------------------------------------------------------------------
# registration, in the order a record comes after what it points at
# --------------------------------------------------------------------------

register_user_data("states", copy_states, mirror=StatesMirror(), export=export_states, import_=import_states)
register_user_data_records("playlists", BUCKET_PLAYLISTS, user_field="owner_id")
register_user_data_records("suggestions", BUCKET_SUGGESTIONS, user_field="owner_id")
register_user_data_records("views", BUCKET_VIEWS, user_field="owner_id")
register_user_data("verdicts", copy_verdicts, mirror=VerdictsMirror(), export=export_verdicts, import_=import_verdicts)
register_user_data("prefs", copy_prefs, not_mirrored=SETTINGS_NOT_MIRRORED, export=export_prefs, import_=import_prefs)
# A move to another instance has another library: playlists and suggestion
# lists carry their titles beside them (views hold a query, not title ids).
_carry_titles("playlists", _remap_playlist)
_carry_titles("suggestions", _remap_suggestions)
register_user_data_not_copied("titles", SHARED_LIBRARY)
register_user_data_not_copied("types", SHARED_LIBRARY)
register_user_data_not_copied("sources", SHARED_LIBRARY)
register_user_data_not_copied("library_history", SHARED_BOOK_KEEPING)
