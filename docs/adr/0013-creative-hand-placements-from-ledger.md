# ADR 0013. Count Creative hand placements from Ledger

Proposed on December 21, 2026. Craig asked for **Blocks placed** as a goal activity for Creative, beside the goals on [ADR 0012](0012-family-goals-read-world-totals.md)'s readings. It measures building effort: blocks a player placed by hand, not blocks that remain.

## Decision

Ledger 1.3.25 is already pinned and on for Creative ([ADR 0010](0010-fabric-and-neoforge-worlds.md#amendment-for-ledger-2026-12-17)). Its `BlockItemMixin` logs a vanilla placement success as `block-place` with source `player` and the server's UUID. `fill`, WorldEdit and other commands log source `command`, and fire, fluids and redstone have their own sources, so a bulk edit earns nothing. The game's `minecraft:used` statistic cannot stand in: 26.3 also credits it when a held item goes into a decorated pot or a composter.

At an ordinary stop of `creative`, after the game has settled and before the stop's fingerprint, the adapter reads the stopped level's `ledger.sqlite` and updates one checkpoint in the same level, `family-placements.json`: a random generation, the highest action id counted and each player's cumulative count under the reading digest of ADR 0012. The checkpoint is archived with the world and in the fingerprint the repeated-drain rule compares, so a repeated drain neither writes nor counts again. A restore brings back the checkpoint and the database that belong together.

Only rows after the checkpoint's id are counted. Ledger's tables use `INTEGER PRIMARY KEY AUTOINCREMENT`, so the committed high-water mark in `sqlite_sequence` keeps rising when its 30-day purge deletes rows. Counting ids rather than subtracting row counts means a purge cannot lower or raise a score.

A level with no checkpoint starts a new generation at the database's current high-water mark, with no history counted. So does a database whose mark is below the checkpoint's. Placements are never compared across generations, which keeps work done before a goal, or before a restore or a replaced database, out of it. A fresh database with no actions is a real zero.

Counted rows are `block-place` by source `player` of a block that is not air, water, lava or fire. A placement counts once even if the block is later broken or the action rolled back.

The database is untrusted. The adapter checks that the pinned `mods/ledger.jar` is installed, that the level has a `level.dat`, and that the database is the pinned schema (exactly its seven tables and no view, trigger or virtual table). It copies `ledger.sqlite`, and a committed `ledger.sqlite-wal`, with descriptors that follow no link into a private scratch folder, within a size and a time bound. SQLite rebuilds the shared-memory file there. A rollback journal, or a log beside a database that is not in WAL mode, ends the read. The copy is read with SELECTs only. The source files are never written. An unexpected file or link in place of the checkpoint is left as it is and no placements are kept.

Placements are optional. A stop that cannot keep them still archives, reads the five counters and prints one fixed warning that names no one.

The reading of ADR 0012 gains `schema: 2` and `placements: {generation, counts}` only for a Creative stop that kept a checkpoint. Every other reading stays schema 1, byte for byte as before. No file holds a name or a raw UUID.

The Launcher reads schema 1 and schema 2. A schema 2 reading is valid only for `creative`. A fault in its placements never makes the five counters unreadable. `GET /server/totals?world=creative` adds `totals.blocks_placed`, the sum of the checkpoint's counts, only when the newest stop has valid placements; a present `0` is a real zero. `counter=blocks_placed` is valid only for `creative` (`400` otherwise) and ranks the positive gain of each digest between the goal's starting reading and the newest confirmed stop before the cutoff, with the same ties, allowlist names and signed-site rules as the other counters. No placements at the start answers `404 no_totals`. No placements at the sample, a fault, or another generation answers `502 totals_unconfirmed`.

## Consequences

- The site can deploy before the Minecraft change. An older Launcher refuses the new counter and a newer Launcher serves the old five-counter goals from schema 1 readings unchanged.
- A goal on blocks placed needs a Creative stop made with this adapter and Ledger on, as its baseline. The Admin must start a new activity explicitly, and a replacement discards the old progress.
- **Rollback.** The previous Launcher accepts only schema 1 and refuses `blocks_placed`. After a rollback to it, a Creative reading with placements is unreadable, so Creative's goals report `502` until the next stop, which the adapter it carries writes as schema 1. Stop Creative once after a rollback.
- A removed Ledger, a Python without `sqlite3`, a database over the bound or a corrupt checkpoint stops placements and leaves the five counters alone. Remove a corrupt `family-placements.json` from the level to start a new generation.
- Rejected: a separate reading object (the Launcher's role may read only the reading keys of ADR 0012, and a new prefix would need new IAM); a vanilla statistic, advancement or datapack (ambiguous, and new moving parts in a pinned game); subtracting the database's row counts over the goal window (a purge made the probe count 4 of 12); reading the live database (a running game holds it).
