"""Creative's hand placements: the stop counts them from Ledger's database into a checkpoint and a reading (ADR 0013).

The database is built from the DDL that Ledger 1.3.25 runs (tests/fixtures/ledger) and holds invented players only.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import sys
import tarfile
import tempfile
import unittest
import unittest.mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))

import minecraft_crafty as crafty  # noqa: E402
from ledger_fixture import OPEN, PLAYERS, Ledger  # noqa: E402
from test_minecraft_crafty import SERVER_ID, FakeAPI, FakeHost, config, provisioned, stats_document, utc  # noqa: E402

FAMILY_GOALS = ROOT / "tests" / "fixtures" / "family-goals"
JAR = b"the pinned ledger jar"
FIRST, SECOND, THIRD = "20261222T030000Z", "20261222T040000Z", "20261222T050000Z"
NOTHING = "the pinned Ledger or the level is missing"
UNTRUSTED = "the Ledger files cannot be trusted"
SCHEMA_REFUSED = "the Ledger database is not the one the pinned Ledger writes"
GENERATION = "c0ffee00c0ffee00c0ffee00c0ffee00"


def player(number: int) -> str:
    return PLAYERS[number]


def digest(number: int) -> str:
    return crafty.reading_digest("creative", player(number))


class PlacementCase(unittest.TestCase):
    def setUp(self):
        self.addCleanup(lambda: [db.close() for db in OPEN])
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.server = self.root / "crafty" / "servers" / SERVER_ID
        self.level = self.server / "creative"
        self.level.mkdir(parents=True)
        (self.level / "level.dat").write_bytes(b"level")
        (self.server / "mods").mkdir()
        (self.server / "mods" / "ledger.jar").write_bytes(JAR)
        (self.server / "server.properties").write_bytes(b"level-name=creative\n")
        pinned = json.loads((ROOT / "runtime" / "crafty" / "server.json").read_text())
        pinned["mods"]["ledger"]["sha256"] = hashlib.sha256(JAR).hexdigest()
        manifest = self.root / "server.json"
        manifest.write_text(json.dumps(pinned))
        patch = unittest.mock.patch.object(crafty, "MANIFEST", manifest)
        patch.start()
        self.addCleanup(patch.stop)
        provisioned(self.root, "creative")
        self.api = FakeAPI(running=True, name="creative")
        self.host = FakeHost(self.api)
        self.adapter = crafty.Adapter(config(self.root, "creative"), self.api, self.host)
        self.database = Ledger(self.level / "ledger.sqlite")

    @property
    def checkpoint_path(self) -> Path:
        return self.level / crafty.PLACEMENT_FILE

    def checkpoint(self) -> dict:
        return json.loads(self.checkpoint_path.read_text())

    def stop(self, stamp: str = FIRST) -> tuple[dict, str]:
        self.host.now = lambda: utc(stamp)
        self.api.is_running = True
        with contextlib.redirect_stderr(io.StringIO()) as warnings:
            result = self.adapter.stop("creative")
        return result, warnings.getvalue()

    def reading(self, stamp: str = FIRST) -> dict:
        return json.loads(self.host.stored[f"instances/creative/readings/{stamp}.json"])

    def warning(self, reason: str) -> str:
        return f"warning: no placement checkpoint kept for this stop: {reason}\n"

    def assertPlacements(self, stamp: str, counts: dict) -> dict:
        placements = self.reading(stamp)["placements"]
        self.assertEqual(placements["counts"], counts)
        self.assertEqual(placements["generation"], self.checkpoint()["generation"])
        return placements

    def assertUnavailable(self, reason: str, stamp: str = FIRST) -> None:
        result, warnings = self.stop(stamp)
        self.assertEqual((result["backup"], warnings), ("complete", self.warning(reason)))
        reading = self.reading(stamp)
        self.assertEqual((reading["schema"], "placements" in reading), (1, False))


class BaselineAndPurgeTests(PlacementCase):
    def test_the_first_stop_records_no_history_and_a_later_stop_after_a_purge_records_exactly_the_new_placements(self):
        self.database.history()
        result, warnings = self.stop(FIRST)
        self.assertEqual((result["backup"], warnings), ("complete", ""))
        generation = self.assertPlacements(FIRST, {})["generation"]
        self.assertRegex(generation, r"^[0-9a-f]{32}$")
        self.assertEqual(self.checkpoint(), {"schema": 1, "generation": generation, "last_id": 40, "counts": {}})
        self.database.purge()
        self.database.later()
        self.assertEqual(self.stop(SECOND)[1], "")
        self.assertPlacements(SECOND, {digest(1): 5, digest(2): 5, digest(3): 2, digest(4): 3})
        self.assertEqual(self.checkpoint(), {"schema": 1, "generation": generation, "last_id": 75,
                                             "counts": {digest(1): 5, digest(2): 5, digest(3): 2, digest(4): 3}})
        self.assertEqual(self.reading(FIRST)["placements"]["counts"], {})

    def test_the_counts_are_cumulative_and_a_third_stop_adds_only_what_is_new(self):
        self.database.history()
        self.stop(FIRST)
        self.database.later()
        self.stop(SECOND)
        self.database.put(4, 1)
        self.database.put(1, 3, source=2)
        self.stop(THIRD)
        self.assertPlacements(THIRD, {digest(1): 9, digest(2): 5, digest(3): 2, digest(4): 3})

    def test_a_player_may_place_a_block_that_is_later_rolled_back_and_it_still_counts_once(self):
        self.database.history()
        self.stop(FIRST)
        self.database.put(3, 1, rolled=True)
        self.stop(SECOND)
        self.assertPlacements(SECOND, {digest(1): 3})

    def test_only_a_players_own_placements_of_construction_blocks_count(self):
        self.database.history()
        self.stop(FIRST)
        for source in (2, 3, 4):
            self.database.put(2, 1, source=source)
        self.database.put(2, 1, action=2)
        for item in (1, 3, 4, 6, 7):
            self.database.put(2, 1, item=item)
        self.database.put(2, None)
        self.database.put(1, 2, item=5)
        self.stop(SECOND)
        self.assertPlacements(SECOND, {digest(2): 1})

    def test_a_fresh_database_with_no_actions_is_a_real_zero_and_the_next_stop_counts_from_it(self):
        self.assertEqual(self.stop(FIRST)[1], "")
        self.assertPlacements(FIRST, {})
        self.assertEqual(self.checkpoint()["last_id"], 0)
        self.database.put(3, 2)
        self.stop(SECOND)
        self.assertPlacements(SECOND, {digest(2): 3})

    def test_the_reading_keeps_the_five_counters_and_no_one_without_statistics_joins_them(self):
        (self.level / "stats").mkdir()
        (self.level / "stats" / f"{player(1)}.json").write_bytes(stats_document(**{"minecraft:custom": {"minecraft:mob_kills": 4}}))
        self.database.put(3, 2)
        self.stop(FIRST)
        self.database.put(3, 2)
        self.stop(SECOND)
        reading = self.reading(SECOND)
        self.assertEqual(reading["schema"], 2)
        self.assertEqual(list(reading["players"]), [digest(1)])
        self.assertEqual(reading["players"][digest(1)]["mob_kills"], 4)
        self.assertEqual(reading["placements"]["counts"], {digest(2): 3})
        self.assertEqual(set(reading), {"schema", "world", "taken_at", "players", "placements"})

    def test_the_two_stops_are_the_readings_the_launcher_reads_in_its_tests(self):
        """tests/fixtures/family-goals holds these readings; lambda/launcher/totals_placements_test.go answers from them."""
        (self.level / "stats").mkdir()
        statistics = self.level / "stats" / f"{player(1)}.json"
        statistics.write_bytes(stats_document(**{"minecraft:crafted": {"minecraft:torch": 10}}))
        self.database.history()
        with unittest.mock.patch.object(crafty.secrets, "token_hex", return_value=GENERATION):
            self.stop(FIRST)
        statistics.write_bytes(stats_document(**{"minecraft:crafted": {"minecraft:torch": 14}}))
        self.database.purge()
        self.database.later()
        self.stop(SECOND)
        for stamp, name in ((FIRST, "before"), (SECOND, "after")):
            self.assertEqual(self.host.stored[f"instances/creative/readings/{stamp}.json"],
                             (FAMILY_GOALS / f"creative-reading-{name}.json").read_bytes())

    def test_the_checkpoint_and_the_reading_hold_no_name_identity_or_path(self):
        self.database.history()
        self.stop(FIRST)
        self.database.later()
        self.stop(SECOND)
        published = self.host.stored[f"instances/creative/readings/{SECOND}.json"] + self.checkpoint_path.read_bytes()
        for private in (*PLAYERS[1:], "Example1", "Example2", "minecraft:", str(self.root), "ledger"):
            self.assertNotIn(private.encode(), published)


class OldReadingTests(PlacementCase):
    def test_creative_without_placements_stores_the_reading_it_always_did(self):
        self.database.history()
        (self.level / "stats").mkdir()
        (self.level / "stats" / f"{player(1)}.json").write_bytes(stats_document(**{"minecraft:crafted": {"minecraft:torch": 10}}))
        (self.server / "mods" / "ledger.jar").unlink()
        self.assertUnavailable(NOTHING)
        body = self.host.stored[f"instances/creative/readings/{FIRST}.json"]
        self.assertEqual(body, json.dumps({"schema": 1, "world": "creative", "taken_at": "2026-12-22T03:00:00Z", "players": {
            digest(1): {"crafted": 10, "diamond_ore": 0, "ender_dragon": 0, "logs": 0, "mob_kills": 0}}},
            sort_keys=True, separators=(",", ":")).encode() + b"\n")

    def test_the_other_worlds_stop_never_looks_for_ledger(self):
        with unittest.mock.patch.object(crafty._Placements, "update", side_effect=AssertionError("looked")):
            for world in ("survival", "adventure", "family"):
                self.assertIsNone(self.adapter.keep_placements(world, {}))


class StopTests(PlacementCase):
    def archived(self, stamp: str) -> tarfile.TarFile:
        return tarfile.open(fileobj=io.BytesIO(self.host.stored[f"instances/creative/crafty/{stamp}.tar.gz"]))

    def test_the_checkpoint_is_in_the_archive_and_in_the_fingerprint_the_stop_records(self):
        self.database.history()
        self.stop(FIRST)
        self.database.later()
        self.stop(SECOND)
        with self.archived(SECOND) as bundle:
            self.assertEqual(bundle.extractfile("creative/creative/family-placements.json").read(), self.checkpoint_path.read_bytes())
        state = json.loads((self.root / "crafty" / "state" / "creative.json").read_text())
        self.assertEqual(state["fingerprint"], crafty.fingerprint(self.server))
        self.assertIsNotNone(self.adapter.unchanged_backup("creative"))

    def test_a_repeated_drain_of_an_unchanged_world_counts_and_stores_nothing_twice(self):
        self.database.history()
        self.stop(FIRST)
        self.database.later()
        self.host.now = lambda: utc(SECOND)
        self.adapter.host_drain()
        first = self.checkpoint_path.read_bytes()
        stored = dict(self.host.stored)
        self.host.calls.clear()
        self.host.now = lambda: utc(THIRD)
        self.adapter.host_drain()
        self.assertEqual(self.checkpoint_path.read_bytes(), first)
        self.assertEqual(self.host.stored, stored)
        self.assertEqual([call for call in self.host.calls if call[:2] == ("s3", "put-reading")], [])

    def test_a_repeat_after_the_world_changed_reads_no_row_again(self):
        self.database.history()
        self.stop(FIRST)
        self.database.later()
        self.stop(SECOND)
        first = self.checkpoint_path.read_bytes()
        (self.server / "touched.txt").write_text("changed by the operator")
        self.stop(THIRD)
        self.assertEqual(self.checkpoint_path.read_bytes(), first)
        self.assertEqual(self.reading(THIRD)["placements"], self.reading(SECOND)["placements"])

    def test_the_source_database_is_never_written_and_the_scratch_copy_is_removed(self):
        self.database.history()
        before = (self.level / "ledger.sqlite").read_bytes()
        self.stop(FIRST)
        self.assertEqual((self.level / "ledger.sqlite").read_bytes(), before)
        self.assertEqual(sorted(path.name for path in self.level.iterdir()),
                         ["family-placements.json", "ledger.sqlite", "level.dat"])
        self.assertEqual(list((self.root / "crafty" / "staging").iterdir()), [])

    def test_only_the_creative_world_is_read_and_another_world_gets_no_checkpoint_or_warning(self):
        survival = self.root / "other"
        (survival / "survival").mkdir(parents=True)
        (survival / "mods").mkdir()
        (survival / "mods" / "ledger.jar").write_bytes(JAR)
        (survival / "server.properties").write_bytes(b"level-name=survival\n")
        Ledger(survival / "survival" / "ledger.sqlite").put(3, 1)
        with unittest.mock.patch.object(crafty.Adapter, "server_dir", return_value=survival):
            self.assertIsNone(self.adapter.keep_placements("survival", {}))
        self.assertEqual(sorted(path.name for path in (survival / "survival").iterdir()), ["ledger.sqlite"])

    def test_a_broken_extra_never_stops_the_stop_the_five_counters_or_the_backup(self):
        (self.level / "stats").mkdir()
        (self.level / "stats" / f"{player(1)}.json").write_bytes(stats_document(**{"minecraft:custom": {"minecraft:mob_kills": 4}}))
        (self.server / "mods" / "ledger.jar").unlink()
        self.assertUnavailable(NOTHING)
        self.assertEqual(self.reading()["players"][digest(1)]["mob_kills"], 4)
        self.assertEqual(self.adapter.status("creative")["backup"], "complete")
        self.assertFalse(self.checkpoint_path.exists())

    def test_an_unexpected_failure_prints_one_fixed_warning(self):
        with unittest.mock.patch.object(crafty._Placements, "update", side_effect=RuntimeError("Example1 secret")):
            result, warnings = self.stop(FIRST)
        self.assertEqual((result["backup"], warnings), ("complete", self.warning("unexpected failure")))


class RefusalTests(PlacementCase):
    def test_a_missing_disabled_or_other_ledger_jar_means_no_placements(self):
        self.database.history()
        for change in (lambda: (self.server / "mods" / "ledger.jar").write_bytes(b"another jar"),
                       lambda: (self.server / "mods" / "ledger.jar").unlink()):
            change()
            self.host.stored.clear()
            (self.root / "crafty" / "state" / "creative.json").unlink(missing_ok=True)
            self.assertUnavailable(NOTHING)
            self.assertFalse(self.checkpoint_path.exists())

    def test_a_missing_level_or_database_means_no_placements(self):
        (self.level / "level.dat").unlink()
        self.assertUnavailable(NOTHING)
        (self.level / "level.dat").write_bytes(b"level")
        (self.level / "ledger.sqlite").rename(self.level / "ledger.sqlite.moved")
        self.host.stored.clear()
        self.assertUnavailable("the level has no Ledger database", SECOND)

    def test_a_linked_database_is_never_followed(self):
        outside = self.root / "outside.sqlite"
        (self.level / "ledger.sqlite").rename(outside)
        (self.level / "ledger.sqlite").symlink_to(outside)
        self.assertUnavailable(UNTRUSTED)
        self.assertTrue((self.level / "ledger.sqlite").is_symlink())

    def test_a_rollback_journal_or_a_log_without_wal_mode_cannot_be_trusted(self):
        (self.level / "ledger.sqlite-journal").write_bytes(b"pending")
        self.assertUnavailable(UNTRUSTED)
        (self.level / "ledger.sqlite-journal").unlink()
        (self.level / "ledger.sqlite-wal").write_bytes(b"x" * 64)
        self.host.stored.clear()
        self.assertUnavailable(UNTRUSTED, SECOND)
        self.assertEqual((self.level / "ledger.sqlite-wal").read_bytes(), b"x" * 64)

    def test_an_empty_log_is_nothing_pending(self):
        (self.level / "ledger.sqlite-wal").write_bytes(b"")
        (self.level / "ledger.sqlite-journal").write_bytes(b"")
        self.assertEqual(self.stop(FIRST)[1], "")

    def test_an_unexpected_schema_or_a_corrupt_database_is_refused(self):
        self.database.history()
        statements = ["CREATE VIEW seen AS SELECT * FROM players", "CREATE TABLE extra (x)", "DROP TABLE worlds",
                      "CREATE TRIGGER t AFTER INSERT ON players BEGIN DELETE FROM actions; END",
                      "UPDATE sqlite_sequence SET seq = 5 WHERE name = 'actions'",
                      "INSERT INTO sqlite_sequence VALUES ('actions', 99)"]
        for statement in statements:
            with self.subTest(statement):
                self.database.db.execute(statement)
                self.host.stored.clear()
                (self.root / "crafty" / "state" / "creative.json").unlink(missing_ok=True)
                self.assertUnavailable(SCHEMA_REFUSED)
                self.assertFalse(self.checkpoint_path.exists())
                self.database.close()
                (self.level / "ledger.sqlite").unlink()
                self.database = Ledger(self.level / "ledger.sqlite")
                self.database.history()
        (self.level / "ledger.sqlite").write_bytes(b"not a database " * 1000)
        self.host.stored.clear()
        self.assertUnavailable("the Ledger database could not be read")

    def test_a_faulty_player_id_is_refused(self):
        self.database.history()
        self.stop(FIRST)
        self.database.db.execute("UPDATE players SET player_id = x'0102' WHERE id = 2")
        self.database.put(1, 2)
        self.assertUnavailable("the Ledger database could not be read", SECOND)

    def test_the_work_is_bounded_in_size_players_and_time(self):
        self.database.history()
        self.stop(FIRST)
        self.database.put(2, 1)
        self.database.put(2, 2)
        cases = [("PLACEMENT_DATABASE_LIMIT", 100, "the Ledger database is too large"),
                 ("READING_PLAYERS", 1, "Ledger has too many players' placements")]
        for name, value, reason in cases:
            with self.subTest(name), unittest.mock.patch.object(crafty, name, value):
                self.host.stored.clear()
                (self.root / "crafty" / "state" / "creative.json").unlink(missing_ok=True)
                self.assertUnavailable(reason, SECOND)
        with unittest.mock.patch.object(crafty, "PLACEMENT_SECONDS", -1):
            self.host.stored.clear()
            (self.root / "crafty" / "state" / "creative.json").unlink(missing_ok=True)
            self.assertUnavailable("reading the statistics took too long", SECOND)

    def test_python_without_sqlite_only_loses_the_extra(self):
        with unittest.mock.patch.dict(sys.modules, {"sqlite3": None}):
            self.assertUnavailable("Python has no sqlite3")

    def test_an_unexpected_checkpoint_is_preserved_and_never_followed_or_replaced(self):
        self.database.history()
        keep = self.root / "unrelated.txt"
        keep.write_text("unrelated")
        self.checkpoint_path.symlink_to(keep)
        self.assertUnavailable("the placement checkpoint is not a valid file")
        self.assertTrue(self.checkpoint_path.is_symlink())
        self.assertEqual(keep.read_text(), "unrelated")
        self.checkpoint_path.unlink()
        self.checkpoint_path.mkdir()
        (self.checkpoint_path / "other").write_text("kept")
        self.host.stored.clear()
        self.assertUnavailable("the placement checkpoint is not a valid file", SECOND)
        self.assertEqual((self.checkpoint_path / "other").read_text(), "kept")

    def test_a_malformed_checkpoint_is_refused_and_left_as_it_is(self):
        good = {"schema": 1, "generation": "a" * 32, "last_id": 5, "counts": {digest(1): 2}}
        faults = {"not json": b"{", "list": b"[]", "extra key": json.dumps({**good, "x": 1}).encode(),
                  "schema": json.dumps({**good, "schema": 2}).encode(), "generation": json.dumps({**good, "generation": "A" * 32}).encode(),
                  "negative id": json.dumps({**good, "last_id": -1}).encode(), "big id": json.dumps({**good, "last_id": 2**31}).encode(),
                  "bool id": json.dumps({**good, "last_id": True}).encode(),
                  "bad digest": json.dumps({**good, "counts": {"abc": 1}}).encode(),
                  "negative": json.dumps({**good, "counts": {digest(1): -1}}).encode(),
                  "float": json.dumps({**good, "counts": {digest(1): 1.5}}).encode(),
                  "too big": json.dumps({**good, "counts": {digest(1): crafty.SAFE_INTEGER + 1}}).encode(),
                  "too large": b" " * (crafty.PLACEMENT_FILE_LIMIT + 1)}
        for name, data in faults.items():
            with self.subTest(name):
                self.checkpoint_path.write_bytes(data)
                self.host.stored.clear()
                (self.root / "crafty" / "state" / "creative.json").unlink(missing_ok=True)
                self.assertUnavailable("the placement checkpoint is not a valid file")
                self.assertEqual(self.checkpoint_path.read_bytes(), data)


class GenerationTests(PlacementCase):
    def test_a_level_that_arrives_without_the_checkpoint_starts_a_new_generation_at_its_current_database(self):
        self.database.history()
        self.stop(FIRST)
        before = self.checkpoint()
        self.database.later()
        self.checkpoint_path.unlink()
        self.assertEqual(self.stop(SECOND)[1], "")
        after = self.checkpoint()
        self.assertNotEqual(after["generation"], before["generation"])
        self.assertEqual((after["counts"], after["last_id"]), ({}, 75))
        self.assertEqual(self.reading(SECOND)["placements"], {"generation": after["generation"], "counts": {}})

    def test_a_database_behind_the_checkpoint_starts_a_new_generation_and_never_scores_against_the_old_one(self):
        self.database.history()
        self.stop(FIRST)
        self.database.later()
        self.stop(SECOND)
        old = self.checkpoint()
        self.database.close()
        (self.level / "ledger.sqlite").unlink()
        self.database = Ledger(self.level / "ledger.sqlite")
        self.database.put(4, 2)
        self.stop(THIRD)
        new = self.checkpoint()
        self.assertNotEqual(new["generation"], old["generation"])
        self.assertEqual((new["counts"], new["last_id"]), ({}, 4))

    def test_a_restored_older_archive_brings_its_own_checkpoint_and_database(self):
        self.database.history()
        self.stop(FIRST)
        archived = self.checkpoint_path.read_bytes()
        database = (self.level / "ledger.sqlite").read_bytes()
        self.database.later()
        self.stop(SECOND)
        self.database.close()
        (self.level / "ledger.sqlite").write_bytes(database)
        self.checkpoint_path.write_bytes(archived)
        Ledger.reopen(self.level / "ledger.sqlite").put(2, 3)
        self.stop(THIRD)
        self.assertEqual(self.checkpoint()["counts"], {digest(3): 2})
        self.assertEqual(self.checkpoint()["generation"], json.loads(archived)["generation"])


class WalTests(PlacementCase):
    """Ledger runs SQLite in WAL mode, so a game that was killed leaves committed rows only in the -wal file."""

    def setUp(self):
        super().setUp()
        self.database.close()
        (self.level / "ledger.sqlite").unlink()

    def crashed(self, populate) -> Ledger:
        """A WAL database with the rows `populate` commits left in its log, as a killed game leaves it: the copy
        has no -shm and nothing was checkpointed."""
        home = self.root / "live"
        home.mkdir(exist_ok=True)
        live = Ledger(home / "ledger.sqlite", wal=True)
        populate(live)
        for name in ("ledger.sqlite", "ledger.sqlite-wal"):
            (self.level / name).write_bytes((home / name).read_bytes())
        self.assertGreater((self.level / "ledger.sqlite-wal").stat().st_size, 0)
        return live

    def test_a_cleanly_closed_wal_database_reads_with_no_log(self):
        home = self.root / "live"
        home.mkdir()
        live = Ledger(home / "ledger.sqlite", wal=True)
        live.history()
        live.close()
        self.assertFalse((home / "ledger.sqlite-wal").exists())
        (self.level / "ledger.sqlite").write_bytes((home / "ledger.sqlite").read_bytes())
        self.assertEqual(self.stop(FIRST)[1], "")
        self.assertEqual((self.checkpoint()["counts"], self.checkpoint()["last_id"]), ({}, 40))

    def test_a_committed_row_that_only_the_log_holds_is_counted(self):
        live = self.crashed(lambda ledger: ledger.history())
        self.assertEqual(self.stop(FIRST)[1], "")
        self.assertEqual(self.checkpoint()["last_id"], 40)
        live.put(5, 1)
        live.put(2, 3, item=5)
        live.put(6, 2, source=2)
        alone = self.root / "alone.sqlite"
        alone.write_bytes((self.level / "ledger.sqlite").read_bytes())
        with contextlib.closing(sqlite3.connect(alone)) as source, self.assertRaises(sqlite3.OperationalError):
            source.execute("SELECT count(*) FROM actions")
        for name in ("ledger.sqlite", "ledger.sqlite-wal"):
            (self.level / name).write_bytes((self.root / "live" / name).read_bytes())
        live.close()
        wal_before = (self.level / "ledger.sqlite-wal").read_bytes()
        db_before = (self.level / "ledger.sqlite").read_bytes()
        self.assertEqual(self.stop(SECOND)[1], "")
        self.assertEqual(self.checkpoint()["counts"], {digest(1): 5, digest(3): 2})
        self.assertEqual(self.checkpoint()["last_id"], 40 + 5 + 2 + 6)
        self.assertEqual(((self.level / "ledger.sqlite-wal").read_bytes(), (self.level / "ledger.sqlite").read_bytes()),
                         (wal_before, db_before))
        self.assertFalse((self.level / "ledger.sqlite-shm").exists())

    def test_a_log_is_copied_to_the_scratch_with_no_shared_memory_file_and_a_repeat_adds_nothing(self):
        self.crashed(lambda ledger: ledger.history())
        (self.level / "ledger.sqlite-shm").write_bytes(b"stale index that must not be copied")
        self.assertEqual(self.stop(FIRST)[1], "")
        first = self.checkpoint_path.read_bytes()
        (self.server / "touched.txt").write_text("changed")
        self.stop(SECOND)
        self.assertEqual(self.checkpoint_path.read_bytes(), first)
        self.assertEqual((self.level / "ledger.sqlite-shm").read_bytes(), b"stale index that must not be copied")

    def test_an_uncommitted_tail_of_the_log_is_not_counted(self):
        live = self.crashed(lambda ledger: ledger.history())
        self.stop(FIRST)
        live.db.execute("BEGIN")
        live.put(9, 1)
        for name in ("ledger.sqlite", "ledger.sqlite-wal"):
            (self.level / name).write_bytes((self.root / "live" / name).read_bytes())
        live.db.execute("ROLLBACK")
        live.close()
        self.assertEqual(self.stop(SECOND)[1], "")
        self.assertEqual(self.checkpoint()["counts"], {})

    def test_a_log_that_is_a_link_or_too_large_is_never_trusted(self):
        self.crashed(lambda ledger: ledger.history())
        log = self.level / "ledger.sqlite-wal"
        saved = log.read_bytes()
        outside = self.root / "outside-wal"
        outside.write_bytes(saved)
        log.unlink()
        log.symlink_to(outside)
        self.assertUnavailable(UNTRUSTED)
        self.assertTrue(log.is_symlink())
        log.unlink()
        log.write_bytes(saved)
        with unittest.mock.patch.object(crafty, "PLACEMENT_DATABASE_LIMIT", len((self.level / "ledger.sqlite").read_bytes()) + 10):
            self.host.stored.clear()
            self.assertUnavailable("the Ledger database is too large", SECOND)
        self.assertEqual(log.read_bytes(), saved)

    def test_a_corrupt_log_that_sqlite_cannot_replay_adds_nothing_it_would_not_commit(self):
        self.crashed(lambda ledger: ledger.history())
        self.stop(FIRST)
        log = self.level / "ledger.sqlite-wal"
        garbage = bytearray(log.read_bytes())
        garbage[:32] = b"\0" * 32
        log.write_bytes(bytes(garbage))
        result, warnings = self.stop(SECOND)
        self.assertEqual(result["backup"], "complete")
        self.assertEqual(self.checkpoint()["counts"], {})
        self.assertIn(warnings, ("", self.warning("the Ledger database could not be read")))


if __name__ == "__main__":
    unittest.main()
