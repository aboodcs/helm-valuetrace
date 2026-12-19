"""Durable single-host replay reference; no reset/delete/admin API is exposed.

Trusted host owns the private directory and database. This is not a deployed,
multi-host replay service or a defense against privileged filesystem writers.
Reservations are retained; capacity exhaustion fails closed. Retention maintenance
must be separately trusted and must preserve all still-acceptable token IDs.
"""

from __future__ import annotations

import os
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

from .crypto import digest, integer, text_value
from .errors import check, sanitized


class SQLiteReplayStore:
    @sanitized
    def __init__(self, path: Path, *, capacity=100_000):
        check(type(path) is type(Path()) and path.is_absolute())
        check(integer(capacity, 1, 1_000_000))
        parent = path.parent
        info = parent.lstat()
        check(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid())
        check(stat.S_IMODE(info.st_mode) & 0o077 == 0)
        # Do not follow symlinks, and never silently recreate a missing existing store.
        if not path.exists() and not path.is_symlink():
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            os.close(fd)
        self.__path, self.__capacity = path, capacity
        self._file()
        with closing(self._connection()) as connection, connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS replay (namespace TEXT NOT NULL, "
                "identifier TEXT NOT NULL, expires INTEGER NOT NULL, "
                "PRIMARY KEY(namespace, identifier))"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS clock_floor "
                "(id INTEGER PRIMARY KEY CHECK(id=1), value INTEGER NOT NULL)"
            )
            connection.execute("INSERT OR IGNORE INTO clock_floor VALUES (1, 0)")

    def __repr__(self):
        return "<trusted single-host durable replay store>"

    def _file(self):
        info = self.__path.lstat()
        check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid())
        check(stat.S_IMODE(info.st_mode) == 0o600)
        info = self.__path.parent.lstat()
        check(
            stat.S_ISDIR(info.st_mode)
            and info.st_uid == os.getuid()
            and stat.S_IMODE(info.st_mode) & 0o077 == 0
        )

    def _connection(self):
        self._file()
        connection = sqlite3.connect(self.__path.as_uri() + "?mode=rw", uri=True, timeout=1)
        connection.execute("PRAGMA synchronous=FULL")
        return connection

    def _transaction(self, namespace, identifier, expires_at, now, *, consume):
        check(text_value(namespace, 256) and digest(identifier), "REPLAY_UNAVAILABLE")
        check(integer(expires_at) and integer(now) and now < expires_at, "REPLAY_UNAVAILABLE")
        connection = self._connection()
        try:
            connection.execute("BEGIN IMMEDIATE")
            floor = connection.execute("SELECT value FROM clock_floor WHERE id=1").fetchone()
            check(
                floor is not None and integer(floor[0], 0) and now >= floor[0], "REPLAY_UNAVAILABLE"
            )
            connection.execute("UPDATE clock_floor SET value=? WHERE id=1", (now,))
            record = connection.execute(
                "SELECT expires FROM replay WHERE namespace=? AND identifier=?",
                (namespace, identifier),
            ).fetchone()
            if consume:
                if record is not None:
                    result = False
                else:
                    count = connection.execute("SELECT COUNT(*) FROM replay").fetchone()[0]
                    check(count < self.__capacity, "REPLAY_UNAVAILABLE")
                    connection.execute(
                        "INSERT INTO replay VALUES (?, ?, ?)", (namespace, identifier, expires_at)
                    )
                    result = True
            else:
                result = record is not None and record[0] == expires_at
            connection.commit()
            return result
        finally:
            connection.close()

    @sanitized
    def consume(self, namespace, identifier_sha256, expires_at, now):
        return self._transaction(namespace, identifier_sha256, expires_at, now, consume=True)

    @sanitized
    def active(self, namespace, identifier_sha256, expires_at, now):
        return self._transaction(namespace, identifier_sha256, expires_at, now, consume=False)
