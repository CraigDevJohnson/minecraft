# World status and lifecycle

Shows whether each configured world (`survival`, `creative`, `adventure`) is stopped, starting, ready, restoring, or stopping, and handles asynchronous start, graceful player-aware stop, and operator-only forced stop across EC2, SSM, Cloudflare DNS, and the host's adapter.

## Sub-features

- `GET /server` and `GET /server?world=<id>` aggregate EC2 instance state, SSM launcher phase, and Java/Bedrock connection endpoints for every world in manifest order (`survival`, `creative`, `adventure`).
- `POST /server/start` returns `202` with `state: "starting"`, boots the host via EC2 `StartInstances`, runs `finish-start` asynchronously (`finish-start` points Cloudflare DNS at the public IP, waits for SSM `Online`, and executes `minecraft-instance start`), and settles to `ready`.
- `POST /server/stop` refuses to stop when TCP port `25565` reports players online unless invoked with `force: true` by an operator caller (`SITE_ROLE_ARNS` excluded).
- `POST /server/stop` runs `host-drain`, stops the EC2 host (`StopInstances`), and parks Cloudflare DNS back to `192.0.2.1`.

## How to get to it (user POV)

From The Lobby's Minecraft page or operator CLI (`scripts/launcher_call.sh`), a Member inspects world cards, presses Start or Stop on `survival`, `creative`, or `adventure`, and sees connection hostnames once `ready`. Only an operator IAM caller can pass `force: true` when players remain online.

## Driving it with control-minecraft

```sh
C=.agents/skills/verify-minecraft/scripts/control-minecraft

# 1. Confirm negative baseline: survival is not ready yet
$C expect --control --step survival-not-ready --status-world survival=ready --dns survival=127.0.0.1

# 2. Start survival via Function URL (--caller site) and wait until ready
$C invoke POST /server/start --caller site --header "X-Lobby-Member:member@example.test" --body '{"world":"survival"}' --expect-status 202 --step start-survival
$C wait --world survival --status ready --dns 127.0.0.1 --timeout 20

# 3. Verify post-start state across launcher API, EC2, DNS, ping, and AWS traffic
$C expect --step survival-ready --status-world survival=ready --ec2 survival=running --dns survival=127.0.0.1 --ping-mode up --request-seen cloudflare:PATCH_DNS:survival.mc.example.test

# 4. Refuse forced stop from site caller, allow from operator caller while players online
$C state ping up --players 2 --locked
$C invoke POST /server/stop --caller site --body '{"world":"survival","force":true}' --expect-status 403 --expect-json code=forbidden --step refuse-site-force-stop
$C invoke POST /server/stop --caller operator --body '{"world":"survival","force":true}' --expect-status 202 --step operator-force-stop
$C wait --world survival --status stopped --dns 192.0.2.1 --timeout 20
$C state ping down --players 0 --unlocked
$C expect --step survival-stopped --status-world survival=stopped --ec2 survival=stopped --dns survival=192.0.2.1
```

## Gotchas

- `POST /server/start` returns `202` before `finish-start` completes; always run `control-minecraft wait --world <id> --status ready` before asserting post-start DNS or adapter delivery.
- Launcher uses `var pollEvery = 3 * time.Second`; keeping `command_mode=auto` and EC2 auto-promotion enabled ensures `finish-start` and `finish-stop` settle on the first poll without multi-second waits unless explicitly testing `in-progress` or `hold`.
- In `launcher-lambda`, async follow-ups (`finish-start`, `finish-stop`) execute in `launcher-lambda-async` via `Lambda:Invoke(Event)`, whereas `launcher-local` executes follow-ups in-process.
