# Family goals fixtures

Invented players only (`AlexTest`, `Bedrock Two`, `BuilderTest`) with synthetic UUIDs. Nothing here comes from a real world.

- `stops.json` holds two confirmed stops of the `survival` world as the statistics files the host would read, in both layouts (the second stop repeats one player in the legacy folder, so the current layout must win).
- `reading-before.json` and `reading-after.json` are what the adapter stores for those stops (`tests/test_minecraft_crafty.py` reads the same stops and compares). Their player keys are the digests of `ADR 0012`.
- `allowlist.json` is the allowlist of record the Launcher names players from.
- `totals-*.json`, `contributions-after.json` and `contributions-private-after.json` are what `GET /server/totals` answers for them (`lambda/launcher/totals_test.go`). They are the examples The Lobby's contract can copy.
- `creative-reading-before.json` and `creative-reading-after.json` are what the adapter stores for two Creative stops that kept a placement checkpoint (schema 2, generation `c0ffee00…`). `tests/test_minecraft_placements.py` makes them from a database laid out with Ledger 1.3.25's own DDL (`tests/fixtures/ledger/`) and compares the bytes: the first stop sees 40 old actions and counts none, the second follows a purge and counts 5, 5, 2 and, for a player nobody listed, 3. The `creative-*` totals and contributions files are what the Launcher answers for them (`lambda/launcher/totals_placements_test.go`). The rows are 5, 5 and 2 with ranks 1, 1 and 3, and a total of 15.
