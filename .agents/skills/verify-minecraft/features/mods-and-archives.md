# Mods and archives

Reads and updates per-world optional mod toggles in SSM (`MODS_PARAMETER`) for the next start, lists Crafty backup archives in S3 (`BACKUP_BUCKET`), and restores an ordinary or kept archive before restarting the world.

## Sub-features

- `GET /mods` reads `runtime/crafty/server.json` combined with `MODS_PARAMETER` to report each world's pinned mods, default flag, and enabled state.
- `POST /mods` updates one mod (`{"world": "creative", "mod": "worldedit", "enabled": false}`) in SSM; disabled/enabled mod lists are delivered via `--mods=` during the host's next `start`.
- `GET /server/archives?world=<id>` lists S3 objects under `instances/<world>/crafty/`, returning ordinary archives first, then complete `keep/` pairs marked `"kept": true`. Each group is newest first by timestamp.
- `POST /server/restore` takes `{"world": "<id>", "archive": "YYYYMMDDTHHMMSSZ.tar.gz"}` on a stopped server, boots EC2 if stopped, runs `restore --key ...` then `start`, and rejects malformed archive names (`400 bad_request`).

## How to get to it (user POV)

From The Lobby's Minecraft page, a Member toggles mods for a world before starting it, inspects recent backup timestamps for a stopped world, and restores an older archive when rolling back unwanted changes.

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

# 4. List survival archives and restore an earlier snapshot
$C request GET "/server/archives?world=survival" --expect-status 200 --expect-contains "20261129T120000Z.tar.gz" --step list-archives
$C expect --control --step survival-not-restored --restored survival=20261129T120000Z.tar.gz
$C invoke POST /server/restore --caller site --header "X-Lobby-Member:member@example.test" --body '{"world":"survival","archive":"20261129T120000Z.tar.gz"}' --expect-status 202 --step restore-survival
$C wait --world survival --status ready --timeout 20
$C expect --step survival-restored --restored survival=20261129T120000Z.tar.gz
$C invoke POST /server/stop --caller site --body '{"world":"survival"}' --expect-status 202 --step stop-restored-survival
$C wait --world survival --status stopped --dns 192.0.2.1 --timeout 20
```

## Gotchas

- For `POST /server/restore`, use `YYYYMMDDTHHMMSSZ.tar.gz` or `keep/YYYYMMDDTHHMMSSZ.tar.gz`. Full S3 keys should return 400. The stand-in records the requested restore key. The adapter tests cover checksum verification and the folder swap.
- Stopping a running world after a session automatically appends a fresh synthetic archive timestamp in the S3 stand-in, proving backup completion on `host-drain`.
- `POST /mods` does not apply to an already running world; its updated mod selection is delivered on the next `start`.
