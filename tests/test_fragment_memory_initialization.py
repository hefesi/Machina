from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from machina.fragment_memory import FragmentMemory


class _FailingInitializationConnection:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        self.closed = False

    def __setattr__(self, name: str, value: object) -> None:
        if name in {"connection", "closed"}:
            object.__setattr__(self, name, value)
        else:
            setattr(self.connection, name, value)

    def execute(self, sql: str, *args: object):
        if "CREATE TABLE IF NOT EXISTS memory_fragments" in sql:
            raise sqlite3.OperationalError("simulated schema initialization failure")
        return self.connection.execute(sql, *args)

    def commit(self) -> None:
        self.connection.commit()

    def close(self) -> None:
        self.closed = True
        self.connection.close()


class FragmentMemoryInitializationTests(unittest.TestCase):
    def test_constructor_closes_connection_when_schema_creation_fails(self) -> None:
        original_connect = sqlite3.connect
        connections: list[_FailingInitializationConnection] = []

        def connect(*args: object, **kwargs: object) -> _FailingInitializationConnection:
            proxy = _FailingInitializationConnection(original_connect(*args, **kwargs))
            connections.append(proxy)
            return proxy

        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "fragments.sqlite"
            with patch("machina.fragment_memory.sqlite3.connect", side_effect=connect):
                with self.assertRaisesRegex(
                    sqlite3.OperationalError,
                    "simulated schema initialization failure",
                ):
                    FragmentMemory(database_path)

            self.assertEqual(1, len(connections))
            self.assertTrue(connections[0].closed)
            # The failed constructor must not retain a SQLite lock or handle.
            reopened = original_connect(database_path)
            reopened.close()


if __name__ == "__main__":
    unittest.main()
