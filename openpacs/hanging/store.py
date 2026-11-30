"""SQLite persistence for human-confirmed, user-scoped hanging protocols."""

import json
import sqlite3
from pathlib import Path
from typing import Any

from .engine import validate_hanging_protocol


class ProtocolStore:
    """Store protocols in a SQLite database belonging to the current workspace user."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self._db = sqlite3.connect(path)
        with self._db:
            self._db.execute(
                """CREATE TABLE IF NOT EXISTS hanging_protocols (
                       scope TEXT NOT NULL CHECK (scope = 'user'),
                       name TEXT NOT NULL,
                       protocol_json TEXT NOT NULL,
                       PRIMARY KEY (scope, name)
                   )"""
            )

    def save_protocol(
        self,
        name: str,
        protocol: dict,
        scope: str = "user",
        overwrite: bool = False,
        human_confirmed: bool = False,
    ) -> None:
        if human_confirmed is not True:
            raise PermissionError("HUMAN_GATE_REQUIRED: Confirm the hanging protocol save")
        name = name.strip()
        if scope != "user" or not name:
            raise ValueError("A name and user scope are required")
        # The persisted name is part of the vetted, UID-free protocol.
        definition = {**protocol, "name": name}
        validate_hanging_protocol(protocol)
        validate_hanging_protocol(definition)
        statement = "INSERT INTO hanging_protocols (scope, name, protocol_json) VALUES (?, ?, ?)"
        if overwrite:
            statement += " ON CONFLICT (scope, name) DO UPDATE SET protocol_json = excluded.protocol_json"
        with self._db:
            self._db.execute(statement, (scope, name, json.dumps(definition, allow_nan=False)))

    def load_protocol(self, name: str, scope: str = "user") -> dict[str, Any] | None:
        row = self._db.execute(
            "SELECT protocol_json FROM hanging_protocols WHERE scope = ? AND name = ?",
            (scope, name.strip()),
        ).fetchone()
        if row is None:
            return None
        definition = json.loads(row[0])
        validate_hanging_protocol(definition)
        return definition

    def close(self) -> None:
        self._db.close()
