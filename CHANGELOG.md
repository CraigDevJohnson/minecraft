# Changelog

Notable changes to the family's Minecraft worlds and the tooling around them, newest first. The repository publishes no releases, so entries are grouped by the month they merged to `main`, with the pull request in brackets. Routine dependency updates are left out; the [commit history](https://github.com/CraigDevJohnson/minecraft/commits/main) has them.

## January 2027

### Changed

- After the next Deploy, each world moves to Minecraft 26.4.1 at its first start. Java players then need 26.4.1, and a 26.3 installation can no longer join. Tablets need no change. Both loaders pin Geyser 2.13.0 build 1363, and `adventure` runs a NeoForge beta. A world may not open on 26.3 again, so that first start keeps a copy of the world from before ([the way back](docs/operations/client-compatibility-readiness.md#january-2-2027-geyser-build-1363-for-java-2641), #175).
- From the same start, WorldEdit is a beta, the only build for Minecraft 26.4.1. The other mods move to their newest builds (#175).

### Fixed

- After the next Launcher deploy, a world's archive list shows every complete kept copy, however many ordinary backups the world has. The list stopped at 50 entries and dropped kept copies first, so Minecraft Admin and Server control could not show them. The limit now applies to ordinary backups only (refs #192).

### Removed

- From the same start, Sit is gone from every world, so players can no longer sit on stairs. It stops a Minecraft 26.4.1 server from starting, and no newer build exists (#175).

## December 2026

### Added

- After the [boundary update](docs/operations/launcher.md#release-a-kept-archive) and next Launcher deploy, Server control can release the archive kept before a loader upgrade. The Launcher refuses until the world has a newer complete archive. For 14 days the maintainer can [bring a released copy back](docs/operations/worlds.md#keep-a-rollback-point-before-a-loader-upgrade) (refs #186).
- `task check` now catches secrets before a push and redacts the values. Pull requests get [TFLint and Trivy reports](docs/development.md#review-the-opentofu-reports) for both OpenTofu roots.
- After both Launchers deploy, Minecraft Admin can check restore eligibility and show the latest restore receipt across visits. The [receipt](docs/operations/launcher.md#check-a-world-before-a-restore) includes the backup name, request time and last known outcome. It grants no access to the player controls.
- After the next Launcher deploy and a Creative stop, a Creative goal can count blocks players place by hand. The host counts Ledger's placement records from a private copy, so purging old history never changes a score ([ADR 0013](docs/adr/0013-creative-hand-placements-from-ledger.md)).
- Add World totals and optional username leaderboards for [The Lobby's family goals](https://github.com/CraigDevJohnson/the-lobby/issues/282). After the [boundary update and Deploy](docs/operations/launcher.md#roll-out-family-goals), each stop records progress separately from its backup.
- The weekly Security workflow scans both Lambdas with their pinned Go and fails on a known vulnerability their code can reach. Pull requests that change `lambda/` get the same scan (#139).
- Operators can save a world's mod settings to a file, preview the differences, and reapply only the switches that still differ, even after an interruption (#130).
- Server control and Task can list a world's archives and run a manual restore drill. The drill restores the newest ordinary backup of a stopped world, waits for it to become ready and times a normal stop (refs #134).
- The world hosts' root disks can be resized through Deploy. Two inputs set the size and replace the hosts, which a smaller disk needs. The defaults keep today's 20 GiB disks and hosts ([resize steps](docs/operations/infrastructure.md#resize-the-world-hosts-root-disks), refs #142).
- After the next Launcher deploy, each world start logs root disk use. At 80% or higher, the Launcher alerts the maintainer and leaves the world ready to play (refs #142).
- After the next Launcher deploy, `GET /server` reports the estimated stop time of an empty, ready world so The Lobby can show it. The idle policy stays the same ([The Lobby #261](https://github.com/CraigDevJohnson/the-lobby/issues/261)).
- The weekly Security workflow reports newer patches for both Lambda toolchains, the build and workflow tools, Crafty and the AWS CLI. Updates remain manual (refs #139).
- After the next Launcher deploy, a loader upgrade keeps the world's preceding archive and checksum under `keep/`. Server control can restore that pair even after ordinary pruning (refs #138).
- Deploy lists each world's host state. By default it refuses to apply if any existing host is active or its state is unknown (#136).
- Each world's first start after the next Launcher deploy enables crash recovery. Crafty tries to restart a crashed game up to four times in a row (refs #135).
- The weekly Pins report lists which mods have a build for the next Minecraft Java release and flags new Bedrock or Java support in Geyser (#133).

### Changed

- After the next Launcher deploy, Creative sends players 9 chunks of the world in each direction instead of 10. This is the first setting changed since starts began applying `server.json`, so it also proves that step on a live world (refs #140).
- After the next Deploy, each world runs on a faster host, an `m9g.large` instead of an `m7g.large`. Nothing in the worlds changes. In local tests at each host's estimated speed, the stutters in the first minute after joining a freshly started world fell by about two thirds. Each running hour costs about 1.6 cents more ([host type](docs/operations/infrastructure.md#change-the-host-type)).
- After the next Launcher deploy, only a world's operators can use WorldEdit. It ignores land claims, so until then any player in Creative can edit land someone else has claimed ([land claims](docs/operations/worlds.md#land-claims)).
- After the next Launcher deploy, only the player who died can open or break a grave in Survival or Creative, for as long as it stands. By default, Universal Graves lets anyone do so after 15 minutes ([worlds](docs/operations/worlds.md#what-the-pinned-content-holds)).
- After the next Launcher deploy, the mods the family plays with are each world's defaults, so a world keeps them even if the saved switches are reset. Chunky is off by default, and it was switched off in all three worlds on December 24.
- Both loaders now pin Geyser 2.12.2 build 1352 for Bedrock 26.71, and 13 other mods and libraries move to their newest builds for Minecraft 26.3. Campfires in villages still keep monsters away, and Flan now keeps copper golems from walking into a claim. Each world picks up the new jars on its first start after Deploy.
- After the next Launcher deploy, each start applies the world's settings from `server.json` to `server.properties`, including after a restore. The adapter leaves other settings alone (refs #140).
- Both loaders moved to Geyser 2.12.2 build 1335 for Bedrock 26.70 on December 14 (refs #132).
- Each world keeps its 14 most recent backups plus the newest one from each of the last four completed UTC weeks. A busy day of play can no longer push every recent weekend out of the restore list. This takes effect on the next Launcher deploy (refs #124).

### Fixed

- After the next Launcher deploy, a player who dies inside someone else's land claim in Survival or Creative can open their own grave. Our Flan settings had dropped the exception Flan ships for Universal Graves ([land claims](docs/operations/worlds.md#land-claims)).
- After the next Launcher deploy, the owner of a land claim can no longer make players fly there, stop their hunger or give them potion effects. Our Flan settings had dropped the limits Flan ships with. An effect saved in a claim earlier keeps working until someone removes it ([land claims](docs/operations/worlds.md#land-claims)).
- After the next Launcher deploy, restore choices omit incomplete uploads and the Launcher checks the selected backup again before starting a host. Pasting an S3 key or URI into Server control requires selecting the matching world (#128).
- After the next Launcher deploy, starting a world as soon as it reads `stopped` no longer makes the previous Stop raise a false alarm (#141).

## November 2026

### Added

- The private input files of the two OpenTofu roots are in the state bucket, and `task inputs:pull` and `task inputs:push` copy them to and from a checkout, so planning a root no longer needs Craig's computer. A cloud thread uploaded them, pulled them back and planned both roots from them on 2026-11-17 (#109, #111).
- The allowlist runbook explains how a player with both a Java and a Bedrock account links them through GeyserMC's global linking, which every world already uses, to play as one player on both (#105).
- Minecraft Admin can list and change the allowlist, list each world's archives and restore one, and make allowlisted players operators of a world: the Launcher lets a site's role do everything but force a stop and keeps each world's operators (#103).
- Seven mods that make survival gentler for young players join the catalog, off until switched on: Universal Graves, Sleep, Healing Campfire, No Hostiles Around Campfire, Replanting Crops, Starter Kit and Zombie Proof Doors. A mod can now name the library mods it needs (#101).
- spark and Chunky join the mod catalog on every world and Lithium on adventure, off until switched on, now that the Launcher's host command may be 64 KiB (#100).
- Lithium, FallingTree and Essential Commands join the mod catalog, off on every world until switched on, and the mods page shows only what each mod does (#97).
- Each world (survival, creative, adventure) runs on its own host with its own mods and its own address (#91).
- The Pins workflow downloads every pinned file and verifies its SHA-256 (#89).
- Idle stop: a world with nobody playing stops on its own, using the Launcher's Cloudflare token (#86).
- Dependabot covers the OpenTofu roots and labels its pull requests (#80), and its minor and patch updates merge once checks pass (#90), with GitHub Actions updates held for review (#92).
- Issue forms, a pull request template, CODEOWNERS and contributing notes (#79).

### Changed

- The Deploy workflow reads `deployment.tfvars` from the state bucket in place of its `DEPLOYMENT_TFVARS` secret, so the file `task inputs:push` uploads is what deploys and nothing is pasted by hand after a change to an input. The backend settings stay in the `BACKEND_CONFIG` secret (#112).
- The runbooks say which operator steps run in a cloud thread, signed in with a code Craig approves on his phone, and which stay his (#108).
- Every world offers every mod that has a build for its loader, and the mods list carries each mod's Modrinth page for the site to link (#102).
- The functions build with one exact Go version, so a Deploy plan and its apply build the same packages on any runner (#99).
- Survival and creative run on Fabric and adventure on NeoForge, replacing Paper (#95).
- Geyser moved to build 1288 and Paper to build 242, and the runbooks were tidied (#85).

### Removed

- The single family host is retired; its archives stay in the backup bucket (#93).

## October 2026

### Added

- The family server was rebuilt on Crafty Controller and Multiverse (#52).
- The Launcher: a status and start backend for The Lobby (#57), one function per Lobby site environment (#60), then stop, the allowlist and deploys from GitHub Actions (#63).
- Server control restores archives, and the Crafty console is reachable without a port-forward (#72).
- NetherNet is served by applying the pinned server content on each start (#71).
- A separate creative world alongside survival (#37).
- On-demand, read-only health checks (#36).
- The host is recreated on demand after a verified drain (#32), and S3-only sessions are restored before Minecraft starts (#33, #34).
- An explicit RakNet network transport option (#39).
- Idle hosts drain and stop safely, and crossplay gained NetherNet dual transport.

### Changed

- Paper 26.3 build 227 is pinned and ViaVersion dropped (#77).
- Geyser 2.12.1 is pinned so Bedrock 26.60 can join (#74).
- The repository was prepared for public visibility (#65).
- A Cloudflare hostname replaced the Elastic IP, and the data disk is 5 GiB (#25).
- Current Bedrock (26.50 and later) and Java 26.3 clients can join the 26.2 server (#20).

### Fixed

- The Launcher's allowlist works on the Crafty host (#69).
- The workflow guard refuses escapes and non-ASCII it cannot read (#68).
- Lifecycle, retention and state reconciliation fixes found during the first live runs (#38, #41 to #44, #46 to #50).
- Fresh EBS volumes initialize correctly and operator-created host roles are bounded (#16); associating the Elastic IP no longer replaces the host (#19).

### Removed

- The S3-only, on-demand and Compose-era code, the retired lifecycle inputs and the rehearsal root (#75, #76).

## September 2026

### Added

- The repository's security baseline and vulnerability reporting policy (#1).
- Reproducible server operations tooling (#10).
- The EC2 host and its protected infrastructure (#11).
- The crossplay runtime and safe session commands (#12).
- Verified backups, an isolated restore and a live recovery rehearsal (#13, #14, #15).
