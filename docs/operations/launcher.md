# Launcher backend

The Lobby's Minecraft Launcher page (`/minecraft` in [the-lobby](https://github.com/CraigDevJohnson/the-lobby)) shows each world's state and lets a Member start or stop a world. Each world runs on a host of its own ([ADR 0009](../adr/0009-one-host-per-world.md), [worlds](worlds.md)), and the function runs one copy of the same state machine per world, each with its own host, hostname and record, so two worlds starting or stopping at once share nothing. The page calls this repository's launcher function, a Go Lambda in [`lambda/launcher`](../../lambda/launcher). The site checks the Member's `minecraft` grant first (`minecraft-admin` for the mods, the allowlist, the archives, restore receipts and the operators, which Minecraft Admin at `/minecraft/admin` shows) and signs each request with its own role. The function's Function URL accepts that role and, when `launcher.control_role_arn` is set, the operator's server control role, which the [Server control workflow and the `task server:*` targets](cloud-controls.md) use (the-lobby ADR 0006, this repository's [ADR 0006](../adr/0006-cloud-controls.md)). The contract is the-lobby's [`docs/minecraft-backend.md`](https://github.com/CraigDevJohnson/the-lobby/blob/main/docs/minecraft-backend.md). The function is off until `launcher` is set in the private deployment inputs, and with `launcher = null` the plan creates none of its resources.

The site has one environment per hostname (dev, then production), and each site may call only backends named after its environment. `launcher.sites` therefore names the Lobby environments to serve, each with its site's role, and the plan makes one function per environment, `<prefix>-<environment>-launcher`, that only that site's role may call. The functions are twins: they run the same package, start the same world hosts, and share each world's record, the mods switches, the allowlist, the operators and one token parameter, so a start from one site shows as `starting` on the other. There are no dev worlds: a start or a mod switch from the dev site is real. Each function has its own logs, alarm and alert topic.

## When the function starts

Before it accepts the first request, the Lambda function makes two read-only calls in parallel for the first world. It asks EC2 for the host with `DescribeInstances` and SSM for the Launcher record with `GetParameter`. The AWS SDK resolves credentials to sign the calls and opens TLS connections that the first request can reuse.

Both calls share a one-second limit. A stall can add that second to any cold start, including a follow-up run. The Launcher logs failures and timeouts and serves requests as usual. The local HTTP server skips these calls.

Startup opens at most one connection to each service. Three simultaneous SSM reads can still need two more connections.

## What it answers

`GET /server` answers every world: `{name, state, last_known?, connection, idle_stop_at?, worlds}`, where `worlds` lists each world in display order as `{id, name, state, last_known?, connection, idle_stop_at?}` and the top-level fields repeat the first world, so a page that reads no `worlds` keeps working. `GET /server?world=creative` answers that one world in the shape a start answers.

For all worlds, the Launcher sends one `DescribeInstances` request and matches hosts by instance ID. If that call fails, it asks for each host separately so a problem with one world need not hide the others.

Normally the Launcher reads each world's SSM record after EC2 replies. A stop or DNS update can finish during the host read. An earlier record could show the wrong address.

For each world, the Launcher remembers only whether to try the two reads in parallel. A completed stop with DNS parked can enable this on startup for the first world or after a status check for any world. Each request still reads both services. The Launcher uses the parallel result only when EC2 reports the host stopped and the fresh record confirms parking for that same launch. Otherwise it reads the record again after EC2 replies. If that read fails, the answer is `unknown` with no address.

The Launcher checks the worlds in parallel. A game that does not answer can take four seconds across two ping attempts of two seconds each.

A ready world can report `idle_stop_at`, an RFC 3339 estimate of when the [idle stop](idle-stop.md) can begin draining it. The Launcher adds `IDLE_MINUTES` to the first empty observation (`idle_since`) for the current host launch. It uses the same state read and game ping as the status check. With a 30-minute setting, an empty observation at `19:10:00Z` gives `19:40:00Z`. The check runs every five minutes, and draining takes time.

The field is absent when someone is playing, the record belongs to another launch, a drain is active or blocked, or the setting is absent, or the timestamp is missing or invalid. If set, `IDLE_MINUTES` must be a whole number from 10 to 240. A repeated Start on a ready world preserves its estimate. A player joining clears the estimate on the next status check, even before the idle stop updates its record. No player name or count is included.

`POST /server/start`, `POST /server/stop`, `POST /server/restore` and `POST /server/archives/release` take an optional `world` in their JSON body. Omitting `world` selects the first world. Start and stop also accept an empty body. Restore and release require an `archive`. An unknown world returns `409 unknown_world` and invalid JSON returns `400 bad_request`.

- `POST /server/start` starts a `stopped` or `failed` world and answers that world's status, `202` when it started something and `200` when nothing changed.
- `POST /server/stop` stops a `ready` world the same way: `202` with `stopping` when the stop began, `200` unchanged when the host is already off or a stop is under way, and `409` with a reason when it is refused: `starting` while a start is under way, `players_online` with the count, or `players_unknown` when the game does not answer, or when a failed restore's record stands (below). A body with `"force": true` stops over the last two, and only an operator may send it: from a site's role it answers `403` with `forbidden`.
- `GET /server/archives?world=creative` lists that world's ordinary and kept archives ([below](#archives)).
- `POST /server/archives/release` with `{"world": "creative", "archive": "keep/20261213T110000Z.tar.gz"}` deletes that kept archive and its checksum ([below](#release-a-kept-archive)).
- `GET /server/restore?world=creative` returns the [latest restore receipt](#check-a-world-before-a-restore). Add `&check=1` for eligibility.
- `POST /server/restore` with `{"world": "creative", "archive": "20261016T031500Z.tar.gz"}` restores that archive and starts the game. It returns `202 starting` when accepted, `400 bad_request` for an invalid name, or `409 not_stopped` with the state when the world is in use. See [how a restore runs](#how-a-restore-runs) for the backup checks.
- `GET /server/allowlist` lists the family's one allowlist, and `POST /server/allowlist` with `{operation, edition, name}` adds or removes one player on it ([below](#allowlist-changes)). Neither takes a world.
- `GET /server/operators` lists each world's operators, and `POST /server/operators` with `{world, operation, edition, name}` makes one player of the allowlist an operator of one world, or no longer one ([below](#operators)).
- `GET /server/totals` answers a world's counters at its last confirmed stop, or a goal's total and optional leaderboard ([below](#family-goals)).
- `GET /mods` and `POST /mods` list and switch each world's mods ([below](#mods)).

A site's role may call every route; only a forced stop is the operator's ([ADR 0011](../adr/0011-minecraft-admin-keeps-players-and-archives.md)). The site shows the mods, the allowlist, the archives and the operators only to a Member with its `minecraft-admin` grant.

A world's connection is its own hostname, `<world>.<the public hostname>`, for Java and the same hostname with port 19132 for Bedrock. Several worlds may be `ready` at once. The states below are each world's own.

| State | When |
| --- | --- |
| `stopped` | EC2 reports the host stopped. |
| `starting` | EC2 is `pending`. Or a restore of this function is under way (at most 45 minutes), whether or not a game answers. Or the host runs without a game answering, and either a start of this function is under way (at most 15 minutes) or the host launched less than 10 minutes ago, which covers a start from the workstation. |
| `ready` | The game answers a Java status ping at the host's public address, with one retry. EC2 or Crafty being up is not enough, and neither is a game that answers while a restore of this function is under way or after one failed on the run of the host its follow-up reached: it was started by hand on the world the restore replaces. Bedrock players join through Geyser in the same server, so the one ping covers both editions. |
| `stopping` | EC2 is `stopping`, a stop of this function is under way (at most 75 minutes), or the [idle stop](idle-stop.md) has a drain or EC2 stop under way for this run. |
| `maintenance` | The host has run for more than 10 minutes without a game answering, and no start of this function is pending. Examples are a server stopped from Crafty's page, or a workstation `stop` archiving before it stops EC2. Members get no Start button. |
| `failed` | A start or restore of this function failed, or has not finished after 15 or 45 minutes. Start is offered again, and on a running host it retries only the game. A restore that failed once its follow-up saw this run of the host reads `failed` even while a game started by hand answers (a restore of a stopped server that failed before its follow-up saw the host running, as when AWS could not be read, follows the usual rules; a restore of a running host is tied to that run from its request): Start then reads that game `ready`, while an unforced stop answers `players_unknown` and a restore `not_stopped` until a start or a forced stop replaces the record. |
| `unknown` | AWS could not be read. `last_known` is the last state this warm function answered, when it has one. |

The Launcher logs the Member in `X-Lobby-Member` when a start, stop, restore, release or allowlist request includes it. A release also logs the world and archive name. Server control sends no Member header. The mods and operators routes ignore the header. The logs record the world, mod and new setting for a switch, or the world, edition, operation and result for an operator change.

## How a start runs

A start of a world runs these steps on that world's host:

1. The request records the start in the world's SSM parameter, `/<resource_prefix>/launcher/worlds/<world>/state`, shared by every environment's function, calls `StartInstances` on the world's host, and starts a second, asynchronous run of the same function, which is told the world. The page gets `202` with `starting` straight away.
2. The second run waits for EC2 `running` and a public address. It points the world's hostname at that address through Cloudflare (DNS only, TTL 60), then waits for SSM. The A record must already exist: the function updates a record and never creates one.
3. It reads the mods that are on for the world, the allowlist of record and the world's operators, at that moment, so a switch or a change made up to then reaches the game. It then sends one command through `AWS-RunShellScript`: the lines that install [the host adapter](#the-host-adapter) the launcher carries, lines that write the allowlist and the operators to private temporary files, and `minecraft-instance … start <world> --mods=<ids> --allowlist-file <that file> --ops-file <the other>`. `--mods` names the mods that are on, in order of their ids, and may be empty; only ids the pinned content lists for that world are ever sent. The adapter writes the allowlist over the stopped server's `whitelist.json`, and the operators over its `ops.json`, before the game starts. The run waits for the adapter to report `running` and `ready`.
4. It records `ready` or `failed`, tied to the host's EC2 launch time so a later run never inherits it. If the game answers before the start command finishes, players see `ready` and Server control uses `start_pending` to wait up to one more minute for the result. When the adapter keeps a pre-upgrade archive, the world's status reports its object key in `kept_archive` for that run.

A DNS failure never stops the game. The run records it, the page shows no connection details for that run instead of a wrong address, and the run fails so the alarm emails you. Repeated taps, refreshes and several Members starting at once are safe. EC2's start is idempotent, the adapter takes its own lifecycle lock, and the second run's steps all repeat harmlessly. The second run is never retried: if it is lost, the start shows `failed` after 15 minutes and a Member can start again. The alarm also emails you when a second run could not be handed off or aged out before it ran, and when a start request fails. The function counts the first and last as `StartFailures` in the `Minecraft/Launcher` metrics, since the site still gets an answer, and Lambda counts dropped runs as `AsyncEventsDropped`.

### Disk warnings

After the Launcher records `ready`, it logs the world ID and the percentage of the host's root disk in use. In CloudWatch Logs, search `/aws/lambda/<resource_prefix>-<environment>-launcher` for `used_percent`. Each reading covers one start, including a start after a restore. A missing or invalid reading appears as `null` and raises no disk warning.

At 80% or higher, the follow-up returns an error such as `disk at 85% on survival` so the existing Launcher alarm can notify you. The world stays `ready`. Check free space before a restore, which needs room for a second copy of the world. Disk use can grow between starts. To change the size of the disks, follow [the resize steps](infrastructure.md#resize-the-world-hosts-root-disks).

### A world's first start

On a new or replaced host the same `start` command first sets the host's server up, under the adapter's lifecycle lock ([crafty](crafty.md#how-a-world-host-sets-itself-up)). It waits up to ten minutes for the host's own first-boot set-up, brings Crafty up, makes its API key, creates the server from the pinned content, and restores the world's newest archive when S3 holds one. A marker written last ends the set-up. All of that counts against the start's 15 minutes, so a first start may read `failed`; each step checks before it acts, and a second Start carries on where the first stopped.

## How a stop runs

A stop of a world drains its host, then stops it ([ADR 0006](../adr/0006-cloud-controls.md)). The request checks the player count with the same status ping, records the stop in the world's state parameter (with whether it was forced) and starts a second, asynchronous run; the caller gets `202` with `stopping` straight away. The second run waits for SSM, asks the game once more unless the stop was forced, and stands down without draining if somebody joined in between or the game no longer answers (recorded `stop-failed`, not counted as a failure), then sends `minecraft-instance … host-drain` with a one-hour execution limit, behind the lines that install the host adapter, so a host that never got as far as a start can still be stopped, and records the command id, follows it, validates its output the way the idle stop does (every instance stopped with a complete or not-required backup, behind the drain barrier), confirms with a fresh `host-status`, calls `StopInstances` on that world's host, waits for EC2 `stopped`, and parks the world's hostname on `192.0.2.1` through the same Cloudflare token. A run that reaches its own end first hands the rest to a fresh run, which picks the drain up by its command id. The whole stop has one deadline, 75 minutes from the request. A host whose server was never set up has nothing to archive: its drain answers `not-required`, and the stop goes on.

The alarm counts a failed Stop request or a failed initial handoff as `StopFailures`. Lambda reports errors from the follow-up to the same alarm. If the drain or EC2 stop fails, or the stop runs out of time, the Launcher records `stop-failed` while it still owns the record. A later Stop can retry the drain.

Before `StopInstances`, the Launcher records that it still needs to park the hostname. If parking fails or the follow-up ends before it can park, the stopped world shows no address. Press Stop again to retry parking. If a Start arrived while parking was in progress and the host is already running again, the old follow-up points the hostname back at that host.

The idle stop stands aside while a Launcher stop is under way. One [rare overlap](#rare-overlaps) remains between the two drains.

## Check a world before a restore

`GET /server/restore?world=survival` reads the most recent request the Launcher accepted for that world. The response contains `world` and `receipt`. A null receipt means the Launcher has no record of an accepted restore. The read uses the world’s existing Launcher parameter. It does not contact the host.

Add `&check=1` to ask whether the world currently allows a restore. The same rule applies when you [request a restore](#how-a-restore-runs). The check adds just `eligible`. It leaves the host and the record alone, checks no archive, and reserves nothing. A concurrent start can still cause a refusal.

```json
{
  "world": "survival",
  "eligible": false,
  "receipt": {
    "archive": "20261129T120000Z.tar.gz",
    "accepted_at": "2026-12-23T10:00:00Z",
    "outcome": "restored"
  }
}
```

The archive name gives the backup time in UTC. The request has its own UTC `accepted_at` timestamp with up to nine fractional digits, even when you restore the same backup twice.

| Outcome | What the Launcher knows |
| --- | --- |
| `accepted` | The Launcher recorded the request and awaits confirmation. |
| `restored` | The adapter confirmed that exact archive in place. Check the Launcher separately for game readiness. |
| `failed` | The restore failed. Check the world before you try again. |
| `unconfirmed` | The deadline passed or a later operation replaced the request without a confirmed result. Check the world. |

A refusal leaves the receipt alone. A later start or stop carries the receipt forward. A newly accepted restore replaces it. The receipt shares the record’s [limits on concurrent writes](#rare-overlaps). It contains no player data or connection details. If failure details would exceed the 4 KiB parameter limit, the Launcher shortens the diagnostic and keeps the receipt.

The read requires one world ID. A malformed query returns `400 bad_request`. An unknown ID returns `409 unknown_world`. If the Launcher cannot confirm the receipt or the requested check, it returns `502 restore_unconfirmed`.

Update both Launchers before deploying the site that uses this read. Dev and production write the same per-world records. A writer that predates receipts can drop one when it saves the record. Older records can identify an active restore. An old failure without a confirmed outcome reads as `unconfirmed`. A record that no longer names a restore cannot establish that it completed.

## How a restore runs

A restore puts one archive back in place of a world, then starts its game ([crafty](crafty.md#recover-from-an-archive), [ADR 0006](../adr/0006-cloud-controls.md)). A site's role or an operator may ask for it, only for a stopped server, or for a running host whose last start or restore of this function failed, so the world it replaces is never one in play. The request accepts a timestamped archive name with an optional `keep/` prefix. The function builds the key under `instances/<world>/crafty/` for the selected world.

Before recording the request, the Launcher checks S3 again for that exact key and its [required checksum](#archives). The check works even for an ordinary archive outside the 50 the list shows. These responses leave the host and the restore record alone.

| Response | What to do |
| --- | --- |
| `404 archive_not_found` | Refresh the list. The archive may have been pruned since you chose it. |
| `409 archive_incomplete` | The archive has no matching `.sha256`. Wait for the upload to finish or choose another backup. |
| `502 archives_unconfirmed` | The Launcher could not list the objects. Retry when S3 is available. |

After the S3 lookup, the Launcher checks the host and the current request again in case someone started the world in the meantime. An object can still disappear or fail verification before the restore completes.

1. The request records the restore in the state parameter, phase `restoring` with the archive's key, calls `StartInstances` on a stopped host, and starts a second run. The caller gets `202` with `starting`; the player page shows `starting`. The admin receipt says `accepted`.
2. The second run waits for EC2 `running`, points the hostname at the host, and waits for SSM, as a start does.
3. It sends `minecraft-instance … restore <world> --key <key>` after the lines that install [the host adapter](#the-host-adapter), records the command id, and follows it. The adapter waits for Crafty, refuses while the host drains or the game runs, streams the archive from S3, checks its SHA-256 and only then swaps it in.
4. Once the adapter confirms that archive in place, the run records `restored` alongside a fresh start on the same run of the host and hands it to a new run, which starts the game as any start does and records `ready` or `failed`.

The restore has one deadline, 45 minutes from the request. The adapter's own command may run 30 of them. A run that reaches its own end first hands the rest to a fresh run, which follows the same command by its id. An adapter refusal, a failed or vanished command, or the deadline records `failed` with the adapter's reason, and the run fails, so the alarm emails you. A restore request that fails to list S3 or encounters another service error counts as `StartFailures`. A missing or incomplete archive detected before acceptance does not. While a restore of a world is under way, its Start answers `starting`, its Stop answers `409` with `starting`, an allowlist or operator change leaves that world alone (its next start carries the records), and the [idle stop](idle-stop.md) stands aside. The other worlds are not affected.

## Rare overlaps

If the Launcher sees a newer request before it saves, it leaves that request in charge. A matching Start or Stop still in progress on the same run returns `200` with `starting` or `stopping`. For any other change of owner, including a second restore, the superseded request returns `502` because the Launcher cannot confirm the action. Neither case starts another follow-up or counts toward `StartFailures` or `StopFailures`.

**Resolved in #141.** A Member can press Start as soon as EC2 reports the world stopped. If the new Start takes over the record before the previous Stop finishes, the old follow-up stands down without overwriting the Start or raising a false alarm. A failed [DNS update or repair](#how-a-stop-runs) still raises the alarm.

The launcher and the idle stop share their records through SSM parameters, which have no conditional write, so each change of owner is a read and then a write. Each world has its own records, so the windows below are per world. A start, stop or restore checks the owner again before saving. A change of request during the check leaves the new owner in place. Four narrow windows remain open, each needing a press to land within seconds of another request for the same world. Craig chose to leave them documented rather than move the records to a store with conditional writes (#64).

- **An idle stop and a Launcher stop draining together.** A Member presses Stop on an empty server in the second or two between the idle stop's read of the launcher's record and its save of its own drain. The host adapter runs one drain and fails the other at once. The server still stops and parks, and a spurious alarm emails you.
- **A stop's last write over a new start.** A Member presses Start in the tens of milliseconds between a stop's last read and its last write. The stop's record replaces the start's, the start's follow-up finds no start of its own, and the alarm fires. The host then runs without the game and with the hostname parked. Once the status reads `maintenance`, 10 minutes after the host started (before that a stop is refused with `starting`), stop it with the Server control workflow's `stop` with `nobody_playing` ticked, then start it again.
- **A start and a restore at once.** A Member presses Start in the same instant as an operator's restore of a stopped or failed server. Both requests' follow-ups then run whichever record was written last. The host adapter's lock lets one through and fails the other at once ("another lifecycle command is running"), so the server reads `failed` for a while, the alarm emails you, and the restore's workflow run ends red, though the server still comes up: with the archive if the restore's record was written last, without it if the start's was. When the start's record was written last and the two follow-ups do not meet at the lock, nothing fails and the run ends green without the archive. Either way, wait for the status to settle on `ready`, check the world, and restore again if it is not the archive's.
- **A Start just after a failed restore.** A Member presses Start on the `failed` server in the ten seconds between two of the restore run's status reads. The start replaces the failed restore's record, so the run sees `starting` and then `ready` on the world from before, and ends green; the alarm still emails you about the restore. Check the world after a restore whose alarm fired.

The mods switches, the allowlist of record and the operators are each one parameter shared by every world and both sites' functions, written with a read and then a write. Two switches, or two changes of one record, in the same instant can lose one; ask again and check the answer.

## Allowlist changes

The family has one allowlist of record, the SSM parameter `/<resource_prefix>/launcher/allowlist`, a JSON list of `{edition, uuid, name}`. `POST /server/allowlist` with `{"operation": "add", "edition": "java", "name": "Steve"}` (or `remove`, or `bedrock` with a gamertag) changes that record and then each world whose game is running. It takes no world and works with every world stopped. A site's role or an operator may call it. `GET /server/allowlist` answers `{"players": [{edition, name}]}`, each name the one an admin would type to add the player (the Java account's name, or the Bedrock gamertag as written, not Floodgate's dotted form), with no UUID, in no set order; a record that cannot be read answers `502` with `allowlist_unconfirmed`.

The function first looks the player up, a Java name through Mojang's profile API and a Bedrock gamertag through GeyserMC's XUID lookup, from which it derives the Floodgate UUID the server holds; an unknown name answers `404` with `player_not_found` and nothing is written. GeyserMC knows only gamertags in its cache, which fills as Bedrock players join Geyser servers, and answers any other with `503` and "Unable to find user in our cache"; that counts as an unknown name, while any other `503` is an outage. A Bedrock player who has never joined a Geyser server may have to try joining once, and be turned away, before the change can go through. A gamertag linked to a Java account through GeyserMC's global linking, which Floodgate uses by default, joins as that Java account, so its own entry would neither admit nor remove the player: the function asks GeyserMC's link lookup, the one Floodgate makes, and answers `409` with `linked_account`; allowlist the linked Java account's name instead, and remove the gamertag before it is linked ([linked accounts](allowlist.md#linked-accounts)).

It then writes the record: an add appends the looked-up account unless its UUID is already listed, and a remove deletes the entry with that UUID and takes the player off every world's [operators](#operators) too, because an operator joins a running server whether or not the allowlist lists them. After that it runs the adapter's `allowlist` action described in [allowlist](allowlist.md) on every world that reads `ready`, side by side: one SSM command per world that writes the verified identity to a private temporary file on the host, runs `minecraft-instance … allowlist <world> add --edition java --player-file <that file>` and removes the file. A world in any other state is left alone, because its next start carries the whole list. After a removal, every running world also gets the adapter's `operator … remove` for the player, whether or not the record held them there, so asking again finishes a removal that an earlier attempt took off the record but not off a running server (a removal by the name alone asks only the worlds whose record held that name).

The answer is `200` with `{edition, operation, allowlist, worlds}`: `allowlist` is `updated` when the record or any running world changed and `unchanged` otherwise, and `worlds` lists the running worlds the change also reached. When a running world's adapter refuses or cannot be followed, the answer is `502` with `allowlist_failed`, the error the function logs names the world and carries the adapter's fixed diagnostic, and the record keeps the change, so asking again finishes it there. A malformed request answers `400`.

One exception to the lookup: a Java removal whose name Mojang does not know, as after a rename, goes ahead with the name alone. The record drops the Java entry it holds under that name, and each running world's adapter removes the entry it holds under it. If neither held one, the function answers `404` with `player_not_found`.

Names are validated with the adapter's own rules before anything is looked up. Neither a name nor the list is ever logged, and a refused write of the parameter is logged by its error code alone.

Each start writes the record over the world's `whitelist.json` in that file's own format, `[{uuid, name}]`. A Bedrock entry's name is written the way Floodgate writes it: a dot, then the gamertag with its spaces as underscores. A restored archive therefore never brings a removed player back. The record is one standard String parameter of 4 KB, room for roughly 40 players.

## Archives

`GET /server/archives?world=creative` returns the world's ordinary archives first, then [kept archives](worlds.md#keep-a-rollback-point-before-a-loader-upgrade). Each group is newest first by timestamp. A kept entry includes `"kept": true` and a name like `keep/20261213T110000Z.tar.gz`. Pass the complete `name` to `POST /server/restore` as `archive`.

The Launcher matches each archive with its `.tar.gz.sha256` file across all pages. The 50-entry limit then applies to ordinary archives only, so the response holds the 50 newest of them and every complete kept copy. A kept copy is complete when it has this file. Ordinary archives dated before October 11, 2026 UTC can carry their checksum in S3 metadata, so they remain available without a separate file. The UTC timestamp in the name determines that exception. The host still verifies the downloaded bytes against the recorded SHA-256 before replacing the world.

Each entry also has `size` in bytes and `modified`, the time S3 stored that object in UTC. The listing omits checksum files. [Pruning](../adr/0004-crafty-multiverse-rebuild.md#weekly-recovery-points) normally leaves up to 18 ordinary recovery points per world. Incomplete uploads and failed cleanups can leave extras. No `world` means the first world. An unknown world returns `409` with `unknown_world`. A failed S3 listing returns `502` with `archives_unconfirmed`.

The function lists the bucket with `s3:ListBucket` on those prefixes only, which its role and the launcher boundary allow ([deploy](#deploy)); it never reads an archive. The bucket comes from `BACKUP_BUCKET`, OpenTofu's `backup_bucket_name`.

### Release a kept archive

`POST /server/archives/release` deletes one kept archive, then its `.sha256` file. A site's role and an operator may both call it ([ADR 0011](../adr/0011-minecraft-admin-keeps-players-and-archives.md#amendment-for-releases-2026-12-27)). The [worlds runbook](worlds.md#keep-a-rollback-point-before-a-loader-upgrade) says when to release a copy and how to bring one back.

The Launcher checks the whole archive listing, including ordinary archives beyond the 50 shown. The limit never hides a complete kept copy. All of these conditions must hold.

- The world must have an ordinary archive with its `.sha256` file. The timestamp in its name must be later than the kept copy's timestamp.
- If the world's last accepted restore was of this copy, that ordinary archive must also be later than the time the restore was accepted. This applies whatever the restore's outcome was.
- The world must not be restoring this copy now.

| Answer | When |
| --- | --- |
| `200` with `{"world": "creative", "released": "keep/20261213T110000Z.tar.gz"}` | Both files are deleted. If only the checksum remains after a failed delete, a retry removes just that file. |
| `400 bad_request` | The body is unreadable or larger than 1 KiB, or `archive` isn't `keep/<timestamp>.tar.gz`. |
| `404 archive_not_found` | Neither file is under that world's `keep/` prefix. |
| `409 unknown_world` | The pinned content has no such world. |
| `409 no_newer_archive` | The world has no ordinary archive that meets the checks above. |
| `409 restore_in_progress` | The world is restoring this copy. |
| `502 archives_unconfirmed` | The Launcher couldn't read the whole list of archives. |
| `502 release_unconfirmed` | The Launcher couldn't read the world's record or a delete failed. Send the same request again to finish. |

Avoid restoring and releasing the same copy at once. The Launcher reads the world's record after listing S3. A restore accepted between that read and the delete can lose access to the copy before the host downloads it.

The Launcher uses `s3:DeleteObject` without a version ID. Its role and boundary limit this action to `instances/<world>/crafty/keep/*`. Neither grants `s3:DeleteObjectVersion`. [Update the boundary](cloud-controls.md#one-time-setup) with `ReleaseKeptArchives` before Deploy. [#187](https://github.com/CraigDevJohnson/minecraft/issues/187) tracks both steps and the first live release.

## Family goals

`GET /server/totals` reads the statistics stored after a confirmed ordinary stop ([ADR 0012](../adr/0012-family-goals-read-world-totals.md)). Both responses use `Cache-Control: no-store`.

- `?world=survival` returns the World, `taken_at` and the totals for `diamond_ore`, `logs`, `mob_kills`, `crafted` and `ender_dragon`. See the [aggregate example](../../tests/fixtures/family-goals/totals-after.json). It names nobody.
- `?world=survival&counter=diamond_ore&start=2026-12-20T03:10:00Z&before=2027-01-02T07:00:00Z&leaderboard=1` returns contributions since the starting stop. All five parameters are required for this form. Use UTC to the second with a final `Z`. The cutoff is exclusive. The interval can span at most 120 days. The [leaderboard example](../../tests/fixtures/family-goals/contributions-after.json) shows tied ranks. With `leaderboard=0`, the [family total](../../tests/fixtures/family-goals/contributions-private-after.json) has no player rows.

- `?world=creative` adds `totals.blocks_placed` when the newest stop recorded hand placements. It is a nonnegative integer within the site's safe range. A present `0` is a real zero. When the key is absent, the stop has no valid placement reading, as for every stop made before this feature. The five counters never depend on it. See the [Creative example](../../tests/fixtures/family-goals/creative-totals-after.json).
- `?world=creative&counter=blocks_placed&start=…&before=…&leaderboard=1|0` ranks [hand placements](worlds.md#count-hand-placements-in-creative) the same way as the other counters, with the [Creative example](../../tests/fixtures/family-goals/creative-contributions-blocks.json). Any other World answers `400`.

| Answer | Meaning |
| --- | --- |
| `400 bad_request` | A parameter is missing, repeated, unknown or out of range, or `blocks_placed` was asked of a World other than `creative`. |
| `409 unknown_world` | The pinned content has no such World. |
| `403 forbidden` | Only a signed site role can request usernames. The site must check the Member’s Minecraft access first. |
| `404 no_totals` | No confirmed stop exists, the aggregate has no reading at the latest stop, or the goal's starting reading is absent. For `blocks_placed`, the starting reading has no valid placements. |
| `502 totals_unconfirmed` | A read failed, a reading is invalid, or the stop needed to score a goal has no reading. The Launcher never substitutes an earlier stop. For `blocks_placed`, the sample has no valid placements, or they belong to another generation than the baseline's. |

Creative readings with a placement checkpoint use schema 2. Its `placements` object contains a generation and counts by player digest. All other stops still write schema 1. The Launcher accepts both on the existing reading key. It can still serve the five ordinary counters if the placement data is invalid.

**Rollback.** Keep the reader that understands both formats. The previous Launcher rejects `blocks_placed` and cannot read schema 2. For an ordinary goal that started on schema 1, the next normal stop under the old adapter supplies a schema 1 sample again. If the goal started on schema 2, a later stop cannot change that baseline. Restore the compatible reader to recover it.

The host writes `instances/<world>/readings/<archive stamp>.json` after recording the backup as complete. If it cannot read the statistics or save the reading, it logs a warning without player details and the stop still succeeds. The reading expires after 120 days.

The Launcher has `s3:GetObject` only for `instances/<world>/readings/????????T??????Z.json`. It lists ordinary archives to find confirmed stops. [S3 can return 403 for a missing object](https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetObject.html). After a denied read the Launcher checks the exact reading key with `ListObjectsV2`. Only a successful empty listing confirms absence. A present but unreadable object or a failed listing returns `502`.

Pruning keeps an empty marker at `instances/<world>/readings/confirmed/<archive stamp>` before deleting a verified archive. This preserves the date of a finished goal's last stop even if that stop has no readable counters. The Launcher can list those timestamps. It reads no marker contents. Each marker expires after 120 days. If the marker write fails, the current backup stays complete and pruning retries at the next stop.

### Roll out family goals

1. An administrator publishes the [updated boundary](operator-role/launcher-boundary.json.example) with `ReadGoalReadings` following [cloud controls](cloud-controls.md#one-time-setup).
2. Run the normal reviewed Deploy with all Worlds stopped. Review the reading access and the lifecycle rules for each World's readings prefix. The Launcher must still have no permission to read archive contents.
3. After the next approved start and ordinary stop, compare the reading time with the stop archive and check one counter against the in-game statistics. Only use the signed site route. Dev and production control the same Worlds. Keep names and private data out of the evidence.

## Operators

Each world's operators are kept in one SSM parameter, `/<resource_prefix>/launcher/operators`, as `{"survival": [{edition, uuid, name}]}`: entries of the allowlist of record. `GET /server/operators` answers `{"worlds": [{id, operators: [{edition, name}]}]}`, every world in display order with no UUID, or `502` with `operators_unconfirmed`.

`POST /server/operators` with `{"world": "survival", "operation": "add", "edition": "java", "name": "Steve"}` (or `remove`, or `bedrock` with a gamertag) changes one world's operators. The name is checked with the allowlist's rules (`400` with `bad_request`) and matched against the allowlist of record whatever its case; a player it does not hold answers `409` with `not_allowlisted`, and a world the pinned content does not have `409` with `unknown_world`. The function writes the record, then, when the world reads `ready`, sends the adapter's `operator` action the way an allowlist change goes: one SSM command that writes the verified identity to a private temporary file and runs `minecraft-instance … operator <world> add --edition java --player-file <that file>`. The adapter runs `op <name>` or `deop <name>` on the console, a Bedrock player under the name Floodgate gives them (a dot, then the gamertag with its spaces as underscores), and waits up to 60 seconds for `ops.json` to show that UUID present or gone. A world that is starting fails the change (its start already read the record), and a world in any other state is left alone. The answer is `200` with `{world, operation, operators}`, `operators` being `updated` when the record or the server changed and `unchanged` otherwise. When the running server's adapter refuses or cannot confirm the change, the answer is `502` with `operators_failed` and the record keeps the change, so asking again, or the world's next start, finishes it: a removal of a player on the allowlist still goes to the running server when the record no longer lists them there. A running server knows a Bedrock player's Floodgate name only once that player has joined it, so making one an operator of a running world they have never joined fails that way until they join or the world starts again. Taking one off a running world they have not joined lately fails the same way, and so does an allowlist removal that has to take them off it: they stay an operator there until that world stops and starts again, which the record then decides.

Each start writes the world's list over its `ops.json` in that file's own format, `[{uuid, name, level, bypassesPlayerLimit}]`, with level 4 (the game's default operator level, which `op` grants) and `bypassesPlayerLimit` false. So a world has no operator but the ones listed here: one made by hand in the Crafty console loses it at that world's next start, and a restored archive never brings an operator back. Neither a name nor the list is ever logged.

## Mods

`GET /mods` answers `{worlds}`: every world in display order as `{id, name, mods}`, and each world's mods in order of their ids as `{id, name, version, summary, source?, default, enabled}`. `default` is the pinned content's setting for that world and `enabled` is what its next start will use.

`POST /mods` with `{"world": "creative", "mod": "fawe", "enabled": false}` switches one mod for a world's next start and answers `200` with the whole list as it then stands. A world the pinned content does not have answers `409` with `unknown_world`, a mod that world does not list answers `409` with `unknown_mod`, a body that is not JSON or has no `enabled` answers `400` with `bad_request`, and a parameter that cannot be read or written answers `502` with `mods_unconfirmed`.

The switches live in `/<resource_prefix>/launcher/mods`, which holds each switch that differed from the default when it was made, such as `{"creative": {"fawe": false}}`. A switch back to the default removes its entry, so a later change of that default in the pinned content reaches the world. When a default changes to match a stored switch, the entry stays, and it wins over any later default until someone switches that mod. A running world is not touched: the switch applies at its next start, when the start command names the mods that are on. Whatever the parameter holds, an id the pinned content does not list for that world is never sent, so a switch can only choose among pinned mods ([worlds](worlds.md)).

A site's role may call both routes; The Lobby shows its mods page only to a Member with the `minecraft-admin` grant. The operator's `mods`, `mod-on` and `mod-off` ([cloud controls](cloud-controls.md)) call the same routes.

### The host adapter

The function carries the Crafty adapter it calls, `minecraft_crafty.py` with the two modules it imports and the pinned server content `server.json` it applies, in its package's `adapter` folder (`scripts/package_idle_stop.py --function launcher`), and reads them when it starts. Every game start, drain, restore, allowlist and operator command the function sends begins with lines that compare the host's `/opt/minecraft-crafty/scripts` against those files' SHA-256 and, when any differs or is not root's own regular file that nobody else may write, unpack the carried files beside it, check them again, rename each into place, replacing whatever held its name, and check them once more where they landed. A host whose adapter matches changes nothing. A host without `/opt/minecraft-crafty/scripts` (a world host's first-boot script creates it before anything else), or whose folder is not root's or may be written by anyone else, or where a folder above it would let anyone but root rename it, fails the command before it runs, because root runs what that folder holds. So a deploy of the launcher is the only step an adapter change needs, and the host has the new adapter from its next start, allowlist or operator change; nothing copies the adapter to the host by hand ([ADR 0007](../adr/0007-the-launcher-carries-the-host-adapter.md)). The same holds for a change to `runtime/crafty/server.json`: the adapter's `start` applies it to the stopped server before Crafty starts it ([ADR 0008](../adr/0008-the-adapter-applies-the-pinned-server-content.md)). A stop's drain installs too, so a host that never got as far as a start can be stopped. The idle stop's own drain does not: it relies on the adapter an earlier Launcher command left on the host. The files travel compressed in the command, `server.json` without its indentation. Go tests check a 64 KiB budget for the installer, and for each world's start with every mod it lists, ten sample players and one operator. Larger lists can produce longer commands. AWS documents no limit for a Run Command parameter, so if a start fails because Run Command refuses the command for its size, the catalog in `server.json` has outgrown what it accepts: take the newest mods back out and deploy.

The Cloudflare token is read at runtime from one SSM SecureString, `/<resource_prefix>/launcher/cloudflare-token` by default, which you create (G6 in aws-setup's `aws-design.md`). [ADR 0005](../adr/0005-lobby-launcher-starts-from-aws.md) records why the token moves into AWS for these starts. OpenTofu, the function's environment, state and logs hold only its name. The token is sent only to the fixed Cloudflare API, redirects are refused, and errors never include it.

## Deploy

The [Deploy workflow](cloud-controls.md#deploys) builds the package and runs the root from GitHub Actions: Craig starts a run with `mode` set to `plan`, approves it as the `deploy` environment's reviewer and reads it, then starts and approves one with `mode` set to `apply` and that plan's digest; nothing below runs a deploy from a workstation. Steps 1 and 2 are the administrator's one-time setup of the launcher's IAM pieces and token, done from any terminal with the profiles named after `aws sso login`. A cloud thread counts as a terminal ([cloud controls](cloud-controls.md#from-a-cloud-thread)), though step 1 has not been tried from one and step 2 stays Craig's. Steps 3 to 5 are the deployment inputs and the checks. Check each output against what's shown before going on.

1. **Create the launcher's boundary and widen the operator role (administrator, once).** The operator role can create roles only inside the host boundary, which doesn't allow starting or stopping EC2. Set your prefix and account, then create the boundary policy and add the launcher statements to the operator role (an existing boundary from before the stop existed gets a new version instead; see [cloud controls](cloud-controls.md#one-time-setup)):

   ```sh
   prefix=minecraft-family          # resource_prefix from your private deployment.tfvars
   account=793680745829             # the workloads account
   sed -e "s/123456789012/$account/g" -e "s/example-prefix/$prefix/g" \
     docs/operations/operator-role/launcher-boundary.json.example > /tmp/launcher-boundary.json
   aws iam create-policy --profile workloads-admin --policy-name minecraft-launcher-boundary \
     --policy-document file:///tmp/launcher-boundary.json --tags Key=project,Value=minecraft
   ```

   This prints the new policy with `"Arn": "arn:aws:iam::793680745829:policy/minecraft-launcher-boundary"`. A boundary that already exists takes each change of the example as a new version instead (`aws iam create-policy-version … --set-as-default`), as the [archives listing](#archives) did on November 14, 2026. Then:

   ```sh
   sed -e "s/123456789012/$account/g" -e "s/example-launcher-boundary/minecraft-launcher-boundary/g" \
     -e "s/example-prefix/$prefix/g" \
     docs/operations/operator-role/launcher-operator.json.example > /tmp/launcher-operator.json
   aws iam put-role-policy --profile workloads-admin --role-name minecraft-operator \
     --policy-name launcher --policy-document file:///tmp/launcher-operator.json
   ```

   `put-role-policy` prints nothing when it succeeds.

2. **Save the Cloudflare token as a SecureString.** Use the same 1Password item the workstation start uses (the `op://…` reference in your Cloudflare env file). 1Password asks for approval, then:

   ```sh
   op read --no-newline "op://<vault>/<item>/credential" | aws ssm put-parameter --profile workloads-admin \
     --region us-west-2 --name "/$prefix/launcher/cloudflare-token" --type SecureString \
     --tags Key=project,Value=minecraft --value file:///dev/stdin
   ```

   This prints `{"Version": 1, "Tier": "Standard"}`. To rotate the token later, run the same command again with `--overwrite` added and without `--tags`. A cloud thread never reads the token. When the work runs in one, Craig types the value into the parameter himself, in Parameter Store in the AWS console.

3. **Add the launcher to the private deployment inputs.** The Deploy workflow builds the package itself (`scripts/package_idle_stop.py --function launcher`, reproducible: the same source and Go toolchain always give the same bytes) and names it through `package_dir`, so the inputs carry no `package_path`. Find the sites' roles with the read-only profile:

   ```sh
   aws iam list-roles --profile workloads-readonly --query "Roles[?starts_with(RoleName,'site-')].Arn"
   ```

   This prints each site environment's roles. Use `site-<environment>-server`, the site's own Lambda role, for each environment The Lobby has deployed (the-lobby's `infra/environments/`). Then add this to the private `deployment.tfvars` the Deploy workflow reads from the state bucket ([the private inputs](cloud-controls.md#the-private-inputs)):

   ```hcl
   launcher = {
     sites = {
       dev  = "arn:aws:iam::793680745829:role/site-dev-server"
       prod = "arn:aws:iam::793680745829:role/site-prod-server"
     }
     permissions_boundary_arn = "arn:aws:iam::793680745829:policy/minecraft-launcher-boundary"
     control_role_arn         = "arn:aws:iam::793680745829:role/minecraft-server-control"
   }
   ```

   `control_role_arn` admits the server control role beside the sites; leave it out until that role exists.

   Each key puts that site's environment in its function's name (`<prefix>-dev-launcher`, `<prefix>-prod-launcher`). A site's permissions boundary lets it call only backends named `*-<its environment>-*`, so a site that has no function here cannot reach the others'. Leave out an environment the site has not deployed yet and add it later: the plan then creates only that environment's function.

   A deployment made before October 2026 had `site_role_arn` and `site_environment` instead; replace them with `sites = { dev = <that role> }`. The configuration moves the existing resources to their `dev` key, so the plan shows them as moved, not replaced.

4. **Plan and apply from GitHub.** Merge the change, run the Deploy workflow by hand with `mode` set to `plan`, approve it under Review deployments, and read the run's summary. Expect creates only (and, for a deployment made before October 2026, the moves above). Those are, once, each world's state parameter and the mods, allowlist and operators parameters, and then per environment the function with its role and inline policy, the log group, the async invoke setting, the Function URL, its permissions (two for the site, two more for the control role), the SNS topic and email subscription, and the alarm. Any change to the buckets or the network, and any replacement, is a stop condition (when this was first run, so was any change to the family host and its data disk, which the [retirement](worlds.md#the-family-hosts-retirement) removes); a plan that adds or replaces a world host is read as [worlds](worlds.md) describes. Then start the workflow by hand with `mode` set to `apply` and `plan` set to the digest at the end of the plan run's summary, approve it, and read that run's summary. Then confirm each new SNS subscription email (one per environment). The Function URLs and ARNs are the `launchers` output; the plan summary does not print them, so read them once with the read-only profile, which needs no checkout or state copy, or from the-lobby's environment files after step 6:

   ```sh
   aws lambda get-function-url-config --profile workloads-readonly --region us-west-2 \
     --function-name "$prefix-dev-launcher" --query '{url: FunctionUrl, function_arn: FunctionArn}'
   ```

   This prints that environment's `url` (`https://<id>.lambda-url.us-west-2.on.aws/`) and `function_arn`; repeat it with `$prefix-prod-launcher`.

5. **Check it.** From any terminal with your administrator profile, which may call the Function URL too:

   ```sh
   export LAUNCHER_URL=<url>
   AWS_PROFILE=workloads-admin task server:status
   ```

   With every world off, this prints `{"name":"Survival","state":"stopped","connection":{…},"worlds":[…]}`, the first world at the top and every world in `worlds`. `WORLD=creative task server:start` starts that world and follows its status through `starting` to `ready`, with `creative.<the public hostname>` pointing at the new address; `WORLD=creative task server:stop` drains it and follows it to `stopped`. Without `WORLD` both act on the first world. The [Server control workflow](cloud-controls.md#the-server-control-workflow) does the same from the Actions tab.

6. **Connect each site** in the-lobby: that environment's `minecraft_backend_url` and `minecraft_backend_function_arn` (`infra/environments/<environment>/<environment>.tfvars`) take the `url` and `function_arn` printed for the same environment. The site's deploy then lets its role call `lambda:InvokeFunctionUrl` and `lambda:InvokeFunction` on the function. The Launcher is marked ready in `web/src/tools.ts` for every environment at once.

## Cost

With three stopped worlds, a status request normally makes one EC2 call and three SSM reads. If a parallel read cannot confirm parking, that world needs one extra SSM read. For a running host, the Launcher also checks the idle-stop record if configured and pings the game when needed.

The page polls every 30 seconds while it is visible, or every 5 seconds during a start or stop, which stays well inside Lambda's free tier. A stop adds a few runs of the function while it follows the drain. A standard SecureString costs nothing. Each environment's alarm watches four metrics, about $0.40 a month per environment. Each world's host costs its compute only while it runs ([infrastructure](infrastructure.md#cost-review)).

## Evidence limits

`task check` runs the Go unit tests (state rules, start, stop, restore and retry, the follow-up runs' steps against fake AWS, Cloudflare and SSM answers, the worlds' configuration and its match with the pinned content, the mods switches, the allowlist's lookups, record and command, the archives listing, the operators' record, command and start file, the family goals' totals and leaderboard over synthetic readings, token-safe errors and the HTTP answers) and the mocked plan assertions. None of this calls AWS. Before relying on it, a live check must show a start from the site reaching `ready` with DNS updated, a stop from the site or the workflow reaching `stopped` with the archive in S3 and the hostname parked, the page following an idle stop through `stopping` to `stopped`, and a restore from the workflow reaching `ready` with the archive's world. For the world hosts, none of that has been shown yet: the [proof run](worlds.md#the-proof-run-for-a-world) is that check, for each world.

The [goal verification recipe](../../.agents/skills/verify-minecraft/features/family-goals.md) uses invented players. The [rollout check](#roll-out-family-goals) covers the real statistics layout and deployed permissions.
