# ADR 0013. Count Creative hand placements from Ledger

Accepted on December 21, 2026. **Blocks placed** is another activity for Creative’s single family goal. [ADR 0012](0012-family-goals-read-world-totals.md) still governs the two readings used for progress, the optional username leaderboard and who can see it.

## Decision

Use the [Ledger 1.3.25](https://github.com/QuiltServerTools/Ledger/releases/tag/1.3.25) already enabled by default in Creative. Its `BlockItemMixin` records a successful placement. Count each `block-place` action with source `player` and a player UUID, excluding air, water, lava and fire. Commands such as `fill` can have a player UUID but have a different source. Breaking a block or rolling the change back later leaves the earned point in place. The vanilla `minecraft:used` statistic can also rise when a player puts a block item into a decorated pot, so it cannot measure placements.

At a normal stop, the adapter waits for the game to settle. It checks the installed Ledger jar against the pin and reads the level’s database from a private copy. The copy includes the write-ahead log when present. SQLite replays committed transactions and builds its own shared-memory file there. No source database file is opened by SQLite. The adapter refuses links, a pending rollback journal, unexpected tables, views, triggers and virtual tables.

The first successful read creates `family-placements.json` in the level folder. It records a random generation, the latest action ID and cumulative counts keyed by the World-specific digests from ADR 0012. The first reading counts no history. Later stops add only actions above the saved ID. Ledger uses SQLite autoincrement IDs, so a normal 30-day purge leaves the last allocated ID intact. Subtracting the two stops’ row counts would lose progress as prior rows expire.

Write the checkpoint before taking the backup fingerprint. An unchanged repeat drain reuses the backup. A restore brings the checkpoint and database back together. A missing checkpoint or an action sequence below the saved ID starts a new generation. A malformed checkpoint is left untouched.

## Consequences

- Only a Creative stop with a valid checkpoint writes schema 2. It adds `placements` with the generation and counts. The checkpoint and reading contain no player names, raw UUIDs or block positions. The same S3 key and permissions cover both formats. Other stops keep schema 1.
- The adapter limits the database and log together to 512 MiB and checks a 20-second budget while copying and querying. These bounds limit scratch space and time spent on an optional reading during shutdown. A failure leaves the backup and ordinary statistics independent of Ledger.
- The Launcher accepts both schemas. The site may deploy first. An absent placement count prevents starting that activity, while a real zero is valid. Missing or incompatible readings cause [the documented errors](../operations/launcher.md). The Launcher never compares different generations.
- Rolling the Launcher back to the version that reads only schema 1 makes placement goals unavailable. Existing five-counter goals with a schema 1 baseline recover when their sample also uses schema 1. A schema 2 baseline still needs the newer reader. Keep that reader available when rolling back a writer.
