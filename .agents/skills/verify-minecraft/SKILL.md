---
name: verify-minecraft
description: >-
  Prove a change to Minecraft's Go Lambdas (lambda/launcher or lambda/idlestop)
  or offline host tooling (scripts/) in the running programs on this Mac against
  local stand-ins for AWS (EC2, SSM, S3, Lambda), Cloudflare DNS, Mojang,
  GeyserMC, and Minecraft Server List Ping (127.0.0.1:25565). Builds both Go
  binaries from the checkout, drives HTTP/Function URL/idle-stop/CLI journeys
  with before-and-after expectations, and keeps evidence under .verify/.
  Use after changing lambda/ or scripts/, or when asked to verify launcher,
  idlestop, or offline tooling behavior without AWS credentials.
---

# verify-minecraft

Builds `lambda/launcher` and `lambda/idlestop` from this checkout and runs
them on this Mac against in-process stand-ins in
[`scripts/standin.py`](scripts/standin.py), driven through
[`scripts/control-minecraft`](scripts/control-minecraft). No AWS access, Cloudflare API access, Mojang or GeyserMC network calls, or live
game hosts are needed or reached; any proxy `CONNECT` outside
`api.cloudflare.com`, `api.mojang.com`, and `api.geysermc.org` is rejected
with `403`.

Only invented test names (`AlexTest`, `BuilderTest`, `CaseTest`, `BedrockTest`,
`Bedrock Two`, `LinkedTest`, `UncachedTest`) and synthetic tokens
(`verify-minecraft-cf-token`) may be used. Never enter real player names,
gamertags, or credentials.

## Launch

Check that TCP `127.0.0.1:25565` is free and build/start both Go binaries
plus all stand-in services:

```sh
.agents/skills/verify-minecraft/scripts/control-minecraft launch
```

`launch` checks `127.0.0.1:25565` (socket probe + bind test) and refuses to
start if any process already listens on `25565`. It never kills an unknown
process holding that port. Compiled binaries, generated TLS CA/leaf assets, and
runtime files live in a temporary scratch folder under `$TMPDIR`; evidence
metadata lands in `.verify/<run id>/`.

## Doctor

Confirm every child process (`launcher-local`, `launcher-lambda`,
`launcher-lambda-async`, `idlestop`) is alive, `GET /server` passes over both
local HTTP and Function URL Lambda invoke, unknown outbound proxy targets
return `403`, and `127.0.0.1:25565` is served by the stand-in:

```sh
.agents/skills/verify-minecraft/scripts/control-minecraft doctor
```

Note that `launcher` exposes `GET /server` (no `/healthz` route), and all
`launcher` processes are started with `cwd` at the repository root so
`checkoutRoot()` loads `scripts/minecraft_crafty.py`, `scripts/minecraft_access.py`,
`scripts/minecraft_content.py`, and `runtime/crafty/server.json`.

## Drive

Read the feature index in [`features/README.md`](features/README.md) first, then
open the feature guide matching the surface under test. Every journey uses a
three-step proof structure:

1. Assert the change has NOT landed yet with `expect --control` (exits `0` only
   when every assertion fails; `UNEXPECTED PASS` fails).
2. Perform the action (`request`, `invoke`, `launcher-call`, `invoke-idlestop`,
   `state`, `cli`, followed by `wait --settled` for async lifecycle transitions).
3. Assert the new state holds with `expect` (exits `0` only when all assertions
   pass).

## Evidence

Save final stand-in state, all recorded AWS/proxy/ping calls, child logs
(`launcher-local.log`, `launcher-lambda.log`, `launcher-lambda-async.log`,
`idlestop.log`), and a Markdown summary into `.verify/<run id>/`:

```sh
.agents/skills/verify-minecraft/scripts/control-minecraft evidence
```

`.verify/` is gitignored and survives `cleanup`. Never commit files under
`.verify/`, and never name tracked subfolders inside `.agents/skills/verify-minecraft/`
`logs`, `world`, `backups`, or `secrets` (`.gitignore` ignores those names).

## Cleanup

Stop the stand-in supervisor and child processes (verifying PID and process
start time before signaling), delete the temporary scratch directory, confirm
`127.0.0.1:25565` is free again, and preserve `.verify/<run id>/`:

```sh
.agents/skills/verify-minecraft/scripts/control-minecraft cleanup
```

## Side by side

`lambda/launcher` and `lambda/idlestop` hardcode TCP port `25565` for Java
Server List Ping checks. Because `standin.py` must bind `127.0.0.1:25565`,
**only one live `verify-minecraft` run can operate at a time on this Mac**,
and you must not run it while a local Java Minecraft server or SSH/tunnel
occupies port `25565`. Stop or clean up an existing run (`runs`, `cleanup`)
before launching a new one.

## Not covered

- Real EC2 instance boot, EBS volumes, IAM instance profile auth, or AWS SigV4
  signature validation (`AWS_ENDPOINT_URL` points to plain HTTP stand-ins).
- Real Crafty Controller container lifecycle, Docker Compose port changes, Java
  JVM / Fabric / NeoForge / Geyser runtime, or real Bedrock NetherNet/UDP traffic.
- Real S3 tar.gz archive creation, checksum validation inside Crafty restore, or
  DLM EBS snapshot retention.
- Real Cloudflare DNS propagation, real Mojang/GeyserMC rate limits or outage
  behavior, and OpenTofu/Terraform plans or deploys under `infra/`.

## Helpers

- `control-minecraft launch [--ttl SEC]` — Build Go binaries, verify `25565` is
  free, start `standin.py` and all 4 Go worker processes.
- `control-minecraft doctor` — Health check across processes, `GET /server`,
  proxy host blocking, and `127.0.0.1:25565`.
- `control-minecraft state <subcommand>` — Inspect or mutate EC2 (`stopped`,
  `pending`, `running`, `stopping`, `--hold`, `--no-ip`, `--fault`), SSM
  (`Online`, `ConnectionLost`, `absent`), adapter `command` mode, `game` fields,
  `ping` (`up`, `down`, `hang`, `bad-json`, `--players`), `archive`, `idle`,
  `dns`, or external service faults (`mojang`, `geyser`, `cloudflare`, `s3`,
  including `s3 --fault reading-denied` and `s3 --fault checksum-delete-denied`).
- `control-minecraft request METHOD PATH [...]` — Direct HTTP call to
  `launcher-local`.
- `control-minecraft invoke METHOD PATH [--caller site|operator] [...]` —
  API Gateway v2 Function URL invocation against `launcher-lambda` (async
  tasks execute on `launcher-lambda-async`).
- `control-minecraft launcher-call [--expect-exit N] [--expect-output TEXT] ACTION [...]` —
  Run the real `scripts/launcher_call.sh` against `launcher-local`. A `curl`
  placed first in its `PATH` accepts only a made-up Function URL and sends it to
  `127.0.0.1`. The script inherits the search path for tools and uses synthetic
  credentials.
- `control-minecraft invoke-idlestop WORLD [...]` — Invoke `idlestop` for
  `survival`, `creative`, or `adventure`.
- `control-minecraft wait --world WORLD [...]` — Poll until launcher/stand-in
  converges (`--status`, `--ec2`, `--dns`, `--application`, `--settled`).
- `control-minecraft expect [--control] [...]` — Verify expected state (`--status-world`,
  `--ec2`, `--dns`, `--mod`, `--allowlist`, `--operator`, `--ping-mode`,
  `--restored`, `--object`, `--object-absent`, `--request-seen`).
- `control-minecraft cli <check-pins|access|content> [...]` — Run repository
  offline helper checks (`check-pins` drives `scripts/check_pins.py` over TLS
  verified by the run CA against the local `PinsServer`; `content` and `access`
  exercise `scripts/minecraft_content.py` and `scripts/minecraft_access.py`
  with stand-in inputs and assertions).
- `control-minecraft reading [--stop N] [--stamp S] [--fail upload|stats] [--no-archive] [--seed-allowlist]` —
  Store a confirmed stop's goal reading, built by the real adapter from
  synthetic statistics (invented players), and its archive in the stand-in S3.
- `control-minecraft evidence` — Capture logs, requests JSONL, state snapshot,
  and `summary.md` under `.verify/<run id>/`.
- `control-minecraft runs` / `cleanup` — List recorded runs or safely tear down
  processes and scratch state while preserving `.verify/<run id>/`.
