# Family goals

`GET /server/totals` answers a world's counters at its last confirmed stop, or a goal's total and optional leaderboard, from the readings the host adapter stores at each confirmed stop (`instances/<world>/readings/<stamp>.json`, [ADR 0012](../../../../docs/adr/0012-family-goals-read-world-totals.md)).

## Sub-features

- `?world=<id>` returns `{world, taken_at, totals}` for the five shared counters and, when available in Creative, `blocks_placed`. `404 no_totals` when no confirmed stop, or the newest stop, has no reading.
- `?world&counter&start&before&leaderboard=1|0` returns `{..., total, players?}`; contributions are the gain since `start` per player, names only from the allowlist, ranks `1, 1, 3`. `leaderboard=0` has no `players`.
- `400 bad_request`, `409 unknown_world`, `502 totals_unconfirmed` (faulty or missing sample reading, failed listing); a failed upload is never counted as zero or covered by an older stop.
- The Launcher asks S3 only for reading keys. The stand-in answers any other `GetObject` with a recorded, refused `403`.

## How to get to it (user POV)

The Minecraft Launcher shows a World's progress to Members with Minecraft access. When Minecraft Admin enables the leaderboard, these Members can see the current contributors' usernames and scores. The site signs the request.

## Driving it with control-minecraft

`control-minecraft reading` runs the repository's own `Adapter.record_reading` over a synthetic statistics folder built from `tests/fixtures/family-goals/stops.json` (invented players `AlexTest`, `Bedrock Two`, `BuilderTest`; current and legacy layouts) and stores the result, and the stop's archive, in the stand-in S3. The real Go Launcher then serves it.

```sh
C=.agents/skills/verify-minecraft/scripts/control-minecraft
G='world=survival&counter=diamond_ore&start=2026-12-20T03%3A10%3A00Z&before=2027-01-02T07%3A00%3A00Z'

# 1. Before any reading the newest stop has none
$C request GET "/server/totals?world=survival" --expect-status 404 --expect-json code=no_totals --step no-reading

# 2. First confirmed stop (also seeds the fixture allowlist), then the second
$C reading --stop 1 --seed-allowlist --step stop-1
$C request GET "/server/totals?world=survival" --expect-status 200 --expect-json totals.diamond_ore=42 --step totals-stop-1
$C reading --stop 2 --step stop-2
$C request GET "/server/totals?$G&leaderboard=1" --expect-status 403 --expect-json code=forbidden --step unsigned
$C invoke GET "/server/totals?$G&leaderboard=1" --caller operator --expect-status 403 --expect-json code=forbidden --step operator
$C invoke GET "/server/totals?$G&leaderboard=1" --caller site --expect-status 200 --expect-json total=12 --expect-json players.2.rank=3 --step leaderboard
$C request GET "/server/totals?$G&leaderboard=0" --expect-status 200 --expect-json total=12 --step private
$C invoke GET "/server/totals?world=survival" --caller site --expect-status 200 --expect-json totals.logs=125 --step function-url

# 3. A later stop whose reading failed is never covered by an older one
$C reading --stop 2 --stamp 20261222T050000Z --fail upload --step failed-upload    # prints one warning, no names
$C request GET "/server/totals?world=survival" --expect-status 404 --expect-json code=no_totals --step newest-has-none
$C invoke GET "/server/totals?$G&leaderboard=1" --caller site --expect-status 502 --expect-json code=totals_unconfirmed --step not-masked
$C reading --stop 1 --stamp 20261223T050000Z --fail stats --step unreadable-stats   # warning names no player

# 4. Check a missing object, then a present one the role cannot read
$C state s3 --fault reading-denied
$C request GET "/server/totals?world=survival" --expect-status 404 --expect-json code=no_totals --step confirmed-missing
$C reading --stop 2 --stamp 20261224T050000Z --step confirmed-reading
$C request GET "/server/totals?world=survival" --expect-status 502 --expect-json code=totals_unconfirmed --step denied
$C state s3 --fault none
$C request GET "/server/totals?world=survival" --expect-status 200 --expect-json totals.logs=125 --step readable

# 5. Only the first archive and a post-deadline archive remain. The final score stays at 12.
$C state archive clear survival
$C state archive add survival 20261220T031000Z
$C state archive add survival 20270103T010000Z
$C reading --stop 2 --no-archive --step pruned-stop
$C request GET "/server/totals?$G&leaderboard=0" --expect-status 200 --expect-json total=12 --step after-pruning
$C reading --stop 2 --stamp 20261225T050000Z --fail upload --no-archive --step pruned-failure
$C request GET "/server/totals?$G&leaderboard=0" --expect-status 502 --expect-json code=totals_unconfirmed --step no-older-score
```

### Creative hand placements

`--ledger 1|2` runs the real `Adapter.keep_placements` (then `record_reading`) over a Creative level whose `ledger.sqlite` is laid out by Ledger 1.3.25's own DDL (`tests/ledger_fixture.py`, invented players). Stop 1 holds 40 old actions and starts the checkpoint. Stop 2 purges every row and adds more, so only a counter of action ids shows the gain. The folder persists between the two calls, as the world's does between stops.

```sh
G='world=creative&counter=blocks_placed&start=2026-12-20T03%3A10%3A00Z&before=2027-01-02T07%3A00%3A00Z'

# 1. No Creative reading yet. Survival refuses the activity.
$C request GET "/server/totals?world=creative" --expect-status 404 --expect-json code=no_totals --step creative-none
$C invoke GET "/server/totals?world=survival&counter=blocks_placed&start=2026-12-20T03%3A10%3A00Z&before=2027-01-02T07%3A00%3A00Z&leaderboard=0" --caller site --expect-status 400 --expect-json code=bad_request --step survival-refused

# 2. A baseline (also seeds the allowlist). History is not counted, and the zero is a real one
$C reading --world creative --stop 1 --ledger 1 --seed-allowlist --step creative-stop-1
$C request GET "/server/totals?world=creative" --expect-status 200 --expect-json totals.blocks_placed=0 --expect-json totals.crafted=31 --step creative-totals-1
$C invoke GET "/server/totals?$G&leaderboard=1" --caller site --expect-status 200 --expect-json total=0 --step zero

# 3. After a purge, 5 + 5 + 2 placements by listed players and 3 by one nobody listed
$C reading --world creative --stop 2 --ledger 2 --step creative-stop-2
$C invoke GET "/server/totals?$G&leaderboard=1" --caller site --expect-status 200 --expect-json total=15 --expect-json players.0.name=AlexTest --expect-json players.0.score=5 --expect-json players.1.rank=1 --expect-json players.2.rank=3 --step blocks-placed
$C request GET "/server/totals?$G&leaderboard=0" --expect-status 200 --expect-json total=15 --step private
$C request GET "/server/totals?world=creative" --expect-status 200 --expect-json totals.blocks_placed=15 --step creative-totals-2

# 4. A later stop that cannot read Ledger keeps the five counters and gives no placements
$C reading --world creative --stop 2 --ledger 2 --ledger-fault jar --stamp 20261222T050000Z --step no-ledger    # one fixed warning
$C request GET "/server/totals?world=creative" --expect-status 200 --expect-json totals.crafted=42 --step five-counters
$C invoke GET "/server/totals?$G&leaderboard=1" --caller site --expect-status 502 --expect-json code=totals_unconfirmed --step blocks-unconfirmed
$C reading --world creative --stop 2 --ledger 2 --ledger-fault journal --stamp 20261223T050000Z --step journal      # a rollback journal is never trusted
```

`totals.blocks_placed` is absent (not `0`) in step 4, and the goal for any of the five counters over the same stops still answers.

Remove a player from the allowlist with `POST /__control/state` `{"ssm_param": {"name": "/minecraft/verify/allowlist", "value": "<json>"}}` and the same goal answer keeps its `total` and drops that player's row. `state show` lists the stored `readings` keys.

## Edge cases the stand-in models

- The stand-in does not run the Launcher's IAM policy; it only refuses `GetObject` on keys that are not `instances/<world>/readings/<stamp>.json`. The real policy and the lifecycle rule are checked by the OpenTofu tests only.
- S3 answers `403 AccessDenied` for a missing key without bucket-wide `ListBucket`; the stand-in answers `404 NoSuchKey` for a missing reading and `403` with `--fault reading-denied`.
- The adapter under test is the real one; only its S3 upload is replaced.
