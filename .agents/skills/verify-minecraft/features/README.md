# Features verified by verify-minecraft

Every feature guide below maps a product capability in `lambda/launcher`,
`lambda/idlestop`, and `scripts/` to concrete `control-minecraft` commands,
before-and-after assertions (`--control` then positive `expect`), and known
stand-in edge cases.

- [world-status-and-lifecycle.md](world-status-and-lifecycle.md) — Reading world
  status (`survival`, `creative`, `adventure`), starting a world asynchronously
  via EC2 + Cloudflare DNS + SSM adapter start, graceful `stop`, and `operator`
  `force: true` stop enforcement.
- [mods-and-archives.md](mods-and-archives.md) — Reading and toggling pinned
  per-world mods in SSM, delivering enabled mods on next start, listing S3
  Crafty backups, restoring a backup archive, and releasing a kept archive over
  HTTP and through `scripts/launcher_call.sh`.
- [allowlist-and-operators.md](allowlist-and-operators.md) — Adding/removing
  Java and Bedrock players on the family allowlist via Mojang/GeyserMC lookup
  and live SSM delivery, and managing per-world operators.
- [idle-stop-and-pins.md](idle-stop-and-pins.md) — Driving `lambda/idlestop`
  empty-player timers over `127.0.0.1:25565`, active-player holds, idle
  drain + stop + DNS parking, and offline `scripts/check_pins.py` verification.
- [family-goals.md](family-goals.md) — The goal readings each confirmed stop
  stores (written by the real adapter code over synthetic statistics), and
  `GET /server/totals` serving a world's totals and a goal's total and
  leaderboard, with failed-upload, unreadable-statistics and denied-read cases. Creative's hand placements too, counted by the real adapter from a database laid out with Ledger's own DDL.
