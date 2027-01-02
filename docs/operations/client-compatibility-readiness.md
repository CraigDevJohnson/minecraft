# Client compatibility readiness

The initial research checked `main@62da016`. Upstream release gates were rechecked on October 3, 2026 at 18:21 UTC against the official sources below. This is a dated research snapshot. Recheck upstream metadata before changing the manifest.

Later on October 3, Craig reported four simultaneous joins using Java on a Mac, Bedrock on an iPhone, and two iPads. He accepted iPad play and resolved the outstanding console and family-member testing requirements by owner acceptance. PlayStation and Switch remain untested, with BedrockConnect not configured. The [device runbook](family-device-validation.md) records that acceptance separately from performed tests. No further household testing blocks the current milestone or these issues; upstream releases, server-side protocol checks, deployment and recovery retain their own criteria.

## January 2, 2027: Geyser build 1363 for Java 26.4.1

The [manifest](../../runtime/crafty/server.json) moves all three worlds to Minecraft 26.4.1 and pins [Geyser 2.13.0 build 1363](https://download.geysermc.org/v2/projects/geyser/versions/2.13.0/builds/1363), commit [`df81d40`](https://github.com/GeyserMC/Geyser/commit/df81d40706adbce1b931942e1689ae3785a3be9b). It was the newest 2.13.0 build on January 2. Like build 1352, it was unpromoted. [GeyserMC lists support for Bedrock 26.40 through 26.71 and Java 26.4.1](https://geysermc.org/wiki/geyser/supported-versions/). Both downloaded jars matched GeyserMC's SHA-256 values.

| Loader | SHA-256 |
| --- | --- |
| Fabric | `85e2a3c5f85d97a8a63ea4fa3befeca117eb5d99ff370abc72095dadffda1d52` |
| NeoForge | `6e221a0a0838455c93a886e7a9d462b40fe3ce2c2b43b46927572d2212a689ec` |

Build 1353 added Java 26.4. Later builds change shift-clicking a recipe in 1357, fix item stacking in 1358 and fix dust and enchantment particles in 1360. Builds 1358 and 1359 crashed a NeoForge 26.4.1 server when the first Java player joined. [Geyser PR #7082](https://github.com/GeyserMC/Geyser/pull/7082) fixed that in build 1361. [Bedrock 26.70 and 26.71 still share protocol 2259](https://github.com/GeyserMC/Geyser/blob/df81d40706adbce1b931942e1689ae3785a3be9b/core/src/main/java/org/geysermc/geyser/network/bedrock/GameProtocol.java#L90), and both loaders keep [configuration version 12](https://github.com/GeyserMC/Geyser/blob/df81d40706adbce1b931942e1689ae3785a3be9b/core/src/main/java/org/geysermc/geyser/Constants.java#L47) with `transport: both`.

The other loader pins move with Geyser:

| Loader | Pins |
| --- | --- |
| Fabric | Fabric Loader 0.20.1 for 26.4.1, Fabric API 0.170.1 and Floodgate 2.2.8-b72 |
| NeoForge | NeoForge 26.4.1.13-beta, ServerStarterJar 0.1.35 (unchanged) and Floodgate 2.2.8-b72 |

What changes for the worlds and players:

- **Java players need 26.4.1.** Once a world has started on the new pins, a 26.3 installation can no longer join it. Tablets need no change.
- **Sit is gone.** Sit 2.0.0 stops a 26.4.1 server before the world loads, and it has no newer build. Craig decided on December 27 to remove it. Each world's next start removes the jar.
- **`adventure` runs a NeoForge beta.** All 48 NeoForge builds for 26.4.x on January 2 were betas.
- **WorldEdit is a beta.** 7.4.7-beta-01 is its only build for 26.4.1.

Flan 1.12.9 and Essential Commands 0.43.0 are tagged for `26.4`. The readiness report for 26.4.1 therefore lists them as blocking, although both are pinned.

On January 2, test servers in Docker ran all three worlds on 26.3 with the December 23 pins. A synthetic Java player made a land claim in each world, and a home, a grave and a Ledger record in `survival` and `creative`. The adapter then moved each stopped world to this manifest. It refused the loader change without an archive, copied the archive and its checksum to `keep/`, and removed Sit's jar. On 26.4.1 each world answered Java 26.4.1 with protocol 779, Bedrock 26.71 with protocol 2259 and NetherNet signaling, and `/geyser version` named build 1363. Two synthetic Java 26.4.1 players joined each world. The claim kept its corners and still refused a visitor, the home teleport worked, the grave held both item stacks, and the Ledger record was unchanged. A fresh NeoForge world with only Geyser and Floodgate accepted a synthetic Java login without the crash of builds 1358 and 1359.

The start logs show the same errors on 26.3 and 26.4.1: one Sleep function that fails to load, six Flan data files for mods the worlds do not run, and on NeoForge the `io.netty.channel.kqueue.Native` exception ("Only supported on OSX/BSD"). Three warnings are new on 26.4.1. Collective looks for a class of a mod the worlds do not run, Polymer reports one missing mixin target on the Fabric worlds, and NeoForge lists the mod versions that changed since the save.

No live world has run these builds, and no real Java or Bedrock client has joined them. The Deploy, the first starts and the joins are [#182](https://github.com/CraigDevJohnson/minecraft/issues/182).

After an approved Deploy with all worlds stopped, start `creative` first through Server control and check the start log for [`kept_archive`](worlds.md#keep-a-rollback-point-before-a-loader-upgrade). Confirm that Minecraft health reports `nethernet_signaling_ok: true`, then join from Java 26.4.1 and from a tablet. On the tablet, use a hoe on grass with nothing in the other hand. [The Geyser report on hoes and shovels](https://github.com/GeyserMC/Geyser/issues/7049) was still open on January 2.

**The way back to 26.3.** A world opened on 26.4.1 may not open on 26.3 again, so returning takes both the old pins and the kept archive. Geyser cannot go back alone, because build 1352 runs on Java 26.3 only. All three worlds share one set of pins, so they go back together.

1. Stop all worlds. Revert the pull request for #175, which puts back the pins and tests of [`9a12bb6`](https://github.com/CraigDevJohnson/minecraft/tree/9a12bb6e39fa06830a44947b4a18da144f2be42f). Merge the revert and run Deploy.
2. Do not start an upgraded world yet. [Restore](crafty.md#recover-from-an-archive) the archive its first 26.4.1 start kept, with the `keep/` prefix in the name. The restore also starts the world. Anything played there since the upgrade is not in that archive.
3. Repeat step 2 for each world that has started on 26.4.1. A world that has not needs no restore.
4. Java players join from a 26.3 installation again.

## December 23, 2026: Geyser build 1352 for Bedrock 26.71

On December 23 the [manifest](../../runtime/crafty/server.json) pinned [Geyser 2.12.2 build 1352](https://download.geysermc.org/v2/projects/geyser/versions/2.12.2/builds/1352), commit [`9cab184`](https://github.com/GeyserMC/Geyser/commit/9cab1846fea7f33236b5fc5a64bbf992c1f9fc6f). It was the newest 2.12.2 build on December 23. Like build 1335, it was unpromoted. [GeyserMC listed support for Bedrock 26.40 through 26.71 and Java 26.3](https://geysermc.org/wiki/geyser/supported-versions/). Both downloaded jars matched GeyserMC's SHA-256 values.

| Loader | SHA-256 |
| --- | --- |
| Fabric | `dca844d6b952c87908e8ec4bae87d85598cf17e831027a4fa3339f68ac1516de` |
| NeoForge | `1f9b9b4ee01930368af26642bcfbd74b218dec84a5362d04c8692a9071e968dd` |

Build 1340 added Bedrock 26.71. [It shares protocol 2259 with 26.70](https://github.com/GeyserMC/Geyser/blob/9cab1846fea7f33236b5fc5a64bbf992c1f9fc6f/core/src/main/java/org/geysermc/geyser/network/bedrock/GameProtocol.java#L90). Other changes since build 1335 update the WebRTC library in 1337, restore missing smithing and stonecutter recipes in 1344, aim item use at the clicked point in 1347, and add GeyserMC's new skin conversion service in 1352. That build starts with the old service and switches when GeyserMC turns the new one on, so skins can change without a Deploy. Builds 1339, 1346, 1350 and 1351 fix the position, color and style of floating text. Both loaders keep [configuration version 12](https://github.com/GeyserMC/Geyser/blob/9cab1846fea7f33236b5fc5a64bbf992c1f9fc6f/core/src/main/java/org/geysermc/geyser/Constants.java#L47) with `transport: both` and Floodgate 2.2.7-b69.

On December 23, test servers in Docker with this manifest answered Bedrock 26.71 with protocol 2259 on Fabric and NeoForge, and NetherNet signaling worked. No Bedrock client has joined this build.

Before the Deploy, use a hoe on grass from a tablet, with nothing in the other hand. Players claim land with a golden hoe, and [an open Geyser report](https://github.com/GeyserMC/Geyser/issues/7049) on build 1351 says hoes and shovels do nothing for players on Bedrock 26.71. After an approved Deploy with all worlds stopped, start `creative` through Server control and join it from a tablet. Record the client version and confirm that Minecraft health reports `nethernet_signaling_ok: true`. Then try the hoe again.

If something goes wrong, change Geyser alone, merge, and run Deploy with all worlds stopped:

| What goes wrong | What to do |
| --- | --- |
| A tablet cannot join | Return to build 1335, the last one a Bedrock player has joined here. Put back the Geyser values that `server.json`, `scripts/check_pins.py` and `tests/test_check_pins.py` had at [`26c3039`](https://github.com/CraigDevJohnson/minecraft/tree/26c3039cf700df6edee5af543164a5e77e7af8c2). |
| A hoe or shovel does nothing on a tablet | If it worked before the Deploy, return to build 1335 the same way. If it did not, going back will not help. |
| Java players see a Bedrock player's skin wrong | Return to build 1351. In `server.json`, change the build, URL and SHA-256 for both loaders. The values are `26ccd4741225eabf671b9b194eb5789d1723856e9cc43dd85a028fd2942f1af5` for Fabric and `616d023e99bef153025fb2ece310309cf239a68d0c403568132151d865f52a05` for NeoForge. Set `GEYSER_BUILD` in `scripts/check_pins.py` to 1351. |
| A tablet shows a Java player as the default Kai skin | Leave and rejoin on the tablet. [Geyser issue 7044](https://github.com/GeyserMC/Geyser/issues/7044) reports this on builds 1342 to 1345, and build 1351 has no fix for it. |

## December 14, 2026: Geyser build 1335 for Bedrock 26.70

On December 14 the [manifest](../../runtime/crafty/server.json) pinned [Geyser 2.12.2 build 1335](https://download.geysermc.org/v2/projects/geyser/versions/2.12.2/builds/1335), commit [`fcf0915`](https://github.com/GeyserMC/Geyser/commit/fcf0915c0d9322d71f2c2dcfab168366583132b0). It was the newest 2.12.2 build on December 14. Like build 1288, it was unpromoted. [GeyserMC lists support for Bedrock 26.40 through 26.70 and Java 26.3](https://geysermc.org/wiki/geyser/supported-versions/). Both downloaded jars matched GeyserMC's SHA-256 values.

| Loader | SHA-256 |
| --- | --- |
| Fabric | `23eea9341597ccef0bbc42cab93a263043225c0bb304322e9e1fafcbc0d128c5` |
| NeoForge | `3225b602141202632fa2c1d3e158e0b0cd21ac75192d021fa938b0f6f2debeab` |

Build 1326 added Bedrock 26.70. [The pinned build registers protocol 2259 for that client](https://github.com/GeyserMC/Geyser/blob/fcf0915c0d9322d71f2c2dcfab168366583132b0/core/src/main/java/org/geysermc/geyser/network/bedrock/GameProtocol.java#L86-L90). Other changes since build 1288 restore NetherNet batching in 1318, fix unresponsive trades on touchscreens in 1325, and correct hotbar swaps in 1333. Both loaders keep [configuration version 12](https://github.com/GeyserMC/Geyser/blob/fcf0915c0d9322d71f2c2dcfab168366583132b0/core/src/main/java/org/geysermc/geyser/Constants.java#L46) with `transport: both` and Floodgate 2.2.7-b69.

On December 14 a player on Bedrock 26.70 joined `survival` with this build, and Minecraft health reported `nethernet_signaling_ok: true` ([#132](https://github.com/CraigDevJohnson/minecraft/issues/132#issuecomment-7709904838)).

## November 5, 2026: Geyser build 1288 and Paper build 242

[Geyser 2.12.1 build 1288](https://download.geysermc.org/v2/projects/geyser/versions/2.12.1/builds/1288) (commit `50360e3`, SHA-256 `6c090fac496d8a8b9f51040eb39dc350a5f4e5384e9c76bc0efdd185ba1c9e67`, matched by the download) is the newest build on November 5. The builds since 1273 fix things Bedrock players meet on a 26.3 server: ghost blocks after a cancelled block break on 26.3 servers (1283), item cooldowns that never clear (1278), the ground state of moving entities for 26.40+ clients (1276) and a jukebox error (1275). Build 1288 accepted Bedrock 26.40 through 26.60. Build 1280 removed the RakNet-alone transport ([Geyser #6843](https://github.com/GeyserMC/Geyser/pull/6843)) and moved the configuration to version 12. Its migration folds `advanced.bedrock.use-haproxy-protocol` into the proxy list and rewrites `transport: raknet` to `nethernet`; the managed `config.yml` carries neither, so with `both` only its `config-version` changes. The adapter accepts version 12 for `both` and refuses RakNet alone there.

The [Minecraft health](https://github.com/CraigDevJohnson/minecraft/actions/runs/41188216657) run after the first Paper 26.3 start reported a Bedrock and NetherNet limit of 100 against Java's 10. Geyser lists its own `primary-motd`, `secondary-motd` and `max-players` (`Geyser`, `Another Geyser server.` and 100 by default) whenever its ping passthrough returns nothing from Paper, so from version 12 the managed configuration sets them to `Family Minecraft` and 10, the values in `server_properties`. When the passthrough works, Paper's own values still win. Both say 10, so the next health run should show a Bedrock limit of 10 instead of 100; it cannot tell which one answered.

[Paper 26.3 build 242](https://fill.papermc.io/v3/projects/paper/versions/26.3/builds/242) (`paper-26.3-242.jar`, SHA-256 `fc704a4510a2744bab90a6770336b202038e60333e37f24af8027ee948935d20`, matched by the download from `fill-data.papermc.io`) is the newest of the 68 `STABLE` 26.3 builds on November 5; 26.3 is still the newest Paper version. Builds 228 to 242 are fixes within 26.3, among them health capped at its base value on join (241, MC-17876). Floodgate 2.2.5 build 141 and Crafty 4.11.0 are still the newest. A new Paper build waits for an archive like any Paper change ([ADR 0008](../adr/0008-the-adapter-applies-the-pinned-server-content.md)); the server has been stopped since the archived stop of October 31, so the next start applies it.

## October 29, 2026: both gates met, Paper 26.3 pinned

An iPhone on Bedrock 26.60 joined `mc.craigdevjohnson.com:19132` on October 29, 2026, between the [Server control](https://github.com/CraigDevJohnson/minecraft/actions/runs/40830887556) start's `ready` at 06:44 UTC, the server's first start since Geyser 2.12.1 build 1273 was deployed, and the [Minecraft health](https://github.com/CraigDevJohnson/minecraft/actions/runs/40831180366) run at 06:45 UTC, which reported `nethernet_signaling_ok: true`, Bedrock and NetherNet protocol 2225 with one player, and Java 26.2 protocol 776 with that same player; Bedrock 26.60 only has NetherNet. That closed [#26](https://github.com/CraigDevJohnson/minecraft/issues/26#issuecomment-6489984664) at 06:48 UTC.

The [Paper build API](https://fill.papermc.io/v3/projects/paper/versions/26.3/builds) listed 139 builds for 26.3 on October 29, 53 of them `STABLE`, the first (175) from October 11 and the newest, [build 227](https://fill.papermc.io/v3/projects/paper/versions/26.3/builds/227) (`paper-26.3-227.jar`, SHA-256 `416b7d105b1d0192df4afa4b29d2800d9dbeda092a82fbc5b511248a54adde15`), from October 27 at 19:23 UTC; the download from `fill-data.papermc.io` matched that digest. Paper 26.3 needs Java 25, which the Crafty image already runs. Floodgate 2.2.5 build 141 is "Update to 26.3" and still the newest Floodgate; Geyser 2.12.1 speaks Java 26.3 to the server itself, and builds 1274 to 1276 that followed 1273 (a Standalone signaling fix, a jukebox fix and entity ground state for 26.40+ clients) are not needed for either issue. So [`runtime/crafty/server.json`](../../runtime/crafty/server.json) pins Paper 26.3 build 227 and no longer carries ViaVersion, as Craig decided on October 27 ([#27](https://github.com/CraigDevJohnson/minecraft/issues/27#issuecomment-6440377743)): native Java 26.3 instead of a translation layer, with nothing left to translate for Geyser. [What is pinned](crafty.md#what-is-pinned) records the recovery point and the rollback. The one-way world upgrade happens at the first start after the deploy, on the server itself; no copy of the world is upgraded elsewhere first, since nothing Minecraft runs on a workstation any more ([ADR 0006](../adr/0006-cloud-controls.md)) and the adapter refuses that start unless the folder matches its last archive ([ADR 0008](../adr/0008-the-adapter-applies-the-pinned-server-content.md)).

## October 27, 2026 recheck

Bedrock 26.60 removes RakNet, so a device that updates can join only over NetherNet (#71) and only through a Geyser that accepts protocol 2225. [Geyser 2.12.1 build 1273](https://download.geysermc.org/v2/projects/geyser/versions/2.12.1/builds/1273), commit [`a24ba9c`](https://github.com/GeyserMC/Geyser/commit/a24ba9c8f07b38be6455e5e86d187a2ef2ffa6a8), is the first release that does. Its [GameProtocol](https://github.com/GeyserMC/Geyser/blob/a24ba9c8f07b38be6455e5e86d187a2ef2ffa6a8/core/src/main/java/org/geysermc/geyser/network/bedrock/GameProtocol.java) registers Bedrock 26.40 through 26.60 (26.30 is dropped) and speaks Java 26.3 to the server; the pinned ViaVersion 5.12.0 carries `Protocol26_2To26_3`, so that connection reaches Paper 26.2. Its configuration is version 11. Migrations 9 and 10 are empty, and migration 11 only moves the `advertise-addresses` and `stun-discovery` keys, which the managed `config.yml` does not carry, so that file keeps `both`, built-in signaling on TCP `19132` and WebRTC on UDP `19133` with only its `config-version` changed. Geyser does not rewrite a file already at version 11, and the adapter accepts configuration versions 8 and 11. The default transport is now `nethernet`, so the family manifest sets `both` explicitly and the approved RakNet-alone configuration names `transport: raknet` from version 11; `-DgeyserAdvertiseAddresses` is still read. Since [Geyser #6817](https://github.com/GeyserMC/Geyser/pull/6817) (October 22) the Spigot jar also carries the Netty HTTP codec that built-in signaling needs, which the 2.11.3 jar expected the server to provide. [`runtime/crafty/server.json`](../../runtime/crafty/server.json) pins this build for #26. Floodgate 2.2.5 build 141 is still its latest build. Paper 26.3 was not rechecked, so #27's gates stand.

| Issue | Verified state | Next action and owner |
| --- | --- | --- |
| [#9](https://github.com/CraigDevJohnson/minecraft/issues/9) | Java Mac, Bedrock iPhone and two iPad joins reported. Craig accepts current play and resolves the remaining household demonstrations by waiver. Console joins, reconnect/denial and near-six-player demonstrations were not performed. | Closed by owner acceptance. Console instructions remain available for optional later use. |
| [#26](https://github.com/CraigDevJohnson/minecraft/issues/26) | Dual transport with built-in signaling and the first-use trust prompt is merged in #30 and applied on each start since #71. Geyser 2.12.1 build 1273 was deployed on October 27 and an iPhone on Bedrock 26.60 joined over NetherNet on October 29 with the health run's evidence. | Closed on October 29, 2026. |
| [#27](https://github.com/CraigDevJohnson/minecraft/issues/27) | Paper 26.3 `STABLE` builds exist since October 11; build 227 was pinned with ViaVersion dropped (October 29 above). Geyser 2.12.1 build 1273 speaks Java 26.3 (upstream PR #6712 merged on October 14), so both gates were met. Deploy run 16 applied the pin on October 31, the first 26.3 start upgraded the world, and a Mac joined on Java 26.3. | [Closed on October 31, 2026](https://github.com/CraigDevJohnson/minecraft/issues/27#issuecomment-6541645064). |

## Java 26.3 upgrade gates

The [Paper build API](https://fill.papermc.io/v3/projects/paper/versions/26.3/builds) had no `STABLE` entry when checked. [Paper's downloads guidance](https://docs.papermc.io/misc/downloads-service/) directs production users to stable builds. The latest 26.3 BETA build is not a qualifying pin.

The [Geyser versions API](https://download.geysermc.org/v2/projects/geyser) ends at 2.11.3. Its [latest 2.11.3 build metadata](https://download.geysermc.org/v2/projects/geyser/versions/2.11.3/builds/latest) selects build 1247, commit `63a4e2b79b12f0d138777d5fd80176a112b4bd72`. The [supported-versions page](https://geysermc.org/wiki/geyser/supported-versions/) lists Java 26.2 and Bedrock 26.30–26.52. [PR #6712](https://github.com/GeyserMC/Geyser/pull/6712) remains open, with experimental previews. Its inspected head was `bc81f9ed819e946a83121c9a8d26600407027cc4`. The October 27 recheck above supersedes this paragraph's Geyser findings.

This section is the October 3 snapshot; the October 29 section above records the pins that replaced the Paper 26.2/ViaVersion selection once both gates passed. Follow [what is pinned](crafty.md#what-is-pinned) and [recover from an archive](crafty.md#recover-from-an-archive). Rollback restores the archive from before the upgrade with its matching release ([ADR 0008](../adr/0008-the-adapter-applies-the-pinned-server-content.md)); reinstalling 26.2 over upgraded world data is not rollback. Craig's waiver resolves the household Java/Bedrock demonstration requirement, without certifying future native protocol support.

## NetherNet transition

[GeyserConfig at the commit reviewed on October 3](https://github.com/GeyserMC/Geyser/blob/63a4e2b79b12f0d138777d5fd80176a112b4bd72/core/src/main/java/org/geysermc/geyser/configuration/GeyserConfig.java) (`63a4e2b`, Geyser 2.11.3) defines `raknet`, `both` and `nethernet`. Since build 1280 only `both` and `nethernet` remain. The source identifies RakNet removal in Bedrock 26.60. With `both`, WebRTC needs a UDP port different from RakNet. Built-in signaling binds TCP, normally the Bedrock port. TLS takes a certificate/key or PKCS12 file; without it, clients get the first-use trust prompt. The external `nxs` option registers with another service and supports a private token.

The [NetherNet implementation at that commit](https://github.com/GeyserMC/Geyser/blob/63a4e2b79b12f0d138777d5fd80176a112b4bd72/core/src/main/java/org/geysermc/geyser/network/bedrock/nethernet/NetherNetServer.java) binds built-in TCP signaling and pins WebRTC to the selected UDP port. It stores a server identity under Geyser's data directory and reports failures when native WebRTC support is unavailable. ARM64 startup and real connectivity must therefore be tested rather than inferred from configuration parsing. Retain the identity through restart, backup and restore as part of plugin state.

Craig approved `both` during transition, with self-contained `builtin` signaling, RakNet UDP `19132`, signaling TCP `19132`, and WebRTC UDP `19133`. It avoids adding an external signaling account/service. The first-use trust prompt is approved; no TLS certificate or external signaling service is selected. Activation uses the concrete reviewed plan. Keep the generated built-in server identity private and retain it through backup/restore. Document address/port semantics from the selected release; household demonstrations are waived. The Crafty server applies this design on each start ([ADR 0008](../adr/0008-the-adapter-applies-the-pinned-server-content.md)), and [how players join](crafty.md#how-players-join) gives the address and port on each device type.

Implement config policy, manifest checksum, Compose port publication, infrastructure/recovery ingress, tests and transport-aware runtime validation together. A TCP HTTP response proves signaling only; a RakNet discovery ping proves only RakNet. Technical validation must establish the selected transport, supported protocols and external WebRTC reachability. A local native-channel result alone does not prove that external path. Household join demonstrations are waived and must not be reported as performed. Check whether the selected native library requires additional egress on the actual deployment before proposing a rule. The implementation adds initiated UDP egress to client-selected ports 1–65535 beside TCP 80/443; review this in the activation plan.

The [official Bedrock 26.50 changelog](https://feedback.minecraft.net/hc/en-us/articles/48826825649933-Minecraft-Bedrock-Edition-26-50-Changelog-Wilderness-Bound) says dedicated servers now default to NetherNet. It does not establish that this family's Geyser or console route passes 26.60. No official 26.60 release date or qualifying compatibility declaration was found in this check. That remains unknown; no speculative date belongs in the rollout plan.

## Optional console compatibility follow-up

[BedrockConnect](https://github.com/Pugmatt/BedrockConnect) redirects a featured-server connection to its server list, then transfers the client to the entered target. The inspected [release 1.71.0](https://github.com/Pugmatt/BedrockConnect/releases/tag/1.71.0), published September 15, declares 26.50 support. That metadata does not declare 26.60 support. If console play is pursued later, recheck the maintainer's release and transport guidance. List entry, DNS redirection or a successful tablet join does not establish console transport compatibility. Craig waived household console demonstrations for current acceptance.

## Remaining acceptance evidence

- #9 is resolved by actual reported joins and owner acceptance of the outstanding household demonstrations. Separate #8 recovery criteria remain.
- #26 is closed: Geyser 2.12.1 (#74) deployed, and a Bedrock 26.60 join over NetherNet on October 29 with the health run's server-side evidence. Household old/new-client and console demonstrations were waived.
- #27 is closed: Paper 26.3 build 227 deployed on October 31, the first 26.3 start upgraded the world, and a Mac joined on Java 26.3, with the health run's server-side evidence. Household native Java/Bedrock demonstrations are waived.

Owner acceptance closes #9's household validation scope.
