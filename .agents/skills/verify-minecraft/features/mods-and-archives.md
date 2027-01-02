# Mods and archives

Reads and updates per-world optional mod toggles in SSM (`MODS_PARAMETER`) for the next start, lists Crafty backup archives in S3 (`BACKUP_BUCKET`), restores an ordinary or kept archive before restarting the world, and releases a kept archive.

## Sub-features

- `GET /mods` reads `runtime/crafty/server.json` combined with `MODS_PARAMETER` to report each world's pinned mods, default flag, and enabled state.
- `POST /mods` updates one mod (`{"world": "creative", "mod": "worldedit", "enabled": false}`) in SSM; disabled/enabled mod lists are delivered via `--mods=` during the host's next `start`.
- `GET /server/archives?world=<id>` lists the 50 newest ordinary archives, then every complete `keep/` copy, newest first in each group. Only ordinary archives dated before 2026-10-11 UTC can appear without a matching `.sha256`.
- `GET /server/restore?world=<id>` reads only the latest receipt. Add `&check=1` to check the World against the POST eligibility rule. Neither request sends a command or reads S3.
- `POST /server/restore` checks the selected archive before recording a restore or starting EC2. Missing archives return `404 archive_not_found`, incomplete pairs return `409 archive_incomplete`, and a failed listing returns `502 archives_unconfirmed`.
- `POST /server/archives/release` deletes a kept archive and then its `.sha256`, for a site or an operator. It returns `409 no_newer_archive` until the World has a newer complete ordinary archive. If the second delete fails, it returns `502 release_unconfirmed`, and the same request finishes the release.

## How to get to it (user POV)

On Minecraft Admin, a Member with the separate `minecraft-admin` grant toggles mods for a world before starting it, inspects recent backup timestamps for a stopped world, and restores an older archive when rolling back unwanted changes. An operator releases a kept archive from Server control or a terminal with `scripts/launcher_call.sh release`.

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

## Releasing a kept archive

Run this block in a fresh local run after `doctor`. It uses the stand-in's ordinary archives for Survival and Creative. Finish with `evidence` and `cleanup` as described in [verify-minecraft](../SKILL.md).

```sh
C=.agents/skills/verify-minecraft/scripts/control-minecraft

# Release the only kept pair in the default world.
$C state archive add survival keep/20261120T080000Z
$C request GET /server/archives --expect-status 200 --expect-contains keep/20261120T080000Z.tar.gz --step before-release
$C expect --control --step pair-present --object-absent survival=keep/20261120T080000Z.tar.gz --object-absent survival=keep/20261120T080000Z.tar.gz.sha256
$C request POST /server/archives/release --body '{"archive":"keep/20261120T080000Z.tar.gz"}' --expect-status 200 --expect-json world=survival --expect-json released=keep/20261120T080000Z.tar.gz --step release-pair
$C request GET /server/archives --expect-status 200 --expect-not-contains keep/ --expect-contains 20261130T010000Z.tar.gz --step after-release
$C expect --step kept-pair-gone --object-absent survival=keep/20261120T080000Z.tar.gz --object-absent survival=keep/20261120T080000Z.tar.gz.sha256 --object survival=20261130T010000Z.tar.gz --object survival=20261130T010000Z.tar.gz.sha256

$C state archive add creative keep/20261120T000000Z
$C state archive add creative keep/20261121T000000Z
$C state archive add creative keep/20261201T000000Z

# Check Creative before a release.
$C request GET "/server/archives?world=creative" --expect-status 200 --expect-contains keep/20261120T000000Z.tar.gz --expect-contains keep/20261121T000000Z.tar.gz --expect-contains keep/20261201T000000Z.tar.gz --step kept-listed
$C expect --control --step nothing-released --object-absent creative=keep/20261120T000000Z.tar.gz --object-absent creative=keep/20261120T000000Z.tar.gz.sha256 --object-absent creative=keep/20261121T000000Z.tar.gz --object-absent creative=keep/20261121T000000Z.tar.gz.sha256

# Refuse an unsafe release and leave both objects in place.
$C invoke POST /server/archives/release --caller site --body '{"world":"creative","archive":"keep/20261201T000000Z.tar.gz"}' --expect-status 409 --expect-json code=no_newer_archive --step refuse-newest
$C invoke POST /server/archives/release --caller site --body '{"world":"creative","archive":"20261129T180000Z.tar.gz"}' --expect-status 400 --expect-json code=bad_request --step refuse-ordinary
$C expect --step refused-intact --object creative=keep/20261201T000000Z.tar.gz --object creative=keep/20261201T000000Z.tar.gz.sha256 --object creative=20261129T180000Z.tar.gz
$C expect --control --step refused-sent-no-delete --request-seen s3:DeleteObject:keep/20261201T000000Z --request-seen s3:DeleteObject:crafty/20261129T180000Z

# Interrupt a release after the first delete, then retry.
$C state s3 --fault checksum-delete-denied
$C invoke POST /server/archives/release --caller site --header "X-Lobby-Member:member@example.test" --body '{"world":"creative","archive":"keep/20261120T000000Z.tar.gz"}' --expect-status 502 --expect-json code=release_unconfirmed --step half-release
$C expect --step only-checksum-left --object-absent creative=keep/20261120T000000Z.tar.gz --object creative=keep/20261120T000000Z.tar.gz.sha256
$C state s3 --fault none
$C invoke POST /server/archives/release --caller operator --body '{"world":"creative","archive":"keep/20261120T000000Z.tar.gz"}' --expect-status 200 --expect-json world=creative --expect-json released=keep/20261120T000000Z.tar.gz --step finish-release
$C expect --step both-released --object-absent creative=keep/20261120T000000Z.tar.gz --object-absent creative=keep/20261120T000000Z.tar.gz.sha256
$C request GET "/server/archives?world=creative" --expect-status 200 --expect-contains keep/20261121T000000Z.tar.gz --expect-not-contains keep/20261120T000000Z --step released-not-listed

# Run the Server control script against the same Launcher.
$C launcher-call --step script-release --expect-output "Released: keep/20261121T000000Z.tar.gz" release --world creative --archive keep/20261121T000000Z.tar.gz
$C launcher-call --step script-repeat --expect-exit 1 --expect-output "archive was not found" release --world creative --archive keep/20261121T000000Z.tar.gz
$C launcher-call --step script-refusal --expect-exit 1 --expect-output "needs a newer ordinary archive" release --world creative --archive keep/20261201T000000Z.tar.gz
$C expect --step script-released-one --object-absent creative=keep/20261121T000000Z.tar.gz --object-absent creative=keep/20261121T000000Z.tar.gz.sha256 --object creative=keep/20261201T000000Z.tar.gz --object creative=keep/20261201T000000Z.tar.gz.sha256 --object creative=20261129T180000Z.tar.gz
$C request GET "/server/archives?world=creative" --expect-status 200 --expect-contains keep/20261201T000000Z.tar.gz --expect-not-contains keep/20261121T000000Z --step only-refused-still-listed
```

## Listing kept archives past 50 ordinary archives

Run this block in either run above or in a fresh local run after `doctor`. It changes Adventure only, which the other blocks leave alone. The 50 added archives are newer than the kept copy and push Adventure's own ordinary archive out of the list.

```sh
C=.agents/skills/verify-minecraft/scripts/control-minecraft

# Keep one copy, older than every ordinary archive.
$C state archive add adventure keep/20261101T000000Z
$C request GET "/server/archives?world=adventure" --expect-status 200 --expect-contains keep/20261101T000000Z.tar.gz --expect-contains 20261128T200000Z.tar.gz --step kept-listed-before-fifty
$C expect --control --step fifty-not-added --object adventure=20261201T000000Z.tar.gz --object adventure=20261201T004900Z.tar.gz

# Add 50 newer ordinary archives, for 51 in all.
for minute in $(seq -w 0 49); do $C state archive add adventure "20261201T00${minute}00Z"; done
$C expect --step fifty-added --object adventure=20261201T000000Z.tar.gz --object adventure=20261201T004900Z.tar.gz --object adventure=20261128T200000Z.tar.gz

# The list holds the 50 newest ordinary archives, then the kept copy.
$C request GET "/server/archives?world=adventure" --expect-status 200 --expect-json archives.0.name=20261201T004900Z.tar.gz --expect-json archives.49.name=20261201T000000Z.tar.gz --expect-json archives.50.name=keep/20261101T000000Z.tar.gz --expect-json archives.50.kept=true --expect-not-contains 20261128T200000Z.tar.gz --step kept-listed-past-fifty
$C launcher-call --step script-lists-kept --expect-output "keep/20261101T000000Z.tar.gz" --expect-output "20261201T004900Z.tar.gz" archives --world adventure
```

## Gotchas

- The stand-in models delete markers without expiring versions. A plain delete hides one object behind a delete marker, and `state show creative` lists the markers. A delete that names a version, or a key outside `keep/`, gets `403`.
- For `POST /server/restore`, use `YYYYMMDDTHHMMSSZ.tar.gz` or `keep/YYYYMMDDTHHMMSSZ.tar.gz`. Full S3 keys should return 400. The stand-in records the requested restore key. The adapter tests cover checksum verification and the folder swap.
- Stopping a running world after a session automatically appends a fresh synthetic archive timestamp in the S3 stand-in, proving backup completion on `host-drain`.
- `POST /mods` does not apply to an already running world; its updated mod selection is delivered on the next `start`.
