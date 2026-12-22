"""A database laid out by Ledger 1.3.25, filled with the invented players of tests/fixtures/family-goals.

The tables are made by the DDL Ledger's own CreateSchema runs (tests/fixtures/ledger). Used by the placement tests and
by verify-minecraft's synthetic stops; nothing here is read from a real world.
"""
from __future__ import annotations

from pathlib import Path
import sqlite3
import uuid

SCHEMA = [line for line in (Path(__file__).resolve().parent / "fixtures" / "ledger" / "ledger-1.3.25.schema.sql").read_text().splitlines()
          if not line.startswith("CREATE TABLE sqlite_sequence")]
# Three of them are on the fixture allowlist and one is nobody it lists.
PLAYERS = (None, "a1e00000-0000-4000-8000-000000000001", "00000000-0000-0000-0009-000000000002",
           "b0b00000-0000-4000-8000-000000000003", "c0c00000-0000-4000-8000-000000000004")


OPEN: list = []


class Ledger:
    """A database as Ledger 1.3.25 lays it out, with four invented players and the actions the tests record."""

    def __init__(self, path: Path, *, wal: bool = False):
        self.path = path
        self.db = sqlite3.connect(path, isolation_level=None)
        OPEN.append(self.db)
        if wal:
            self.db.execute("PRAGMA journal_mode = WAL")
            self.db.execute("PRAGMA wal_autocheckpoint = 0")
        for statement in SCHEMA:
            self.db.execute(statement)
        self.db.executemany("INSERT INTO players VALUES (?, ?, ?, '2026-12-20', '2026-12-20')",
                            [(n, uuid.UUID(PLAYERS[n]).bytes, f"Example{n}") for n in (1, 2, 3, 4)])
        self.db.executemany("INSERT INTO ActionIdentifiers VALUES (?, ?)", [(1, "block-place"), (2, "block-break")])
        self.db.executemany("INSERT INTO sources VALUES (?, ?)", [(1, "player"), (2, "command"), (3, "fire"), (4, "redstone")])
        self.db.executemany("INSERT INTO ObjectIdentifiers VALUES (?, ?)", [
            (1, "minecraft:air"), (2, "minecraft:stone"), (3, "minecraft:water"), (4, "minecraft:lava"),
            (5, "minecraft:oak_planks"), (6, "minecraft:fire"), (7, "minecraft:cave_air")])
        self.db.execute("INSERT INTO worlds VALUES (1, 'minecraft:overworld')")

    @classmethod
    def reopen(cls, path: Path) -> "Ledger":
        """The database already at path, as an earlier stop left it."""
        opened = cls.__new__(cls)
        opened.path = path
        opened.db = sqlite3.connect(path, isolation_level=None)
        OPEN.append(opened.db)
        return opened

    def put(self, count: int, who: int | None, *, source: int = 1, action: int = 1, item: int = 2, rolled: bool = False) -> None:
        self.db.executemany(
            "INSERT INTO actions (action_id, time, x, y, z, world_id, object_id, old_object_id, source, player_id, rolled_back) "
            "VALUES (?, '2026-12-20', 0, 0, 0, 1, ?, 1, ?, ?, ?)", [(action, item, source, who, int(rolled))] * count)

    def history(self) -> None:
        """40 actions, 15 of them placements by hand (12 and 3), and the rest are not."""
        self.put(12, 1)
        self.put(3, 2)
        self.put(11, 1, source=2)
        self.put(4, 1, source=3)
        self.put(5, 1, action=2)
        self.put(2, 1, item=3)
        self.put(3, None, source=4)

    def later(self) -> None:
        """Counts for players 1, 2, 3 and 4 of 5, 5, 2 and 3, and 17 actions that earn nothing."""
        self.put(5, 1)
        self.put(5, 2, item=5)
        self.put(2, 3)
        self.put(3, 4)
        self.put(13, 1, source=2)
        self.put(2, 2, item=4)
        self.put(1, 2, action=2)
        self.put(2, 3, item=6)
        self.put(2, 3, item=7)

    def purge(self) -> None:
        self.db.execute("DELETE FROM actions")

    def close(self) -> None:
        self.db.close()
