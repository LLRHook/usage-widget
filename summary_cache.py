"""One row per summarized log. This is a disposable cache, never a source of usage."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

_APP_ID = 0x41555347  # AUSG
_FORMAT = 1
_ERRORS = (OSError, sqlite3.Error, ValueError, TypeError, OverflowError, RecursionError)


def _header(db: sqlite3.Connection, *, create: bool = False) -> str | None:
    db.execute("PRAGMA trusted_schema=OFF")
    app_id = db.execute("PRAGMA application_id").fetchone()[0]
    if (
        app_id == 0
        and create
        and db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone() is None
    ):
        db.execute(f"PRAGMA application_id={_APP_ID}")
        db.execute(f"PRAGMA user_version={_FORMAT}")
        db.execute(
            "CREATE TABLE metadata (id INTEGER PRIMARY KEY CHECK (id=1), value TEXT NOT NULL)"
        )
        db.execute(
            "CREATE TABLE summaries (provider TEXT NOT NULL, path TEXT NOT NULL, "
            "payload TEXT NOT NULL, PRIMARY KEY (provider,path))"
        )
        return None
    if app_id != _APP_ID or db.execute("PRAGMA user_version").fetchone()[0] != _FORMAT:
        raise ValueError("Not an AI Usage summary database")
    row = db.execute("SELECT value FROM metadata WHERE id=1").fetchone()
    return row[0] if row else None


class SummaryStore:
    """Short transactions avoid holding handles between tray and dashboard polls."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._saved: dict[tuple[str, str], tuple[int, int]] = {}

    def load(self) -> dict | None:
        """Use one read snapshot. UsageCollector validates all values before adoption."""
        try:
            uri = self.path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=0.1)) as db:
                db.execute("BEGIN")
                raw = _header(db)
                if not raw:
                    return None
                data = json.loads(raw)
                if not isinstance(data, dict):
                    return None
                data.update(claude_files={}, codex_files={})
                for provider, path, payload in db.execute(
                    "SELECT provider,path,payload FROM summaries"
                ):
                    if provider not in ("claude", "codex") or not isinstance(path, str):
                        return None
                    data[provider + "_files"][path] = json.loads(payload)
                return data
        except _ERRORS:
            return None

    @staticmethod
    def stamps(groups: dict) -> dict[tuple[str, str], tuple[int, int]]:
        # The collector skips a log iff both source properties match.
        return {
            (provider, path): (state["size"], state["mtime_ns"])
            for provider, entries in groups.items()
            for path, state in entries.items()
        }

    def remember(self, groups: dict) -> None:
        self._saved = self.stamps(groups)

    def save(self, header: dict, groups: dict, serializers: dict, *, rebuild: bool) -> dict | None:
        """Commit changes atomically. Never replace a non-cache database or a legacy file."""
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not self.path.exists():
                try:
                    fd = os.open(self.path, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600)
                except FileExistsError:
                    pass
                else:
                    os.close(fd)
            metadata = json.dumps(header, sort_keys=True, separators=(",", ":"))
            current = self.stamps(groups)
            written = encoded = removed = 0
            with closing(sqlite3.connect(self.path, timeout=0.1)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                old_header = _header(db, create=True)
                if (rebuild and not self._saved) or old_header != metadata:
                    removed = db.execute("DELETE FROM summaries").rowcount
                    db.execute("INSERT OR REPLACE INTO metadata VALUES (1, ?)", (metadata,))
                    previous = {}
                else:
                    # A second collector may have updated unrelated logs between
                    # polls. Only remove rows we previously observed and lost.
                    previous = self._saved
                    deleted = previous.keys() - current.keys()
                    if deleted:
                        removed = db.executemany(
                            "DELETE FROM summaries WHERE provider=? AND path=?",
                            deleted,
                        ).rowcount
                for (provider, path), stamp in current.items():
                    if previous.get((provider, path)) == stamp:
                        continue
                    record = serializers[provider](groups[provider][path])
                    payload = json.dumps(record, separators=(",", ":"), allow_nan=False)
                    db.execute(
                        "INSERT OR REPLACE INTO summaries VALUES (?,?,?)", (provider, path, payload)
                    )
                    written += 1
                    # The default JSON encoder escapes non-ASCII characters.
                    encoded += len(payload)
            self._saved = current
            return {
                "cache_rows_written": written,
                "cache_rows_removed": removed,
                "cache_payload_bytes": encoded,
            }
        except _ERRORS:
            # The transaction rolls back and _saved still refers to the last
            # successful snapshot. Leave the in-memory view available.
            return None
