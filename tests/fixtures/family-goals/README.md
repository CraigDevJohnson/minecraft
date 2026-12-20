# Family goals fixtures

Invented players only (`AlexTest`, `Bedrock Two`, `BuilderTest`) with synthetic UUIDs. Nothing here comes from a real world.

- `stops.json` holds two confirmed stops of the `survival` world as the statistics files the host would read, in both layouts (the second stop repeats one player in the legacy folder, so the current layout must win).
- `reading-before.json` and `reading-after.json` are what the adapter stores for those stops (`tests/test_minecraft_crafty.py` reads the same stops and compares). Their player keys are the digests of `ADR 0012`.
- `allowlist.json` is the allowlist of record the Launcher names players from.
- `totals-*.json`, `contributions-after.json` and `contributions-private-after.json` are what `GET /server/totals` answers for them (`lambda/launcher/totals_test.go`). They are the examples The Lobby's contract can copy.
