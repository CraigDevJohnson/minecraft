# Worlds and mods

Each world runs on an EC2 host of its own ([ADR 0009](../adr/0009-one-host-per-world.md)). [`runtime/crafty/server.json`](../../runtime/crafty/server.json) names the worlds and pins everything they run, and OpenTofu makes one host per world from that list. This runbook covers what the file holds, how to add a mod or a world, the first Deploy, the proof run for a world, and the record of the old family host's retirement. Day-to-day starts and stops are in [cloud controls](cloud-controls.md).

Status: the first Deploy ran on 2026-11-11 (Deploy runs 42983546750 and 42985094870), and the same day every world started, passed the Minecraft health check (run 42993895587), took Java and Bedrock joins, idle-stopped with an archive and a parked address, started again, and switched a mod off and on. Which plugins each server loaded has not been read on a host. That proof was on Paper. The move to Fabric and NeoForge ([below](#the-move-from-paper)) went live later that day (Deploy run 43070210192). Every world then started on its loader and passed the health check (run 43071539445).

## What the pinned content holds

`server.json` is schema 3 and has four parts ([ADR 0010](../adr/0010-fabric-and-neoforge-worlds.md)).

- **`base`** is the server properties the worlds share (the port, the allowlist switches, `max-players`, and so on).
- **`loaders`** is what each loader's server holds. `fabric` has Fabric's server launcher (the `jar` Crafty launches), Fabric API, and Geyser and Floodgate for Fabric. `neoforge` has NeoForge's starter jar (the `jar` Crafty launches), NeoForge's installer, and Geyser and Floodgate for NeoForge. Each also has Geyser's approved configuration, under that loader's own folder in `config/`.
- **`mods`** is the catalog. A mod is a Fabric or NeoForge mod with an id, a `name`, a `version`, the `loaders` it runs on, a jar `path` under `mods/`, a `url`, a `sha256`, a `summary` for the mods page, and optionally `managed_files`: configuration the adapter writes at each start while the mod is on, and `needs`: the ids of library mods in the catalog that must load with it. A start puts a needed library on with the mod and takes it off with the last mod that needs it. A library is listed by no world, so the mods page does not show it. Managed files can be canonical JSON, Java properties or TOML. They stay in place when the mod is off.
- **`worlds`** is an ordered list. Its order is the display order, and the first world is the one a request that names no world means. Each world has an `id`, a `name`, its `loader`, `server_properties` of its own (`level-name`, `gamemode`, `motd`), and `mods`: each catalog id the world may run, with `true` or `false` for its default. A world may list only mods that run on its loader.

| World | Loader | Game mode | Mods off by default |
| --- | --- | --- | --- |
| `survival` | Fabric | survival | Chunky, WorldEdit |
| `creative` | Fabric | creative, forced | Chunky, FallingTree, Healing Campfire, Starter Kit |
| `adventure` | NeoForge | survival | Chunky |

Every world lists every mod that has a build for its loader, so a `minecraft-admin` Member can switch any of them on or off. Without a stored switch, a world starts with all of its mods except those in the last column. Chunky is a job to run, so switch it on to build the map ahead of time and off again when it finishes. Keep a player online while it runs, because idle stop counts only players. While it is on, the server does not wait for each chunk to reach the disk, so a host that fails can lose the newest ones. Flan has a build for each loader, so the catalog holds it twice: `flan` for the Fabric worlds and `flan-neoforge` for `adventure`.

| Mod | What it does | Worlds |
| --- | --- | --- |
| [Flan](#land-claims) | Claim land with a golden hoe | all three |
| [WorldEdit](#land-claims) | Bulk building tools for the world's operators | all three |
| Sit | Sit on stairs with a click | all three |
| [Ledger](#undo-one-players-damage) | Records block changes so an operator can undo one player's damage | `survival`, `creative` |
| Lithium | Speeds up the server without changing how the game plays | all three |
| spark | Shows what is slowing the server down (`/spark`) | all three |
| Chunky | Builds the map ahead of time (`/chunky`) | all three |
| FallingTree | Chop one log and the whole tree comes down | all three |
| Sleep | One player in bed skips the night for everyone | all three |
| Healing Campfire | Standing near a campfire heals you | all three |
| No Hostiles Around Campfire | Monsters do not spawn near a lit campfire | all three |
| Replanting Crops | Harvest a crop with a hoe, or cocoa with an axe, and it replants itself | all three |
| Starter Kit | New players get a kit of starting gear when they first join | all three |
| Zombie Proof Doors | Zombies cannot break down doors | all three |
| Essential Commands | `/home`, `/tpa` and `/spawn` | `survival`, `creative` (it has no NeoForge build) |
| Universal Graves | When you die, your items wait in a grave where you fell | `survival`, `creative` (it has no NeoForge build; needs Polymer) |

When a mod joins the catalog, list it for every world whose loader it runs on.

From version 8.3, No Hostiles Around Campfire by default ignores campfires that came with a village or another structure, and those a player placed there before that version. Its managed file sets `campfiresInStructuresBlockSpawns` to `true` so they keep monsters away. Each start replaces that file, so any other setting changed in game goes back to its default. Change it in `server.json` instead. Lighting any campfire also sets hostile mobs within 24 blocks on fire, unless they have a name tag.

By default, Universal Graves lets anyone open or break a grave after 15 minutes. Its managed file sets `non_owner_protection_time` to `-1`, which keeps a grave private to the player who died for as long as it stands. Graves that stood before this setting are covered too. The game rule `universal_graves:protection_time` wins over the file, so leave it at its default, `-2`. To let someone else collect the items, the player who died runs `/graves`, picks the grave and clicks **Remove Protection** twice. Anyone can then open or break that grave. The mod does not always save this, so after a restart the grave may be private again until the player repeats the step. If nobody comes back for a grave, an operator can run `/graves all modify`, pick it and click **Break Grave** twice. Its items then drop where it stood.

Healing Campfire, No Hostiles Around Campfire, Replanting Crops, Starter Kit and Zombie Proof Doors need Collective (`collective`). Universal Graves needs Polymer (`polymer`). Ledger needs Fabric Language Kotlin (`fabric-language-kotlin`).

Lithium, spark and Chunky have a jar for each loader, so each is in the catalog twice, like Flan.

`server.json` travels inside every command the Launcher sends a host, and Go tests keep the install script, and each world's start with every mod on and ten players, under 64 KiB ([launcher](launcher.md)). A mod adds about 200 bytes.

World and mod ids match `^[a-z][a-z0-9-]{0,31}$`, because they travel unquoted in the commands the Launcher sends. A world may not set `server-port`, `online-mode`, `white-list`, `enforce-whitelist`, `enable-rcon` or `enable-query`. The adapter refuses a manifest that breaks these rules, and the Launcher refuses to start up unless the manifest's world ids are exactly the worlds OpenTofu gave it.

Only a mod a world lists can be switched on for it. The mods list the Launcher answers carries each mod's `source`, its page on Modrinth, which the Launcher works out from the pinned `url`; the site links the mod's name to it. A Member with the site's `minecraft-admin` grant switches mods on the site; an operator can use the [Server control workflow](cloud-controls.md#the-server-control-workflow) or `task server:mod-on` and `task server:mod-off`. The Launcher stores a switch in `/<resource_prefix>/launcher/mods` only if it differs from the default at that moment, and a switch applies at that world's next start. At that start the adapter downloads and checks any jar it lacks, writes the managed files of the mods that are on, and removes every other jar directly in `mods/`. A mod's own configuration under `config/` and its data in the world folder stay, so switching a mod back on brings its data back.

## Land claims

A player claims land with a golden hoe, and Flan then lets only the people they trust build or break there. Two managed files change how that works in three ways.

- **A player can open their own grave, even in someone else's claim.** Without an exception, Flan would refuse them. The Fabric worlds' `config/flan/flan_config.json` names `universal_graves:grave` in `breakBlockBlacklist` and `interactBlockBlacklist`, the blocks Flan leaves alone. Keep both lists when you change that file, because Flan reads a list the file leaves out as empty and drops the exception it ships with. Universal Graves then decides who may open the grave, and [only the player who died can](#what-the-pinned-content-holds).
- **A claim's owner cannot make players fly, stop their hunger or give them potion effects.** Flan has a setting for each, and the effects can be harmful. `globalDefaultPerms` in every world's `config/flan/flan_config.json` turns the three off, as Flan does by default. Keep them when you change that file, because Flan also drops a limit the file leaves out. Flan's other four default limits are milder and stay out of the file, so an owner can still stop monsters from spawning in their claim.
- **WorldEdit is for operators.** It changes blocks without asking Flan, so it works inside anyone's claim. `config/worldedit/worldedit.properties` sets `use-in-creative` to `false`, which leaves it to the world's [operators](launcher.md#operators).

In a claim made before these limits:

- Flying and freedom from hunger stop when the world next starts. `/flan permission` still answers "now set to true" for them, but nothing changes.
- A saved potion effect keeps working. To remove it, an operator stands in the claim, runs `/flan bypass` and then `/flan menu`, and picks **Edit Potioneffects**. They turn on **Remove Mode**, click the effect, and run `/flan bypass` again to end the bypass.
- The owner can instead run `/flan delete` there and claim the land again. That loses the people they trusted, any sub-claims and the claim's other settings. Players who are standing there keep getting the effect until they walk out.

An effect a player already has wears off by itself, normally within 20 seconds.

From version 1.12.9, Flan keeps copper golems from walking into a claim, or using a chest inside one, from outside it. This holds between two claims of the same player too. The claim's owner can allow it with the Copper Golem permission in the claim's menu.

On 2026-12-23, test servers built from this manifest let a player open and empty their own grave inside someone else's claim, and refused WorldEdit to a player in Creative who was not an operator. Another player could not open or break a grave after more than 15 minutes, inside the claim or outside it, also after a restart. On both loaders, a claim's owner could not make a visitor fly, stop their hunger or add an effect, and both ways to remove a saved effect worked. None of this has been tried on a live world yet.

## Undo one player's damage

Join `survival` or `creative` as an operator of that world. You must be in game to see the preview. On `adventure`, NeoForge cannot run Ledger, so use a [whole-world restore](crafty.md#recover-from-an-archive).

1. Stand by the damage. Run `/ledger inspect` and left-click a block or right-click a face to see its history. Finish with `/ledger inspect off`.
2. Search nearby with `/ledger search after:1h range:10`. This covers the last hour within 10 blocks of you. Check the source, action and time. TNT or lava can appear as `@tnt` or `@lava` instead of a player.
3. For blocks a player broke, replace `<player>` with the name in the results. Run `/ledger preview rollback source:<player> after:1h range:10 action:block-break`. For other damage, match the source and action in the results. Keep the time and range small, especially for a shared source like `@tnt` that can include other explosions.
4. Check the build and the work around it. If anything else would change, run `/ledger preview cancel` and narrow the search. If the preview fixes only the damage, run `/ledger preview apply`. Check that the missing blocks are back and nearby work is untouched.

Ledger can undo only changes it logged since it first ran on that world. It purges entries older than 30 days. It never logs WorldEdit's changes, so the operator who made one takes it back with `//undo` before leaving the world. When FallingTree fells a tree, Ledger logs only the block the player broke, so a rollback puts back that one log.

The record of who placed or broke each block is player data. Keep it on the host and in the world's archives. Each archive includes the world folder's `ledger.sqlite`, so older archives can still hold entries that Ledger has purged. Switching Ledger off removes both jars at the next start and keeps the database and `config/ledger.toml`.

No Ledger rollback has been run on a live world yet.

## Count hand placements in Creative

Leave **Ledger** on for Creative. After the updated Launcher has run one normal Creative stop, choose **Blocks placed** in Minecraft Admin. Confirm only when ready to replace the current goal. That first reading sets the starting point. Players earn one point for each block they place by hand after the starting stop. Progress updates when Creative stops again. Commands, automated changes, water, lava and fire earn nothing. Breaking a block later leaves the point in place.

The adapter stores the highest processed action ID and counts in `family-placements.json` next to the managed level’s `ledger.sqlite`. A backup or restore keeps them together. Ledger’s automatic purge removes old rows and preserves the action sequence. Starting with no checkpoint or with a sequence below the saved ID starts a new generation. Earlier goals cannot compare placement counts across that change. See [ADR 0013](../adr/0013-creative-hand-placements-from-ledger.md).

If a placement goal reports `502`, look for `warning: no placement checkpoint kept for this stop` in the drain output. Check that the pinned Ledger jar is enabled and the level database and its write-ahead log together fit in 512 MiB. A missing or invalid reading leaves the five ordinary counters and archive process intact. Preserve any damaged checkpoint for recovery. Removing it would force a new generation and require a new placement goal.

## Mod profiles

A [mod profile](cloud-controls.md#save-and-reapply-a-worlds-mod-settings) saves the switches that the Launcher would use at one world's next start, including settings that match the defaults. It contains no jars, world data, or mod configuration files.

The JSON file has `schema_version` 1, a `world` ID, and a nonempty `mods` object keyed by mod ID. Each entry has a boolean `enabled` and the catalog `version` when available. A saved version must match the Launcher's version exactly. A profile cannot change a pin.

Preview and apply reject the whole profile if the world differs, a listed mod is missing, or a saved version no longer matches. Mods added since the save keep their current settings. If the catalog changed, save the current settings to a **different file**, transfer the switches you still want to that file, and preview it.

## Change a server property

Edit `base.server_properties` in [`server.json`](../../runtime/crafty/server.json) for a shared setting, or the world's `server_properties` for an override. Stop all worlds before [Deploy](cloud-controls.md#deploys). The adapter applies the settings before Crafty starts the game, including the first start after a restore. Asking to start a running game leaves it alone.

The next start overwrites manual edits to managed settings. Other keys, comments and blank lines stay in place. Removing a key from both the base and the world stops managing it and leaves its last value in the file. A missing file starts with just the managed settings. If the file cannot be read safely or the update would take it over 1 MiB, the start fails without replacing it.

When the adapter updates the file, the host command `minecraft-instance start` returns the key names in `changed_properties`, without values. To verify a change such as `view-distance`, start the world through the Launcher and [open a Session Manager shell](crafty.md#open-a-shell-on-the-host). Check just that key in the world's `server.properties` under `/srv/minecraft/crafty/servers/<server-folder>/`.

## Check a Minecraft update

Every Monday at 15:17 UTC, [Pins](https://github.com/CraigDevJohnson/minecraft/actions/workflows/pins.yml) verifies every download and reports readiness for Mojang's latest Java Edition release. To check another release, choose **Run workflow**, set `readiness` to a version such as `26.4`, and leave `modrinth_version` blank. Use `latest` for the weekly report. Leave both inputs blank for the usual SHA-256 check.

To run the report locally, use `python3 scripts/check_pins.py --readiness 26.4`. Omit `26.4` to check the latest release. Neither the workflow nor the command edits the manifest.

The summary lists the pinned Geyser build and the game versions [GeyserMC supports](https://geysermc.org/wiki/geyser/supported-versions/). The table shows each pin once per loader, with unknown results and blockers first. Check **required** rows first. A missing Floodgate build blocks Bedrock on that loader. For a **catalog** mod, check the world's switches and dependencies before deciding whether it can stay off.

| Status | What to do |
| --- | --- |
| blocking | Modrinth returned no match for that file, loader, and release. Check the requested version and the mod page before ruling out an upgrade. |
| check upstream | Check the publisher's releases directly, including the NeoForge installer for the new Java version. |
| available | Review the newest match. Pins labels alpha and beta builds. Use the Modrinth ID in a separate run to get the file URL and checksum. |
| unknown | Check the reported download or upstream error and rerun Pins. |

Missing builds alone leave the run green. Pins fails on a bad download, an inconclusive check, or new Bedrock or Java support beyond the pinned Geyser build. A newer build with unchanged support is informational.

When changing Geyser, record the build and supported versions in [client compatibility readiness](client-compatibility-readiness.md). Update the matching constants in [check_pins.py](../../scripts/check_pins.py) in the same PR. GeyserMC's support page describes current releases and does not preserve the old build's coverage.

## Keep a rollback point before a loader upgrade

A new loader can upgrade the world in place on its first start. Once the Launcher with this feature is deployed, the adapter keeps a separate copy of the archive that matches the stopped world. You no longer need to record the key by hand.

1. Stop each world and wait for `stopped` before deploying the new pins. A mod change alone does not create a rollback point.
2. Start each affected world with **Server control**. Before replacing a loader jar, the adapter copies the archive and its checksum to `instances/<world>/crafty/keep/` in S3. If the copy fails, resolve the error and retry the start. The old loader stays in place.
3. Check the start log for `kept_archive`. If the host result is still pending, run **Server control** with `status` for the same world. In S3, confirm that the archive and its `.sha256` file are both under that world's `keep/` prefix.
4. If the first start times out after installing the loader, a retry uses the new jar and prints no new key. Check `keep/` for the pair with the timestamp of the stop or restore before the upgrade. Run the [world checks](#the-proof-run-for-a-world) before releasing the copy.

**To roll back**, stop the worlds and deploy the previous compatible pins with a Launcher that supports kept archives. [Restore the affected world](crafty.md#recover-from-an-archive) through **Server control**. Pass the name with its prefix, for example `keep/20261213T110000Z.tar.gz`. Dropping `keep/` selects the ordinary archive, which may have expired. The hub's Backups panel lists ordinary archives only.

**To release a copy**, first confirm that the upgraded world works and has a new verified stop archive. Sign in to the workloads account as **WorkloadsAdmin**. In the S3 console, open the backup bucket and check the world and timestamp under `instances/<world>/crafty/keep/`. Select just the matching archive and its `.sha256` file, then choose **Delete**. Leave the regular archives and older object versions alone. Until release, the pair adds storage and stays outside [automatic pruning](../adr/0004-crafty-multiverse-rebuild.md#pre-upgrade-archives).

## Add a mod

A mod is added by pull request. Nothing reaches a world that is not pinned here.

1. **Check that it fits.** It must be a Fabric mod (for `survival` and `creative`) or a NeoForge mod (for `adventure`) for the pinned Minecraft version, and it must run on the server alone. A mod that adds blocks, items or creatures needs the same mod in each player's Minecraft, which a Bedrock player cannot install: pin one only for a world meant for Java players who have it. Read what its project says about Geyser and Floodgate, and which other mods it requires: each of those is pinned too.
2. **Find the pin.** Use the exact release file's HTTPS URL, with no query string and no `latest` in the path, on one of the download hosts the adapter allows: `github.com`, `cdn.modrinth.com`, `download.geysermc.org`, `meta.fabricmc.net` or `maven.neoforged.net`. For a mod Modrinth hosts, run the **Pins** workflow by hand with `modrinth_version` set to the version's eight-character id. It prints the file's URL, its name and the SHA-256 of the file as downloaded, after checking the download against the SHA-512 Modrinth publishes. For a GitHub release, download the jar once and take its SHA-256 (`sha256sum <file>`).
3. **Add it to `mods`** in `server.json` under a new id, with its `name`, `version`, `loaders` (`fabric`, `neoforge` or both), `path` (`mods/<file>.jar`), `url`, `sha256`, and a one-sentence `summary` of what the mod does, which the mods page shows. If Modrinth lists a required dependency other than Fabric API, add that library to the catalog too and name it in the mod's `needs`.
4. **List it under the worlds that may run it**, in each world's `mods`, with `true` to have it on by default or `false` to leave it for a Member to switch on.
5. **Give it managed files only if it needs them.** Set `format` to `canonical-json-v1` for JSON (also valid YAML), `properties-v1` for Java properties (`key=value`) or `toml-v1` for TOML. For TOML, give `content` one or more nonempty tables of 64-bit integers or booleans. Table names and keys use only `A-Z`, `a-z`, `0-9`, `_` and `-`. The adapter sorts tables and keys and writes `[table]` and `key = value` lines with a final newline. Pin the SHA-256 of the rendered bytes. The adapter refuses a manifest whose checksum does not match.
6. **Change the `revision`** string, run `.tools/bin/task check`, and open the pull request. `task check` is offline and can only tell that a pin is well formed. The Pins workflow runs on the pull request, downloads every pinned file and fails on a SHA-256 that does not match. Do not merge with it red.
7. **Deploy** after the merge, with every world stopped ([cloud controls](cloud-controls.md#deploys)). The plan shows the Launcher functions' new package and nothing about a host. The mod reaches each world that lists it at that world's next start.

Updating a mod is the same edit to its `version`, `path`, `url` and `sha256`. The old jar goes at the next start because it is no longer wanted. Removing a mod from the catalog, or from a world's `mods`, removes its jar the same way and leaves its data folder until someone deletes it in a [shell on the host](crafty.md#open-a-shell-on-the-host).

## Add a world

1. **Add it to `worlds`** in `server.json`: an `id`, a `name`, its `loader`, its `server_properties` and its `mods`. Put it where it should appear on the page. The first entry is the default world, so add a new one after it unless the default should change.
2. **List Flan for it**, if it should have land claims: `flan` for a Fabric world, `flan-neoforge` for a NeoForge one.
3. **Add the id to the two workflow choices**, which GitHub needs written out: the `world` input of `.github/workflows/server-control.yml` and of `.github/workflows/minecraft-health.yml`.
4. **Run `.tools/bin/task check`.** Several tests name the worlds on purpose (the mocked plan in `infra/tests/infrastructure.tftest.hcl`, `tests/test_minecraft_crafty.py`, `lambda/launcher/worlds_test.go`); update them to the new list.
5. **Create the world's DNS record** before its first start: an A record named `<id>.<the public hostname>`, DNS only, TTL 60, on `192.0.2.1` ([below](#the-first-deploy)).
6. **Deploy** with every world stopped. Expect creates only for the new world: its host, its two state parameters and its idle-stop target. The Launcher and idle-stop functions and their policies change in place, and so does the host role's backup policy, which gains the world's prefix. Any replacement or destroy is a stop condition.
7. **Run the [proof run](#the-proof-run-for-a-world)** for the new world.

The private deployment inputs do not change: nothing names a world there. The allowlist of record already covers the new world.

Removing a world is the reverse edit. The next plan destroys that world's host, root disk and parameters, so it needs Craig's explicit approval of those destroys. The world's archives stay in S3 under `instances/<id>/crafty/`.

## The first Deploy

This is the Deploy that brings the world hosts. It is done once. Its steps still name the family host and the inputs it used, which the [retirement](#the-family-hosts-retirement) removes from the configuration.

**Before the plan**

1. **Stop the family server** with the current Launcher (the Server control workflow's `stop`), and wait for `stopped`. After this Deploy the Launcher no longer reaches the family host, so this is the last stop that archives it from the cloud. The family host then stays stopped.
2. **Create three DNS records** in the Cloudflare zone, one per world: type A, named `survival.<the public hostname>`, `creative.<the public hostname>` and `adventure.<the public hostname>`, **DNS only** (not proxied), TTL 60, pointing at `192.0.2.1`. The Launcher only ever updates an existing record and never creates one. A world started without its record still starts its game, but the run fails, the alarm emails you, and the page shows no address. The Launcher's existing Cloudflare token must be able to edit records in that zone; that has not been checked for the new names.
3. **Change nothing in the private inputs.** Every variable keeps the value it has. `instance_ids = ["family"]` stays, and `launcher.server_name` is still accepted and no longer used. No IAM step is needed by hand: the committed role and boundary examples already scope hosts by the `Project` tag and parameters by the resource prefix, and the live policies were applied from them.
4. **Check the account's on-demand vCPU quota** covers three more `m7g.large` hosts launching at once (six vCPUs). They power themselves off within minutes, but they all launch in the one apply.

**Read the plan**

Run the Deploy workflow with `mode` set to `plan` and read its summary. With the launcher on two sites and the idle stop on, expect:

- **Added:** three `aws_instance.world` hosts, three `world_launcher_state` and three `world_idle_stop_state` parameters, `launcher_mods`, `launcher_allowlist`, and the idle-stop targets for `creative` and `adventure`. That is 13 to add.
- **Changed in place:** each Launcher function and its role policy, the idle-stop function, its role policy, its schedule rule and alarm (descriptions), the host role's backup policy (it gains the worlds' prefixes), and the idle-stop target that moves to `survival` and gains its input.
- **Destroyed: nothing.** `0 to destroy` is the rule.

Stop and report if the plan has any line for the family host (`aws_instance.host`), its data disk or attachment, a bucket or the network, or any replacement. The move of the one schedule target has only been planned against mocks; if the real plan shows that target replaced instead of updated, stop and read it before going on.

**Apply and check**

1. Start the workflow again with `mode` set to `apply` and that plan's digest, and approve it.
2. Each new host boots once, sets itself up and powers off. A few minutes after the apply, the Server control workflow's `status` with `world` left at `none` should list all three worlds as `stopped`. A first boot whose set-up failed powers off as well, so `stopped` does not prove the set-up. The next boot, which is the world's first start, tries it again while the adapter waits up to ten minutes for it. If it fails again the host powers itself off and the start reads `failed`; if it is only slow, the start fails with "the host's setup did not finish" and the next Start carries on. The script's output is in `/var/log/cloud-init-output.log` on the host, and a host that powered off can be read from the EC2 console's system log for the instance.
3. **Add the players again.** The worlds are fresh and the allowlist of record starts empty, so run the Server control workflow's `allowlist-add` once for each family player ([allowlist](allowlist.md)). It works with every world stopped, and one change covers all three worlds.
4. Run the proof run for each world, the same day.

The existing `/minecraft` page keeps working before the-lobby shows a card per world: a request that names no world means the first world, so its Start starts the new `survival` and shows `survival.<the public hostname>`.

## The proof run for a world

Run it once for each world after the first Deploy, and again for a new world. Use the Server control workflow with `world` set to the world.

1. **Start it.** A first start boots the host, pulls Crafty's image, downloads the jars, creates the server and, when S3 holds an archive for the world, restores the newest. That can take longer than the Launcher's 15-minute start deadline, and the run then ends red on `failed`. Run `start` again: it carries on where the first stopped. Expect `ready`.
2. **Check the address.** `status` shows the world `ready` with `<world>.<the public hostname>` for Java and for Bedrock on port 19132.
3. **Run the [Minecraft health](unattended-health.md) workflow** with the same world. Expect `healthy`, with `dns_matches_host`, `java_status_ok`, `bedrock_discovery_ok` and `nethernet_signaling_ok` all true.
4. **Join.** A Java client and a Bedrock client join the address, and an account that is not on the allowlist is refused. The Bedrock player should be one added while the world was stopped: that proves Floodgate admits a player from the entry the start wrote, which no test can show. A Bedrock client accepts the trust prompt once for each world.
5. **Check the world is the right one.** Players are in the world's game mode. In a [shell on the host](crafty.md#open-a-shell-on-the-host), `sudo ls /srv/minecraft/crafty/servers/*/mods` lists Geyser, Floodgate, the loader's own jars, and the mods that are on for the world with the libraries they need, and no other, and the top of the server's log (`logs/latest.log` beside `mods`) names each as loaded.
6. **Stop it** with nobody playing. Expect `stopped`, an archive and its `.sha256` under `instances/<world>/crafty/` in the backup bucket, and the hostname back on `192.0.2.1`.
7. **Start it again.** What was built in step 4 is still there.
8. **Switch a mod** off with `mod-off`, stop and start the world, and check in `mods` that it is gone; then switch it back on the same way.
9. **Leave it empty** for the idle time once, and see the idle stop take it to `stopped` with a new archive.

Restoring an older archive by hand needs a world host that has finished its first start; on a rebuilt host, start the world once (it restores the newest archive), stop it, then restore. The restore on a rebuilt host is proven the first time a Deploy replaces the world hosts, which any change to the first-boot script or to `world_host_generation` causes: after that apply, start the world and check that it is the world from its last stop, not a fresh one.

## Restore drill results

Record each [live restore drill](crafty.md#restore-drill) here. Use the UTC archive name from the Server control summary and elapsed times in seconds. Link the run and note any failure. Leave unmeasured times blank. Keep earlier results when adding a run after a loader change.

| World | Date (UTC) | Archive | Restore to ready | Ready to stopped | Total | Result and run |
| --- | --- | --- | ---: | ---: | ---: | --- |
| `survival` | 2026-12-24 | `20261224T211247Z.tar.gz` | 42 | 52 | 94 | Passed: [run](https://github.com/CraigDevJohnson/minecraft/actions/runs/51678725930) |
| `creative` | 2026-12-24 | `20261224T211247Z.tar.gz` | | | | Failed: the restore ran 14 seconds after the host started and ended with `Crafty API GET request failed`, before it changed any folder. [Run](https://github.com/CraigDevJohnson/minecraft/actions/runs/51679143057). A [restore](https://github.com/CraigDevJohnson/minecraft/actions/runs/51679774989) of the same archive on the running host then reached `ready` |
| `creative` | 2026-12-24 | `20261224T224000Z.tar.gz` | 53 | 52 | 105 | Passed: [run](https://github.com/CraigDevJohnson/minecraft/actions/runs/51680196921) |
| `adventure` | 2026-12-24 | `20261224T211253Z.tar.gz` | 53 | 52 | 105 | Passed: [run](https://github.com/CraigDevJohnson/minecraft/actions/runs/51680707070) |

Every world lists every mod that has a build for its loader, so a `minecraft-admin` Member can switch any of them on or off. Without a stored switch, a world starts with all of its mods except those in the last column. Chunky is a job to run, so switch it on to build the map ahead of time and off again when it finishes. Keep a player online while it runs, because idle stop counts only players. While it is on, the server does not wait for each chunk to reach the disk, so a host that fails can lose the newest ones. Flan has a build for each loader, so the catalog holds it twice: `flan` for the Fabric worlds and `flan-neoforge` for `adventure`.

| Mod | What it does | Worlds |
| --- | --- | --- |
| [Flan](#land-claims) | Claim land with a golden hoe | all three |
| [WorldEdit](#land-claims) | Bulk building tools for the world's operators | all three |
| Sit | Sit on stairs with a click | all three |
| [Ledger](#undo-one-players-damage) | Records block changes so an operator can undo one player's damage | `survival`, `creative` |
| Lithium | Speeds up the server without changing how the game plays | all three |
| spark | Shows what is slowing the server down (`/spark`) | all three |
| Chunky | Builds the map ahead of time (`/chunky`) | all three |
| FallingTree | Chop one log and the whole tree comes down | all three |
| Sleep | One player in bed skips the night for everyone | all three |
| Healing Campfire | Standing near a campfire heals you | all three |
| No Hostiles Around Campfire | Monsters do not spawn near a lit campfire | all three |
| Replanting Crops | Harvest a crop with a hoe, or cocoa with an axe, and it replants itself | all three |
| Starter Kit | New players get a kit of starting gear when they first join | all three |
| Zombie Proof Doors | Zombies cannot break down doors | all three |
| Essential Commands | `/home`, `/tpa` and `/spawn` | `survival`, `creative` (it has no NeoForge build) |
| Universal Graves | When you die, your items wait in a grave where you fell | `survival`, `creative` (it has no NeoForge build; needs Polymer) |

When a mod joins the catalog, list it for every world whose loader it runs on.

From version 8.3, No Hostiles Around Campfire by default ignores campfires that came with a village or another structure, and those a player placed there before that version. Its managed file sets `campfiresInStructuresBlockSpawns` to `true` so they keep monsters away. Each start replaces that file, so any other setting changed in game goes back to its default. Change it in `server.json` instead. Lighting any campfire also sets hostile mobs within 24 blocks on fire, unless they have a name tag.

By default, Universal Graves lets anyone open or break a grave after 15 minutes. Its managed file sets `non_owner_protection_time` to `-1`, which keeps a grave private to the player who died for as long as it stands. Graves that stood before this setting are covered too. The game rule `universal_graves:protection_time` wins over the file, so leave it at its default, `-2`. To let someone else collect the items, the player who died runs `/graves`, picks the grave and clicks **Remove Protection** twice. Anyone can then open or break that grave. The mod does not always save this, so after a restart the grave may be private again until the player repeats the step. If nobody comes back for a grave, an operator can run `/graves all modify`, pick it and click **Break Grave** twice. Its items then drop where it stood.

Healing Campfire, No Hostiles Around Campfire, Replanting Crops, Starter Kit and Zombie Proof Doors need Collective (`collective`). Universal Graves needs Polymer (`polymer`). Ledger needs Fabric Language Kotlin (`fabric-language-kotlin`).

Lithium, spark and Chunky have a jar for each loader, so each is in the catalog twice, like Flan.

`server.json` travels inside every command the Launcher sends a host, and Go tests keep the install script, and each world's start with every mod on and ten players, under 64 KiB ([launcher](launcher.md)). A mod adds about 200 bytes.

World and mod ids match `^[a-z][a-z0-9-]{0,31}$`, because they travel unquoted in the commands the Launcher sends. A world may not set `server-port`, `online-mode`, `white-list`, `enforce-whitelist`, `enable-rcon` or `enable-query`. The adapter refuses a manifest that breaks these rules, and the Launcher refuses to start up unless the manifest's world ids are exactly the worlds OpenTofu gave it.

Only a mod a world lists can be switched on for it. The mods list the Launcher answers carries each mod's `source`, its page on Modrinth, which the Launcher works out from the pinned `url`; the site links the mod's name to it. A Member with the site's `minecraft-admin` grant switches mods on the site; an operator can use the [Server control workflow](cloud-controls.md#the-server-control-workflow) or `task server:mod-on` and `task server:mod-off`. The Launcher stores a switch in `/<resource_prefix>/launcher/mods` only if it differs from the default at that moment, and a switch applies at that world's next start. At that start the adapter downloads and checks any jar it lacks, writes the managed files of the mods that are on, and removes every other jar directly in `mods/`. A mod's own configuration under `config/` and its data in the world folder stay, so switching a mod back on brings its data back.

## Land claims

A player claims land with a golden hoe, and Flan then lets only the people they trust build or break there. Two managed files change how that works in three ways.

- **A player can open their own grave, even in someone else's claim.** Without an exception, Flan would refuse them. The Fabric worlds' `config/flan/flan_config.json` names `universal_graves:grave` in `breakBlockBlacklist` and `interactBlockBlacklist`, the blocks Flan leaves alone. Keep both lists when you change that file, because Flan reads a list the file leaves out as empty and drops the exception it ships with. Universal Graves then decides who may open the grave, and [only the player who died can](#what-the-pinned-content-holds).
- **A claim's owner cannot make players fly, stop their hunger or give them potion effects.** Flan has a setting for each, and the effects can be harmful. `globalDefaultPerms` in every world's `config/flan/flan_config.json` turns the three off, as Flan does by default. Keep them when you change that file, because Flan also drops a limit the file leaves out. Flan's other four default limits are milder and stay out of the file, so an owner can still stop monsters from spawning in their claim.
- **WorldEdit is for operators.** It changes blocks without asking Flan, so it works inside anyone's claim. `config/worldedit/worldedit.properties` sets `use-in-creative` to `false`, which leaves it to the world's [operators](launcher.md#operators).

In a claim made before these limits:

- Flying and freedom from hunger stop when the world next starts. `/flan permission` still answers "now set to true" for them, but nothing changes.
- A saved potion effect keeps working. To remove it, an operator stands in the claim, runs `/flan bypass` and then `/flan menu`, and picks **Edit Potioneffects**. They turn on **Remove Mode**, click the effect, and run `/flan bypass` again to end the bypass.
- The owner can instead run `/flan delete` there and claim the land again. That loses the people they trusted, any sub-claims and the claim's other settings. Players who are standing there keep getting the effect until they walk out.

An effect a player already has wears off by itself, normally within 20 seconds.

From version 1.12.9, Flan keeps copper golems from walking into a claim, or using a chest inside one, from outside it. This holds between two claims of the same player too. The claim's owner can allow it with the Copper Golem permission in the claim's menu.

On 2026-12-23, test servers built from this manifest let a player open and empty their own grave inside someone else's claim, and refused WorldEdit to a player in Creative who was not an operator. Another player could not open or break a grave after more than 15 minutes, inside the claim or outside it, also after a restart. On both loaders, a claim's owner could not make a visitor fly, stop their hunger or add an effect, and both ways to remove a saved effect worked. None of this has been tried on a live world yet.

## Undo one player's damage

Join `survival` or `creative` as an operator of that world. You must be in game to see the preview. On `adventure`, NeoForge cannot run Ledger, so use a [whole-world restore](crafty.md#recover-from-an-archive).

1. Stand by the damage. Run `/ledger inspect` and left-click a block or right-click a face to see its history. Finish with `/ledger inspect off`.
2. Search nearby with `/ledger search after:1h range:10`. This covers the last hour within 10 blocks of you. Check the source, action and time. TNT or lava can appear as `@tnt` or `@lava` instead of a player.
3. For blocks a player broke, replace `<player>` with the name in the results. Run `/ledger preview rollback source:<player> after:1h range:10 action:block-break`. For other damage, match the source and action in the results. Keep the time and range small, especially for a shared source like `@tnt` that can include other explosions.
4. Check the build and the work around it. If anything else would change, run `/ledger preview cancel` and narrow the search. If the preview fixes only the damage, run `/ledger preview apply`. Check that the missing blocks are back and nearby work is untouched.

Ledger can undo only changes it logged since it first ran on that world. It purges entries older than 30 days. It never logs WorldEdit's changes, so the operator who made one takes it back with `//undo` before leaving the world. When FallingTree fells a tree, Ledger logs only the block the player broke, so a rollback puts back that one log.

The record of who placed or broke each block is player data. Keep it on the host and in the world's archives. Each archive includes the world folder's `ledger.sqlite`, so older archives can still hold entries that Ledger has purged. Switching Ledger off removes both jars at the next start and keeps the database and `config/ledger.toml`.

No Ledger rollback has been run on a live world yet.

## Count hand placements in Creative

Leave **Ledger** on for Creative. After the updated Launcher has run one normal Creative stop, choose **Blocks placed** in Minecraft Admin. Confirm only when ready to replace the current goal. That first reading sets the starting point. Players earn one point for each block they place by hand after the starting stop. Progress updates when Creative stops again. Commands, automated changes, water, lava and fire earn nothing. Breaking a block later leaves the point in place.

The adapter stores the highest processed action ID and counts in `family-placements.json` next to the managed level’s `ledger.sqlite`. A backup or restore keeps them together. Ledger’s automatic purge removes old rows and preserves the action sequence. Starting with no checkpoint or with a sequence below the saved ID starts a new generation. Earlier goals cannot compare placement counts across that change. See [ADR 0013](../adr/0013-creative-hand-placements-from-ledger.md).

If a placement goal reports `502`, look for `warning: no placement checkpoint kept for this stop` in the drain output. Check that the pinned Ledger jar is enabled and the level database and its write-ahead log together fit in 512 MiB. A missing or invalid reading leaves the five ordinary counters and archive process intact. Preserve any damaged checkpoint for recovery. Removing it would force a new generation and require a new placement goal.

## Mod profiles

A [mod profile](cloud-controls.md#save-and-reapply-a-worlds-mod-settings) saves the switches that the Launcher would use at one world's next start, including settings that match the defaults. It contains no jars, world data, or mod configuration files.

The JSON file has `schema_version` 1, a `world` ID, and a nonempty `mods` object keyed by mod ID. Each entry has a boolean `enabled` and the catalog `version` when available. A saved version must match the Launcher's version exactly. A profile cannot change a pin.

Preview and apply reject the whole profile if the world differs, a listed mod is missing, or a saved version no longer matches. Mods added since the save keep their current settings. If the catalog changed, save the current settings to a **different file**, transfer the switches you still want to that file, and preview it.

## Change a server property

Edit `base.server_properties` in [`server.json`](../../runtime/crafty/server.json) for a shared setting, or the world's `server_properties` for an override. Stop all worlds before [Deploy](cloud-controls.md#deploys). The adapter applies the settings before Crafty starts the game, including the first start after a restore. Asking to start a running game leaves it alone.

The next start overwrites manual edits to managed settings. Other keys, comments and blank lines stay in place. Removing a key from both the base and the world stops managing it and leaves its last value in the file. A missing file starts with just the managed settings. If the file cannot be read safely or the update would take it over 1 MiB, the start fails without replacing it.

When the adapter updates the file, the host command `minecraft-instance start` returns the key names in `changed_properties`, without values. To verify a change such as `view-distance`, start the world through the Launcher and [open a Session Manager shell](crafty.md#open-a-shell-on-the-host). Check just that key in the world's `server.properties` under `/srv/minecraft/crafty/servers/<server-folder>/`.

## Check a Minecraft update

Every Monday at 15:17 UTC, [Pins](https://github.com/CraigDevJohnson/minecraft/actions/workflows/pins.yml) verifies every download and reports readiness for Mojang's latest Java Edition release. To check another release, choose **Run workflow**, set `readiness` to a version such as `26.4`, and leave `modrinth_version` blank. Use `latest` for the weekly report. Leave both inputs blank for the usual SHA-256 check.

To run the report locally, use `python3 scripts/check_pins.py --readiness 26.4`. Omit `26.4` to check the latest release. Neither the workflow nor the command edits the manifest.

The summary lists the pinned Geyser build and the game versions [GeyserMC supports](https://geysermc.org/wiki/geyser/supported-versions/). The table shows each pin once per loader, with unknown results and blockers first. Check **required** rows first. A missing Floodgate build blocks Bedrock on that loader. For a **catalog** mod, check the world's switches and dependencies before deciding whether it can stay off.

| Status | What to do |
| --- | --- |
| blocking | Modrinth returned no match for that file, loader, and release. Check the requested version and the mod page before ruling out an upgrade. |
| check upstream | Check the publisher's releases directly, including the NeoForge installer for the new Java version. |
| available | Review the newest match. Pins labels alpha and beta builds. Use the Modrinth ID in a separate run to get the file URL and checksum. |
| unknown | Check the reported download or upstream error and rerun Pins. |

Missing builds alone leave the run green. Pins fails on a bad download, an inconclusive check, or new Bedrock or Java support beyond the pinned Geyser build. A newer build with unchanged support is informational.

When changing Geyser, record the build and supported versions in [client compatibility readiness](client-compatibility-readiness.md). Update the matching constants in [check_pins.py](../../scripts/check_pins.py) in the same PR. GeyserMC's support page describes current releases and does not preserve the old build's coverage.

## Keep a rollback point before a loader upgrade

A new loader can upgrade the world in place on its first start. Once the Launcher with this feature is deployed, the adapter keeps a separate copy of the archive that matches the stopped world. You no longer need to record the key by hand.

1. Stop each world and wait for `stopped` before deploying the new pins. A mod change alone does not create a rollback point.
2. Start each affected world with **Server control**. Before replacing a loader jar, the adapter copies the archive and its checksum to `instances/<world>/crafty/keep/` in S3. If the copy fails, resolve the error and retry the start. The old loader stays in place.
3. Check the start log for `kept_archive`. If the host result is still pending, run **Server control** with `status` for the same world. In S3, confirm that the archive and its `.sha256` file are both under that world's `keep/` prefix.
4. If the first start times out after installing the loader, a retry uses the new jar and prints no new key. Check `keep/` for the pair with the timestamp of the stop or restore before the upgrade. Run the [world checks](#the-proof-run-for-a-world) before releasing the copy.

**To roll back**, stop the worlds and deploy the previous compatible pins with a Launcher that supports kept archives. [Restore the affected world](crafty.md#recover-from-an-archive) through **Server control**. Pass the name with its prefix, for example `keep/20261213T110000Z.tar.gz`. Dropping `keep/` selects the ordinary archive, which may have expired. The hub's Backups panel lists ordinary archives only.

**To release a copy**, first confirm that the upgraded world works and has a new verified stop archive. Sign in to the workloads account as **WorkloadsAdmin**. In the S3 console, open the backup bucket and check the world and timestamp under `instances/<world>/crafty/keep/`. Select just the matching archive and its `.sha256` file, then choose **Delete**. Leave the regular archives and older object versions alone. Until release, the pair adds storage and stays outside [automatic pruning](../adr/0004-crafty-multiverse-rebuild.md#pre-upgrade-archives).

## Add a mod

A mod is added by pull request. Nothing reaches a world that is not pinned here.

1. **Check that it fits.** It must be a Fabric mod (for `survival` and `creative`) or a NeoForge mod (for `adventure`) for the pinned Minecraft version, and it must run on the server alone. A mod that adds blocks, items or creatures needs the same mod in each player's Minecraft, which a Bedrock player cannot install: pin one only for a world meant for Java players who have it. Read what its project says about Geyser and Floodgate, and which other mods it requires: each of those is pinned too.
2. **Find the pin.** Use the exact release file's HTTPS URL, with no query string and no `latest` in the path, on one of the download hosts the adapter allows: `github.com`, `cdn.modrinth.com`, `download.geysermc.org`, `meta.fabricmc.net` or `maven.neoforged.net`. For a mod Modrinth hosts, run the **Pins** workflow by hand with `modrinth_version` set to the version's eight-character id. It prints the file's URL, its name and the SHA-256 of the file as downloaded, after checking the download against the SHA-512 Modrinth publishes. For a GitHub release, download the jar once and take its SHA-256 (`sha256sum <file>`).
3. **Add it to `mods`** in `server.json` under a new id, with its `name`, `version`, `loaders` (`fabric`, `neoforge` or both), `path` (`mods/<file>.jar`), `url`, `sha256`, and a one-sentence `summary` of what the mod does, which the mods page shows. If Modrinth lists a required dependency other than Fabric API, add that library to the catalog too and name it in the mod's `needs`.
4. **List it under the worlds that may run it**, in each world's `mods`, with `true` to have it on by default or `false` to leave it for a Member to switch on.
5. **Give it managed files only if it needs them.** Set `format` to `canonical-json-v1` for JSON (also valid YAML), `properties-v1` for Java properties (`key=value`) or `toml-v1` for TOML. For TOML, give `content` one or more nonempty tables of 64-bit integers or booleans. Table names and keys use only `A-Z`, `a-z`, `0-9`, `_` and `-`. The adapter sorts tables and keys and writes `[table]` and `key = value` lines with a final newline. Pin the SHA-256 of the rendered bytes. The adapter refuses a manifest whose checksum does not match.
6. **Change the `revision`** string, run `.tools/bin/task check`, and open the pull request. `task check` is offline and can only tell that a pin is well formed. The Pins workflow runs on the pull request, downloads every pinned file and fails on a SHA-256 that does not match. Do not merge with it red.
7. **Deploy** after the merge, with every world stopped ([cloud controls](cloud-controls.md#deploys)). The plan shows the Launcher functions' new package and nothing about a host. The mod reaches each world that lists it at that world's next start.

Updating a mod is the same edit to its `version`, `path`, `url` and `sha256`. The old jar goes at the next start because it is no longer wanted. Removing a mod from the catalog, or from a world's `mods`, removes its jar the same way and leaves its data folder until someone deletes it in a [shell on the host](crafty.md#open-a-shell-on-the-host).

## Add a world

1. **Add it to `worlds`** in `server.json`: an `id`, a `name`, its `loader`, its `server_properties` and its `mods`. Put it where it should appear on the page. The first entry is the default world, so add a new one after it unless the default should change.
2. **List Flan for it**, if it should have land claims: `flan` for a Fabric world, `flan-neoforge` for a NeoForge one.
3. **Add the id to the two workflow choices**, which GitHub needs written out: the `world` input of `.github/workflows/server-control.yml` and of `.github/workflows/minecraft-health.yml`.
4. **Run `.tools/bin/task check`.** Several tests name the worlds on purpose (the mocked plan in `infra/tests/infrastructure.tftest.hcl`, `tests/test_minecraft_crafty.py`, `lambda/launcher/worlds_test.go`); update them to the new list.
5. **Create the world's DNS record** before its first start: an A record named `<id>.<the public hostname>`, DNS only, TTL 60, on `192.0.2.1` ([below](#the-first-deploy)).
6. **Deploy** with every world stopped. Expect creates only for the new world: its host, its two state parameters and its idle-stop target. The Launcher and idle-stop functions and their policies change in place, and so does the host role's backup policy, which gains the world's prefix. Any replacement or destroy is a stop condition.
7. **Run the [proof run](#the-proof-run-for-a-world)** for the new world.

The private deployment inputs do not change: nothing names a world there. The allowlist of record already covers the new world.

Removing a world is the reverse edit. The next plan destroys that world's host, root disk and parameters, so it needs Craig's explicit approval of those destroys. The world's archives stay in S3 under `instances/<id>/crafty/`.

## The first Deploy

This is the Deploy that brings the world hosts. It is done once. Its steps still name the family host and the inputs it used, which the [retirement](#the-family-hosts-retirement) removes from the configuration.

**Before the plan**

1. **Stop the family server** with the current Launcher (the Server control workflow's `stop`), and wait for `stopped`. After this Deploy the Launcher no longer reaches the family host, so this is the last stop that archives it from the cloud. The family host then stays stopped.
2. **Create three DNS records** in the Cloudflare zone, one per world: type A, named `survival.<the public hostname>`, `creative.<the public hostname>` and `adventure.<the public hostname>`, **DNS only** (not proxied), TTL 60, pointing at `192.0.2.1`. The Launcher only ever updates an existing record and never creates one. A world started without its record still starts its game, but the run fails, the alarm emails you, and the page shows no address. The Launcher's existing Cloudflare token must be able to edit records in that zone; that has not been checked for the new names.
3. **Change nothing in the private inputs.** Every variable keeps the value it has. `instance_ids = ["family"]` stays, and `launcher.server_name` is still accepted and no longer used. No IAM step is needed by hand: the committed role and boundary examples already scope hosts by the `Project` tag and parameters by the resource prefix, and the live policies were applied from them.
4. **Check the account's on-demand vCPU quota** covers three more `m7g.large` hosts launching at once (six vCPUs). They power themselves off within minutes, but they all launch in the one apply.

**Read the plan**

Run the Deploy workflow with `mode` set to `plan` and read its summary. With the launcher on two sites and the idle stop on, expect:

- **Added:** three `aws_instance.world` hosts, three `world_launcher_state` and three `world_idle_stop_state` parameters, `launcher_mods`, `launcher_allowlist`, and the idle-stop targets for `creative` and `adventure`. That is 13 to add.
- **Changed in place:** each Launcher function and its role policy, the idle-stop function, its role policy, its schedule rule and alarm (descriptions), the host role's backup policy (it gains the worlds' prefixes), and the idle-stop target that moves to `survival` and gains its input.
- **Destroyed: nothing.** `0 to destroy` is the rule.

Stop and report if the plan has any line for the family host (`aws_instance.host`), its data disk or attachment, a bucket or the network, or any replacement. The move of the one schedule target has only been planned against mocks; if the real plan shows that target replaced instead of updated, stop and read it before going on.

**Apply and check**

1. Start the workflow again with `mode` set to `apply` and that plan's digest, and approve it.
2. Each new host boots once, sets itself up and powers off. A few minutes after the apply, the Server control workflow's `status` with `world` left at `none` should list all three worlds as `stopped`. A first boot whose set-up failed powers off as well, so `stopped` does not prove the set-up. The next boot, which is the world's first start, tries it again while the adapter waits up to ten minutes for it. If it fails again the host powers itself off and the start reads `failed`; if it is only slow, the start fails with "the host's setup did not finish" and the next Start carries on. The script's output is in `/var/log/cloud-init-output.log` on the host, and a host that powered off can be read from the EC2 console's system log for the instance.
3. **Add the players again.** The worlds are fresh and the allowlist of record starts empty, so run the Server control workflow's `allowlist-add` once for each family player ([allowlist](allowlist.md)). It works with every world stopped, and one change covers all three worlds.
4. Run the proof run for each world, the same day.

The existing `/minecraft` page keeps working before the-lobby shows a card per world: a request that names no world means the first world, so its Start starts the new `survival` and shows `survival.<the public hostname>`.

## The proof run for a world

Run it once for each world after the first Deploy, and again for a new world. Use the Server control workflow with `world` set to the world.

1. **Start it.** A first start boots the host, pulls Crafty's image, downloads the jars, creates the server and, when S3 holds an archive for the world, restores the newest. That can take longer than the Launcher's 15-minute start deadline, and the run then ends red on `failed`. Run `start` again: it carries on where the first stopped. Expect `ready`.
2. **Check the address.** `status` shows the world `ready` with `<world>.<the public hostname>` for Java and for Bedrock on port 19132.
3. **Run the [Minecraft health](unattended-health.md) workflow** with the same world. Expect `healthy`, with `dns_matches_host`, `java_status_ok`, `bedrock_discovery_ok` and `nethernet_signaling_ok` all true.
4. **Join.** A Java client and a Bedrock client join the address, and an account that is not on the allowlist is refused. The Bedrock player should be one added while the world was stopped: that proves Floodgate admits a player from the entry the start wrote, which no test can show. A Bedrock client accepts the trust prompt once for each world.
5. **Check the world is the right one.** Players are in the world's game mode. In a [shell on the host](crafty.md#open-a-shell-on-the-host), `sudo ls /srv/minecraft/crafty/servers/*/mods` lists Geyser, Floodgate, the loader's own jars, and the mods that are on for the world with the libraries they need, and no other, and the top of the server's log (`logs/latest.log` beside `mods`) names each as loaded.
6. **Stop it** with nobody playing. Expect `stopped`, an archive and its `.sha256` under `instances/<world>/crafty/` in the backup bucket, and the hostname back on `192.0.2.1`.
7. **Start it again.** What was built in step 4 is still there.
8. **Switch a mod** off with `mod-off`, stop and start the world, and check in `mods` that it is gone; then switch it back on the same way.
9. **Leave it empty** for the idle time once, and see the idle stop take it to `stopped` with a new archive.

Restoring an older archive by hand needs a world host that has finished its first start; on a rebuilt host, start the world once (it restores the newest archive), stop it, then restore. The restore on a rebuilt host is proven the first time a Deploy replaces the world hosts, which any change to the first-boot script or to `world_host_generation` causes: after that apply, start the world and check that it is the world from its last stop, not a fresh one.

## Restore drill results

Record each [live restore drill](crafty.md#restore-drill) here. Use the UTC archive name from the Server control summary and elapsed times in seconds. Link the run and note any failure. Leave unmeasured times blank. Keep earlier results when adding a run after a loader change.

| World | Date (UTC) | Archive | Restore to ready | Ready to stopped | Total | Result and run |
| --- | --- | --- | ---: | ---: | ---: | --- |
| `survival` | 2026-12-24 | `20261224T211247Z.tar.gz` | 42 | 52 | 94 | Passed: [run](https://github.com/CraigDevJohnson/minecraft/actions/runs/51678725930) |
| `creative` | 2026-12-24 | `20261224T211247Z.tar.gz` | | | | Failed: the world read `failed` 22 seconds after the restore request. [Run](https://github.com/CraigDevJohnson/minecraft/actions/runs/51679143057). Drill again once the Launcher's reason is read |
| `adventure` | | | | | | Pending |

## The move from Paper

The worlds ran Paper until [ADR 0010](../adr/0010-fabric-and-neoforge-worlds.md). The move needs one Deploy, with every world stopped, and then one start of each world. Its plan shows the Launcher functions' new package and nothing about a host.

1. **The last stop on Paper is the way back.** Each world's newest archive holds it as Paper left it. For future upgrades, follow [the rollback procedure](#keep-a-rollback-point-before-a-loader-upgrade).
2. **Start each world.** The adapter adds the loader's jars and mods, changes Crafty's launch command to the loader's jar, and moves the five files Paper keeps with the overworld (the seed, game rules, weather, scheduled events and wandering trader) to the world's data folder. The rest of the world, player data and everything of Paper's stay in place. The first launch downloads Minecraft's server and the loader's libraries, and on `adventure` runs NeoForge's installer, so it takes a few minutes longer. If it passes the start deadline, run `start` again.
3. **Run the [proof run](#the-proof-run-for-a-world)** for each world: the health workflow, a Java and a Bedrock join, a stop and a start. A Bedrock device asks once more whether to trust each world, because Geyser keeps a new NetherNet identity under its loader's folder.
4. **Check the world is the one from before**: what was built is still there, in the Nether and the End as well as the Overworld, and newly explored land joins the old without a seam.
5. **Claims start empty.** GriefPrevention's claims do not carry over to Flan, which claims with a golden hoe; players claim again.

To go back, revert the pull request, Deploy, and [restore](crafty.md#recover-from-an-archive) each world's archive from step 1.

## The family host's retirement

The family host of [ADR 0004](../adr/0004-crafty-multiverse-rebuild.md) stayed declared and stopped after the world hosts were built. The retirement pull request (refs #88) removes it from the configuration, and the Deploy below retires it in AWS; until that Deploy and the A record's deletion are done, the host, its data disk and its record still exist. The pull request removed:

- from `infra`: `aws_instance.host`, its data disk `aws_ebs_volume.data` with the disk's `prevent_destroy`, `aws_volume_attachment.data`, the `moved` blocks and the local that named them, and the two old state parameters `aws_ssm_parameter.launcher_state` (`/<prefix>/launcher/state`) and `aws_ssm_parameter.idle_stop_state` (`/<prefix>/idle-stop/state`);
- the inputs only that host used: `data_filesystem_uuid`, `data_volume_size_gib`, `instance_ids` and `launcher.server_name`, and the `deployment` output's `host_id`, `data_volume_id`, `data_volume_size_gib`, `data_filesystem_uuid` and `instances` (its `schema_version` is now 3);
- the family prefix, `instances/family/`, from the host role's backup policy, which now names only the worlds' prefixes;
- the family bootstrap (`scripts/host-bootstrap.sh.tftpl`, `scripts/minecraft_storage.py`), the by-hand tooling that only served it (`scripts/install_crafty.sh`, `scripts/minecraft_host.py`), their tests, and the host commands and data disk capacity runbooks with the disk set-up in [infrastructure](infrastructure.md).

The backup bucket and every object in it stay, including the family server's archives under `instances/family/crafty/`; no world host restores them, and the bucket's lifecycle is unchanged. The world hosts keep the AMI lookup, the host role and instance profile, the security group and the network they always shared.

The private deployment inputs may still set the removed variables. OpenTofu 1.12 warns about a value for an undeclared variable in a `-var-file` and goes on, and drops `server_name` from `launcher` without a word, so the Deploy works with them in place. Remove them from `deployment.tfvars` in the state bucket when it is next edited ([the private inputs](cloud-controls.md#the-private-inputs)).

**Before the plan**

1. **Confirm the family host is stopped.** In EC2, Instances, the family host, named `<resource_prefix>-host`, must read `stopped`; if it does not, stop it from the console and wait. The plan destroys `aws_volume_attachment.data` first, and a running host with the disk mounted at `/srv/minecraft` would keep the detach busy until the provider times out, leaving the apply half done.
2. **Confirm the recoverable copy.** The newest object under `instances/family/crafty/` in the backup bucket, `<UTC time>.tar.gz`, must date from the family host's last stop, the stop at step 1 of [the first Deploy](#the-first-deploy). That archive is the independent recoverable copy of the family server; nothing else on the data disk is wanted, and the disk is destroyed with no other copy.

**The Deploy for it**, run with every world and the family host stopped, is the [explicit destructive workflow](infrastructure.md#normal-replacement-and-explicit-destructive-workflow): Craig approves these exact destroys. Its plan must show:

- **Destroyed, exactly five:** `aws_instance.host`, `aws_ebs_volume.data`, `aws_volume_attachment.data`, `aws_ssm_parameter.launcher_state[0]` and `aws_ssm_parameter.idle_stop_state[0]`.
- **0 to add.**
- **Changed in place only:** the host role's backup policy (`aws_iam_role_policy.backups`), and the Launcher and idle-stop functions where their packages changed.
- **No line for any `aws_instance.world`,** nor for the bucket, its objects or the network.

Anything else, any replacement in particular, is a stop condition. So is an apply whose destroy of `aws_volume_attachment.data` is still running after five minutes: the family host is not stopped, so stop it from the console and run the Deploy again, which plans the destroys still left.

After that Deploy, Craig deletes the old A record in Cloudflare, the public hostname's own. The three world records, `survival.`, `creative.` and `adventure.<the public hostname>`, stay.
