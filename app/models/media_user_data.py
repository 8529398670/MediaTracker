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
"""
from __future__ import annotations

import copy as copy_module
from typing import Any

from app.core.db import (
    BUCKET_PLAYLISTS,
    BUCKET_PREFS,
    BUCKET_SUGGESTIONS,
    BUCKET_TITLES,
    BUCKET_USER_STATE,
    BUCKET_VERDICTS,
    BUCKET_VIEWS,
    Record,
    Transaction,
)
from app.media import normalize
from app.models import user_state
from app.models.mirrors import MirrorFields, MirrorSkip, MirrorSync
from app.models.revision import bump
from app.models.user_data import (
    CLASH_MERGE,
    SETTINGS_NOT_MIRRORED,
    CopyOptions,
    IDMap,
    PartReport,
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
# registration, in the order a record comes after what it points at
# --------------------------------------------------------------------------

register_user_data("states", copy_states, mirror=StatesMirror())
register_user_data_records("playlists", BUCKET_PLAYLISTS, user_field="owner_id")
register_user_data_records("suggestions", BUCKET_SUGGESTIONS, user_field="owner_id")
register_user_data_records("views", BUCKET_VIEWS, user_field="owner_id")
register_user_data("verdicts", copy_verdicts, mirror=VerdictsMirror())
register_user_data("prefs", copy_prefs, not_mirrored=SETTINGS_NOT_MIRRORED)
register_user_data_not_copied("titles", SHARED_LIBRARY)
register_user_data_not_copied("types", SHARED_LIBRARY)
register_user_data_not_copied("sources", SHARED_LIBRARY)
register_user_data_not_copied("library_history", SHARED_BOOK_KEEPING)
