# ADR 0004: Rebuild on Crafty Controller and Multiverse

Status: Accepted direction, 2026-10-10. Supersedes ADR 0001's Compose runtime and independent-instance layout, and ADR 0003's host sessions. Live since 2026-10-10 (#53, #55). See the [Crafty runbook](../operations/crafty.md). Amended 2026-10-27: #70 retired the S3-only, on-demand and Compose code and runbooks. Partly superseded by [ADR 0009](0009-one-host-per-world.md) on 2026-11-10 for the Multiverse worlds and, for the world hosts, the retained data disk. Amended 2026-11-11: the retirement pull request (refs #88) removed the family host this ADR built, its data disk and its by-hand tooling from the configuration, and the Deploy in the [worlds runbook](../operations/worlds.md#the-family-hosts-retirement) retires them; its archives stay under `instances/family/crafty/`. [Amended for weekly recovery points](#weekly-recovery-points) on 2026-12-13 (#124).

On October 10, 2026, Craig chose to rebuild around Crafty Controller and Multiverse instead of keeping the Compose stack with independent `survival` and `creative` instances. He also chose to keep the world on a disk while the server is off, rather than only in S3, and said the existing worlds were test worlds that do not need to be kept. See the [finalized build plan](../superpowers/plans/2026-10-10-finalized-build-plan.md).

## Decision

- **Runtime manager:** Crafty Controller 4 runs in Docker on the host, pinned by image digest, with its configuration, database, servers and backups on the retained data disk. Crafty is the only process manager for the Minecraft server; nothing else starts or stops the Java process.
- **Server:** one Paper server managed by Crafty, with Geyser and Floodgate for Bedrock players and the Multiverse plugins (Core, Inventories, Portals, NetherPortals) for worlds. Every plugin is pinned by version and SHA-256, as today.
- **Worlds:** fresh worlds, not migrated. `survival` is the default world with its Nether and End, and `creative` is a creative-mode world with its own inventory group. Players travel by portal from spawn. An adventure or lobby world can be added later through Multiverse without new ports or infrastructure.
- **Ports:** one address for everyone. Java on TCP 25565 and Bedrock on UDP 19132, plus NetherNet's signaling on TCP 19132 and WebRTC on UDP 19133 since #26 ([ADR 0008](0008-the-adapter-applies-the-pinned-server-content.md)). The `creative` ports 25566 and 19134 are removed.
- **Lifecycle adapter:** `scripts/minecraft_crafty.py` is installed as the host's `minecraft-instance` command and answers the same `start`, `host-drain` and `host-status` requests through Crafty's loopback API, so the workstation `minecraft_host.py` and the idle-stop Lambda need no changes.
- **Admin access:** the Crafty web UI (HTTPS 8443) is not exposed publicly. Craig reaches it through an SSM port-forwarding session from his workstation. Public access for the craigdevjohnson.com dashboard is a separate later decision. (Replaced 2026-10-17 by [ADR 0006](0006-cloud-controls.md), amended: no port is forwarded, and console commands go through Crafty's loopback API from a Session Manager shell opened in the AWS console.)
- **Backups:** every stop asks Crafty to stop the server, then archives the stopped server folder to the existing versioned S3 bucket with the host role, verifies the stored size and SHA-256, and keeps the newest 14 archives plus [weekly recovery points](#weekly-recovery-points). EC2 is stopped only after that succeeds. Crafty's own scheduled backups can be added in its UI for mid-session snapshots on the data disk.
- **Retained infrastructure:** network, security group, host role, S3 bucket, budget, state backend and the Cloudflare hostname stay. By default the host and its data disk are kept and the host is simply stopped between sessions (`lifecycle_mode="retained-host"`, `data_ownership="retained"`); Craig confirmed this on 2026-10-10 over recreating the host on every start.

## Consequences

- The S3-only and on-demand host-recreation controllers, recovery receipts, provenance checks and the Compose instance controller are retired once the Crafty host works. #24 closes as superseded, and ADR 0003's session lifecycle no longer applies.
- The stalled S3-only restore host and its blank 4 GiB disk are removed through a reviewed apply. The Oct 5 test-world backups are no longer needed.
- Multiverse worlds share one Paper process, so a restart or a bad plugin affects every world. That is acceptable for one family server and is the trade-off Craig chose.
- Client-required Java mods and native Bedrock add-ons remain incompatible, as before. Each new plugin is checked for Geyser compatibility before it is added.
- #26 (NetherNet) and #27 (Java 26.3) carry over unchanged: they change the pinned Paper and Geyser versions inside the Crafty server instead of the Compose manifest.
- The idle-stop Lambda (PR #18) becomes usable again with a retained host, after its drain call is pointed at Crafty instead of the retired instance controller.

## Weekly recovery points

Fourteen stops in one busy day can push every earlier session out of the restore list. To preserve a way back to a previous weekend, a successful stop keeps two sets of recovery points for the world that stopped.

- Keep the newest 14 archives with a matching `.sha256` file.
- For each of the four most recent completed weeks, keep the newest such archive from that week. Weeks start on Monday at 00:00 UTC. Skip the current week and leave empty weeks empty.

An archive in both sets counts once. The policy retains at most 18 ordinary pairs per world. [Pre-upgrade copies](#pre-upgrade-archives) are separate. A replacement host still restores the newest ordinary pair. The [Launcher deploy](0007-the-launcher-carries-the-host-adapter.md) delivers this change to the hosts.

Pruning removes older archives and their checksums outside these sets. An incomplete upload never counts toward either set. The existing cleanup rule leaves it alone until it falls behind the 14 most recent pairs. If cleanup fails, the next successful backup runs pruning again. Until then the listing can contain more than 18 archives.

### Storage estimate

Each world can retain up to four extra compressed archives. Overlap reduces the cost to zero when the latest 14 already cover all four weeks. At the [S3 Standard price in Oregon](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonS3/current/us-west-2/index.json) of $0.023 per GB-month for the first 50 TB, four extra archives cost the following amounts for a full month.

| One archive | Extra per world | Per world per month | Three worlds per month |
| --- | --- | --- | --- |
| 0.5 GB | 2 GB | $0.05 | $0.14 |
| 1 GB | 4 GB | $0.09 | $0.28 |
| 2 GB | 8 GB | $0.18 | $0.55 |
| 5 GB | 20 GB | $0.46 | $1.38 |

These examples use assumed sizes. The [Launcher archive listing](../operations/launcher.md#archives) reports actual sizes in bytes. The estimate covers current archive data only. It excludes checksum files, requests and noncurrent versions. The bucket still expires noncurrent versions after 14 days.

## Pre-upgrade archives

A loader change can make a world unreadable by the previous version. Weekly retention cannot guarantee that the last archive before that change survives. Before replacing a loader jar, the adapter uses the verified archive recorded for the unchanged server folder. This is usually the latest stop. After a manual restore it can be an earlier archive.

The adapter copies the archive and checksum within S3 to `instances/<world>/crafty/keep/` under the same filenames. A copy failure blocks the upgrade. Pruning and automatic recovery consider only top-level archives. A host that finds only kept objects refuses to start a fresh world. An explicit restore still checks the SHA-256 before swapping folders.

Each extra pair incurs copy requests and storage until someone [releases it](../operations/worlds.md#keep-a-rollback-point-before-a-loader-upgrade). A Member with Minecraft Admin or an operator asks the Launcher, which requires a newer complete archive first ([ADR 0011](0011-minecraft-admin-keeps-players-and-archives.md#amendment-for-releases-2026-12-27)). The maintainer can also delete the pair in the S3 console. The bucket's existing noncurrent version policy still applies after deletion.
