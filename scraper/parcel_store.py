"""The parcel list, kept in a small SQLite database on the server.

One row per parcel, in the order the parcels were added. Every browser talks to
the same database through server.py, so the list is the same on every device.

Columns match the CSV that Export/Import uses (see COLUMNS). Tracking numbers
are unique without regard to case, the same rule the page applies when adding.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

# Same columns, same order as CSV_COLUMNS in app.js.
COLUMNS = [
    "tracking_number", "label", "carrier", "sender", "destination",
    "status", "status_label", "est_delivery", "last_event", "last_location",
    "last_event_time", "last_checked", "added_at", "postcode",
]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS parcels (
    seq             INTEGER PRIMARY KEY AUTOINCREMENT,  -- insertion order = list order
    tracking_number TEXT NOT NULL UNIQUE COLLATE NOCASE,
    label           TEXT NOT NULL DEFAULT '',
    carrier         TEXT NOT NULL DEFAULT '',
    sender          TEXT NOT NULL DEFAULT '',
    destination     TEXT NOT NULL DEFAULT '',
    status          TEXT NOT NULL DEFAULT '',
    status_label    TEXT NOT NULL DEFAULT '',
    est_delivery    TEXT NOT NULL DEFAULT '',
    last_event      TEXT NOT NULL DEFAULT '',
    last_location   TEXT NOT NULL DEFAULT '',
    last_event_time TEXT NOT NULL DEFAULT '',
    last_checked    TEXT NOT NULL DEFAULT '',
    added_at        TEXT NOT NULL DEFAULT '',
    postcode        TEXT NOT NULL DEFAULT ''
);
"""

_SELECT = f"SELECT {', '.join(COLUMNS)} FROM parcels"


class DuplicateParcel(ValueError):
    """The tracking number is already in the list."""


class ParcelStore:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._write_lock = threading.Lock()   # one writer at a time; SQLite also locks, this keeps errors simple
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.executescript(_SCHEMA)

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            with conn:                        # commit on success, roll back on error
                yield conn
        finally:
            conn.close()

    def all(self) -> list[dict[str, str]]:
        with self._db() as db:
            return [dict(row) for row in db.execute(f"{_SELECT} ORDER BY seq")]

    def get(self, number: str) -> dict[str, str] | None:
        with self._db() as db:
            row = db.execute(f"{_SELECT} WHERE tracking_number = ?", (number,)).fetchone()
        return dict(row) if row else None

    def add(self, parcel: dict[str, Any]) -> None:
        row = _clean_row(parcel)
        with self._write_lock, self._db() as db:
            try:
                db.execute(_insert_sql(), [row[c] for c in COLUMNS])
            except sqlite3.IntegrityError as exc:
                raise DuplicateParcel("That tracking number is already in the list.") from exc

    def update(self, number: str, fields: dict[str, Any]) -> bool:
        """Change some columns of one parcel. Returns False if there is no such parcel."""
        changes = _clean_row(fields, only=fields.keys())
        if not changes:
            return self.get(number) is not None
        assignments = ", ".join(f"{col} = ?" for col in changes)
        with self._write_lock, self._db() as db:
            cur = db.execute(f"UPDATE parcels SET {assignments} WHERE tracking_number = ?",
                             [*changes.values(), number])
            return cur.rowcount > 0

    def delete(self, number: str) -> bool:
        with self._write_lock, self._db() as db:
            return db.execute("DELETE FROM parcels WHERE tracking_number = ?", (number,)).rowcount > 0

    def replace_all(self, parcels: list[dict[str, Any]]) -> None:
        """Swap the whole list in one transaction. Used by Import."""
        rows = [_clean_row(p) for p in parcels]
        with self._write_lock, self._db() as db:
            db.execute("DELETE FROM parcels")
            try:
                db.executemany(_insert_sql(), [[r[c] for c in COLUMNS] for r in rows])
            except sqlite3.IntegrityError as exc:
                raise DuplicateParcel("The list has the same tracking number more than once.") from exc


def _insert_sql() -> str:
    placeholders = ", ".join("?" for _ in COLUMNS)
    return f"INSERT INTO parcels ({', '.join(COLUMNS)}) VALUES ({placeholders})"


def _clean_row(data: dict[str, Any], only: Any = None) -> dict[str, str]:
    """Keep known columns only, as strings. Missing values become ''. A missing tracking number is an error."""
    keys = [k for k in (only if only is not None else COLUMNS) if k in COLUMNS]
    row = {k: ("" if data.get(k) is None else str(data[k])) for k in keys}
    if "tracking_number" in row or only is None:
        if not row.get("tracking_number", "").strip():
            raise ValueError("every parcel needs a tracking number")
    return row
