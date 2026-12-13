"""The shared library (optional, off by default): one account an instance
picks as its hub, which every other person's account is mirrored with,
two-way. What anyone marks, rates, hearts or files in a playlist reaches the
hub, and from the hub everyone else, so the whole instance keeps one library
between them.

It is built on mirrors (app/models/mirrors.py), with two additions:

- The hub is the one account whose records that arrived through a mirror are
  mirrored onward (mirrors.set_fan_out). That is what carries Alice's change
  through the hub to Bob. Nothing loops: a record the hub got from Alice is
  already linked in Alice's mirror, and the copy Bob gets arrived at Bob, so
  it stops there.
- ensure_hub_mirrors, run by the "shared-library" job, gives every eligible
  account its mirror with the hub, so people who join later are in it within
  a minute. An admin who deletes one of those mirrors opts that account out,
  and the job leaves it be until the hub changes.

Eligible: an enabled person's account that is not the owner or the owner's
seat (mirrors never touch those), and not the hub itself. With no hub set,
nothing here does anything.

move_seat_library_tx hands what an instance's owner seat keeps (states,
playlists, suggestions, views, verdicts, prefs) to another account. A
database from before instances had the owner's own library on the account
that became the seat; this is how it gets to a real account again.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from app.core.db import (
    BUCKET_META,
    BUCKET_MIRRORS,
    BUCKET_PLAYLISTS,
    BUCKET_PREFS,
    BUCKET_SUGGESTIONS,
    BUCKET_USER_STATE,
    BUCKET_USERS,
    BUCKET_VERDICTS,
    BUCKET_VIEWS,
    Record,
    Store,
    Transaction,
)
from app.models import mirrors, user_state
from app.models.revision import bump
from app.models.user_data import CLASH_SUFFIX
from app.models.users import User, owner_id_tx

META_KEY = "library_hub"


class HubNotEligibleError(Exception):
    """The account asked for as the hub cannot be one."""

    def __init__(self) -> None:
        super().__init__("the shared library account must be an enabled person's account, not the owner or a service account")


class HubNoSuchUserError(LookupError):
    def __init__(self) -> None:
        super().__init__("no such user")


@dataclass
class HubSetting:
    """user_id 0 is no hub. opted_out: accounts whose hub mirror an admin
    deleted, which ensure_hub_mirrors leaves alone."""

    user_id: int = 0
    opted_out: list[int] = field(default_factory=list)

    def to_record(self) -> Record:
        return {"user_id": self.user_id, "opted_out": sorted(set(self.opted_out))}

    @classmethod
    def from_record(cls, record: Record | None) -> "HubSetting":
        if not record:
            return cls()
        return cls(user_id=int(record.get("user_id") or 0), opted_out=[int(each) for each in record.get("opted_out") or []])


def get_tx(tx: Transaction) -> HubSetting:
    return HubSetting.from_record(tx.get(BUCKET_META, META_KEY))


def get(store: Store) -> HubSetting:
    return HubSetting.from_record(store.get(BUCKET_META, META_KEY))


def hub_ids_tx(tx: Transaction) -> set[int]:
    """The accounts whose arrived records fan out: the hub, or none."""
    hub = get_tx(tx).user_id
    return {hub} if hub else set()


def _eligible(tx: Transaction, user: User) -> bool:
    return user.kind == "person" and not user.disabled and user.id != owner_id_tx(tx)


def set_hub_tx(tx: Transaction, user_id: int) -> HubSetting:
    """Makes user_id the hub, or none for 0. A new hub starts with nobody
    opted out. Mirrors already made stay: an admin deletes them if wanted."""
    setting = get_tx(tx)
    if user_id:
        record = tx.get(BUCKET_USERS, user_id)
        if record is None:
            raise HubNoSuchUserError()
        if not _eligible(tx, User.from_record(record)):
            raise HubNotEligibleError()
    if user_id != setting.user_id:
        setting = HubSetting(user_id=user_id)
    tx.put(BUCKET_META, META_KEY, setting.to_record())
    return setting


def set_hub(store: Store, user_id: int) -> HubSetting:
    with store.transaction() as tx:
        return set_hub_tx(tx, user_id)


def note_mirror_deleted(store: Store, mirror: mirrors.Mirror) -> None:
    """A hub mirror an admin ended: its other account is opted out."""
    with store.transaction() as tx:
        setting = get_tx(tx)
        if not setting.user_id:
            return
        sides = (mirror.from_user_id, mirror.to_user_id)
        if setting.user_id not in sides:
            return
        other = sides[1] if sides[0] == setting.user_id else sides[0]
        if other not in setting.opted_out:
            setting.opted_out.append(other)
            tx.put(BUCKET_META, META_KEY, setting.to_record())


def ensure_hub_mirrors(store: Store) -> int:
    """Gives every eligible account that has no mirror with the hub a two-way
    one, from the hub. Answers how many it made. Each is made, and first
    synced, in its own transaction, so one failing leaves the rest."""
    with store.transaction() as tx:
        setting = get_tx(tx)
        if not setting.user_id:
            return 0
        hub_record = tx.get(BUCKET_USERS, setting.user_id)
        if hub_record is None or not _eligible(tx, User.from_record(hub_record)):
            return 0
        paired: set[int] = set()
        for _key, record in tx.all(BUCKET_MIRRORS):
            sides = (record["from_user_id"], record["to_user_id"])
            if setting.user_id in sides:
                paired.update(sides)
        wanted = [
            user.id
            for user in (User.from_record(record) for _key, record in tx.all(BUCKET_USERS))
            if user.id != setting.user_id and user.id not in paired and user.id not in setting.opted_out and _eligible(tx, user)
        ]
    made = 0
    for user_id in wanted:
        mirrors.create_mirror(store, setting.user_id, user_id, True, CLASH_SUFFIX, None)
        made += 1
    return made


def ensure_job(store: Store) -> tuple[str, str]:
    """The "shared-library" job, once per database."""
    try:
        made = ensure_hub_mirrors(store)
    except Exception as error:  # noqa: BLE001 -- reported on the Jobs screen, tried again next tick
        return "", str(error)
    return f"made {made} shared library mirrors", ""


# ---------------------------------------------------------------------------
# moving the seat's library to an account
# ---------------------------------------------------------------------------


@dataclass
class MoveReport:
    states: int = 0
    playlists: int = 0
    suggestions: int = 0
    views: int = 0
    verdicts: int = 0
    prefs: int = 0


def move_library_tx(tx: Transaction, from_id: int, to_id: int) -> MoveReport:
    """Moves everything from_id keeps for themself to to_id, who should have
    none yet: a state to_id already has on a title is kept and from_id's is
    dropped; verdicts and prefs to_id already has win the same way."""
    report = MoveReport()
    rev = bump(tx)
    prefix = f"{from_id}:"
    for key, state in list(tx.all(BUCKET_USER_STATE)):
        if not (isinstance(key, str) and key.startswith(prefix)):
            continue
        title_id = state["title_id"]
        tx.delete(BUCKET_USER_STATE, key)
        target = user_state.key(to_id, title_id)
        if tx.get(BUCKET_USER_STATE, target) is None:
            tx.put(BUCKET_USER_STATE, target, {**state, "user_id": to_id, "rev": rev})
            report.states += 1
    for bucket, name in ((BUCKET_PLAYLISTS, "playlists"), (BUCKET_SUGGESTIONS, "suggestions"), (BUCKET_VIEWS, "views")):
        for key, record in list(tx.all(bucket)):
            if record.get("owner_id") == from_id:
                tx.put(bucket, key, {**record, "owner_id": to_id})
                setattr(report, name, getattr(report, name) + 1)
    theirs = (tx.get(BUCKET_VERDICTS, from_id) or {}).get("keys", {})
    if theirs:
        mine = (tx.get(BUCKET_VERDICTS, to_id) or {}).get("keys", {})
        report.verdicts = len([key for key in theirs if key not in mine])
        tx.put(BUCKET_VERDICTS, to_id, {"keys": {**theirs, **mine}})
        tx.delete(BUCKET_VERDICTS, from_id)
    prefs = tx.get(BUCKET_PREFS, from_id)
    if prefs:
        if not tx.get(BUCKET_PREFS, to_id):
            tx.put(BUCKET_PREFS, to_id, prefs)
            report.prefs = 1
        tx.delete(BUCKET_PREFS, from_id)
    return report


mirrors.set_fan_out(hub_ids_tx)
