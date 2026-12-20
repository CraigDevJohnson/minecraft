# ADR 0012. Read family goal progress from two World stops

Accepted on December 20, 2026. The Owner approved [a shared goal and a username leaderboard](https://github.com/CraigDevJohnson/the-lobby/issues/281) for each World. Minecraft Admin decides whether to show the leaderboard for that goal. Only signed-in Members with Minecraft access can see it.

A World host is usually off when the family checks its progress. Its statistics are on the host. The Launcher needs a small record of each stop it can read without starting the host or opening an archive.

## Decision

After the host has verified an ordinary archive and recorded the backup as complete, it reads each player's statistics. A file in `<level>/players/stats` takes precedence over a file for the same identity in the older `<level>/stats` directory. Linked Bedrock play already uses the Java identity.

The host writes `instances/<world>/readings/<archive stamp>.json` once. Each record holds the schema version, World, stop time and five counters per player. The key for a player is the SHA-256 digest of `minecraft-reading:v1:<world>:<uuid>`. The file contains no names or raw UUIDs. Anyone who knows an account's UUID can calculate its digest, so the file stays private.

A failed reading prints one warning without player details. It cannot invalidate a completed backup or prevent shutdown. Repeating a drain on the same unchanged backup writes no second reading. Keeping readings outside `crafty/` preserves the archive selection, pruning and recovery rules.

The site stores the goal settings and the starting stop time. For each goal the Launcher finds the newest confirmed ordinary stop before the exclusive cutoff. It subtracts each player's starting counter from their counter at that stop. A new player starts at zero. A decrease after a restore contributes zero. The family total includes contributions from players who have since left.

Before pruning a confirmed archive, the host preserves its timestamp as an empty object under `instances/<world>/readings/confirmed/`. If that write fails, pruning waits for another stop. Even a stop that failed to save its counters needs a marker. Otherwise the Launcher could silently substitute an older weekly backup for the final stop.

Only a site role signed through the Function URL can request leaderboard rows. A leaderboard request joins positive scores to the current allowlist. Renaming a player preserves their score. Removing them removes their name. Tied scores share a rank, ordered by name and then edition. The [totals route](../operations/launcher.md#family-goals) sends no account identifiers to the site.

## Consequences

- The Launcher can read only stamped JSON readings. It lists archive names to establish which stops completed. When S3 denies a read, it can check the precise reading key. An unavailable or faulty reading never earns a guessed score.
- The bucket expires readings and confirmation markers 120 days after each object is written. The existing rule removes superseded versions after 14 days. A separate rule clears expired delete markers under the reading prefixes. A goal needs its starting reading for its whole duration.
- The Owner must publish the updated Launcher boundary and approve a Deploy before live use. A World needs a start with the updated adapter and a successful stop for its first reading.
- Storing the players' names in each reading would keep old names after a removal or rename. Saving just the latest totals would lose the starting point and the last stop before the deadline.
