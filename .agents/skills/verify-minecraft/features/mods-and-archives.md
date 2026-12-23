# Mods and archives

Reads and updates per-world optional mod toggles in SSM (`MODS_PARAMETER`) for the next start, lists Crafty backup archives in S3 (`BACKUP_BUCKET`), and restores an ordinary or kept archive before restarting the world.

## Sub-features

- `GET /mods` reads `runtime/crafty/server.json` combined with `MODS_PARAMETER` to report each world's pinned mods, default flag, and enabled state.
- `POST /mods` updates one mod (`{"world": "creative", "mod": "worldedit", "enabled": false}`) in SSM; disabled/enabled mod lists are delivered via `--mods=` during the host's next `start`.
- `GET /server/archives?world=<id>` lists ordinary archives before `keep/` copies, newest first in each group. Only ordinary archives dated before 2026-10-11 UTC can appear without a matching `.sha256`.
- `GET /server/restore?world=<id>` reads only the latest receipt. Add `&check=1` to check the World against the POST eligibility rule. Neither request sends a command or reads S3.
- `POST /server/restore` checks the selected archive before recording a restore or starting EC2. Missing archives return `404 archive_not_found`, incomplete pairs return `409 archive_incomplete`, and a failed listing returns `502 archives_unconfirmed`.

## How to get to it (user POV)

On Minecraft Admin, a Member with the separate `minecraft-admin` grant toggles mods for a world before starting it, inspects recent backup timestamps for a stopped world, and restores an older archive when rolling back unwanted changes.

## Driving it with control-minecraft

```sh
C=.agents/skills/verify-minecraft/scripts/control-minecraft

# 1. Confirm baseline: creative has worldedit enabled
$C expect --control --step worldedit-not-disabled --mod creative:worldedit=false

# 2. Disable worldedit via POST /mods and verify persisted state
$C request POST /mods --body '{"world":"creative","mod":"worldedit","enabled":false}' --expect-status 200 --step disable-worldedit
$C expect --step worldedit-disabled --mod creative:worldedit=false

# 3. Verify enabled mods reach SSM on next creative start
$C invoke POST /server/start --caller site --body '{"world":"creative"}' --expect-status 202 --step start-creative-with-mods
$C wait --world creative --status ready --timeout 20
$C invoke POST /server/stop --caller site --body '{"world":"creative"}' --expect-status 202 --step stop-creative
$C wait --world creative --status stopped --timeout 20

# 4. Refuse a name that exists only on adventure, then restore a survival archive
$C request GET "/server/archives?world=survival" --expect-status 200 --expect-contains "20261129T120000Z.tar.gz" --step list-archives
$C expect --control --step survival-not-restored --restored survival=20261129T120000Z.tar.gz
$C request GET "/server/restore?world=survival" --expect-status 200 --expect-contains '"receipt": null' --step no-restore-yet
$C invoke GET "/server/restore?world=survival&check=1" --caller site --expect-status 200 --expect-json eligible=true --step can-restore
$C invoke POST /server/restore --caller site --body '{"world":"survival","archive":"20261128T200000Z.tar.gz"}' --expect-status 404 --expect-json code=archive_not_found --step missing-archive
$C expect --step still-stopped --status-world survival=stopped --ec2 survival=stopped
$C invoke POST /server/restore --caller site --header "X-Lobby-Member:member@example.test" --body '{"world":"survival","archive":"20261129T120000Z.tar.gz"}' --expect-status 202 --step restore-survival
$C wait --world survival --status ready --timeout 20
$C expect --step survival-restored --restored survival=20261129T120000Z.tar.gz
$C request GET "/server/restore?world=survival&check=1" --expect-status 200 --expect-json eligible=false --expect-json receipt.archive=20261129T120000Z.tar.gz --expect-json receipt.outcome=restored --step already-running
$C invoke POST /server/stop --caller site --body '{"world":"survival"}' --expect-status 202 --step stop-restored-survival
$C wait --world survival --status stopped --dns 192.0.2.1 --timeout 20
$C invoke GET "/server/restore?world=survival&check=1" --caller site --expect-status 200 --expect-json eligible=true --expect-json receipt.outcome=restored --step receipt-survives-stop
```

## Gotchas

- For `POST /server/restore`, use `YYYYMMDDTHHMMSSZ.tar.gz` or `keep/YYYYMMDDTHHMMSSZ.tar.gz`. Full S3 keys should return 400. The stand-in records the requested restore key. The adapter tests cover checksum verification and the folder swap.
- Stopping a running world after a session automatically appends a fresh synthetic archive timestamp in the S3 stand-in, proving backup completion on `host-drain`.
- `POST /mods` does not apply to an already running world; its updated mod selection is delivered on the next `start`.
