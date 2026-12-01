# Idle stop and pins

Drives the scheduled idle-stop Lambda (`lambda/idlestop`) against EC2, SSM `host-drain`, Cloudflare DNS parking, and TCP `127.0.0.1:25565` Server List Ping counts, and exercises offline `scripts/` helpers (`check_pins.py`, `minecraft_access.py`, `minecraft_content.py`) in an isolated environment.

## Sub-features

- `lambda/idlestop` keeps a running world online when Java Server List Ping (`127.0.0.1:25565`) reports active players (`players > 0`), clearing any prior `idle_since` timestamp.
- When ping reports `0` players and `idle_since` has aged past `IDLE_MINUTES` (`30` minutes), `idlestop` validates `host-drain`, calls EC2 `StopInstances`, and patches Cloudflare DNS back to `192.0.2.1`.
- An active launcher phase in `launcher_state_parameter` or a blocked marker in `idle_stop_state_parameter` prevents `idlestop` from stopping the host unexpectedly.
- `scripts/check_pins.py` verifies TLS downloads and SHA-256 checksums against the local HTTPS `PinsServer` (`SSL_CERT_FILE` trusted to the run CA, `NO_PROXY=127.0.0.1,localhost`).

## How to get to it (user POV)

Players finish a session and disconnect without manually pressing Stop. EventBridge schedules `lambda/idlestop`, which detects zero players on `127.0.0.1:25565` for 30 minutes, drains and backs up the world, stops EC2 billing, and parks DNS. Separately, contributors run `scripts/check_pins.py` to confirm manifest artifact pins and hashes match.

## Driving it with control-minecraft

```sh
C=.agents/skills/verify-minecraft/scripts/control-minecraft

# 1. Start survival so EC2 and ping server are live
$C invoke POST /server/start --caller site --body '{"world":"survival"}' --expect-status 202 --step start-for-idlestop
$C wait --world survival --status ready --timeout 20

# 2. Active players keep the host running
$C state ping up --players 2 --locked
$C invoke-idlestop survival --step idlestop-players-online
$C expect --step host-stays-running --ec2 survival=running --dns survival=127.0.0.1

# 3. Negative baseline before idle expiry: still running with 0 players < 30m
$C state ping up --players 0 --locked
$C expect --control --step not-stopped-before-idle --ec2 survival=stopped --dns survival=192.0.2.1

# 4. Advance idle_since past 30m threshold; tick 1 sends host-drain, tick 2 stops EC2 and parks DNS
$C state idle survival --empty-minutes 35
$C invoke-idlestop survival --expect-action drain-sent --step idlestop-after-35m-drain
$C invoke-idlestop survival --step idlestop-after-35m-finish
$C state ping down --players 0 --unlocked
$C wait --world survival --status stopped --dns 192.0.2.1 --timeout 20
$C expect --step idlestop-parked --ec2 survival=stopped --dns survival=192.0.2.1

# 5. Offline check_pins.py positive and corrupted-hash negative tests over run CA TLS
$C cli check-pins --step pins-valid
$C cli check-pins --corrupt-sha --step pins-corrupt-rejected

# 6. Exercise offline content and access helper functions with stand-in inputs
$C cli content --step content-helpers
$C cli access --step access-helpers
```

## Gotchas

- `lambda/idlestop` ties `idle_since` to EC2 `LaunchTime`; `control-minecraft state idle <world> --empty-minutes N` populates `launch_time` consistently from the running stand-in instance.
- Remember to reset `state ping down --players 0 --unlocked` after locking player counts so subsequent lifecycle runs manage ping mode automatically.
- `check-pins` uses a synthetic manifest in the run's scratch folder pointing exclusively at `127.0.0.1:<pins_port>`; it never contacts Modrinth, PaperMC, or GitHub.
