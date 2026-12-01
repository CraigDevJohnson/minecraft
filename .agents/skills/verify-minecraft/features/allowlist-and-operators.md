# Allowlist and operators

Manages the shared family allowlist across Java and Bedrock editions (`GET`/`POST /server/allowlist`) and per-world operators (`GET`/`POST /server/operators`), resolving identities through Mojang and GeyserMC and syncing changes live to running worlds over SSM.

## Sub-features

- `POST /server/allowlist` resolves Java accounts via `https://api.mojang.com/users/profiles/minecraft/<name>` (preserving canonical account casing) and Bedrock gamertags via GeyserMC XUID + link endpoints, updating `ALLOWLIST_PARAMETER` and every running world.
- `GET /server/allowlist` returns `{"players": [...]}` without exposing Mojang UUIDs or XUIDs.
- Linked Bedrock accounts (`LinkedTest` -> `AlexTest`) map consistently when resolved through GeyserMC `/v2/link/bedrock/<xuid>`, and uncached Geyser errors (`503`) return cleanly without corrupting SSM state.
- `POST /server/operators` updates `OPERATORS_PARAMETER` for one named world (`survival`, `creative`, or `adventure`) and delivers `ops.json` updates to running instances.

## How to get to it (user POV)

A Member with `minecraft-admin` adds or removes a family player's Java name or Bedrock gamertag once and expects every currently running or subsequently started world to honor the change, while per-world operator status grants commands on one chosen world.

## Driving it with control-minecraft

```sh
C=.agents/skills/verify-minecraft/scripts/control-minecraft

# 1. Start survival so live SSM allowlist and operator delivery runs
$C invoke POST /server/start --caller site --body '{"world":"survival"}' --expect-status 202 --step start-for-access
$C wait --world survival --status ready --timeout 20

# 2. Negative baseline: invented test account AlexTest is not listed yet
$C expect --control --step alextest-not-listed --allowlist survival=AlexTest --operator survival=AlexTest

# 3. Add canonical-cased Java player (casetest -> cAsEtEsT) and AlexTest, plus BedrockTest
$C request POST /server/allowlist --header "X-Lobby-Member:member@example.test" --body '{"operation":"add","edition":"java","name":"AlexTest"}' --expect-status 200 --step allowlist-add-alextest
$C request POST /server/allowlist --header "X-Lobby-Member:member@example.test" --body '{"operation":"add","edition":"bedrock","name":"BedrockTest"}' --expect-status 200 --step allowlist-add-bedrocktest
$C request POST /server/operators --body '{"world":"survival","operation":"add","edition":"java","name":"AlexTest"}' --expect-status 200 --step op-add-alextest
$C expect --step access-added --allowlist survival=AlexTest --allowlist survival=BedrockTest --operator survival=AlexTest --request-seen mojang:LOOKUP:AlexTest --request-seen geyser:XUID:BedrockTest

# 4. Remove AlexTest from operators and allowlist, then stop survival
$C request POST /server/operators --body '{"world":"survival","operation":"remove","edition":"java","name":"AlexTest"}' --expect-status 200 --step op-remove-alextest
$C request POST /server/allowlist --header "X-Lobby-Member:member@example.test" --body '{"operation":"remove","edition":"java","name":"AlexTest"}' --expect-status 200 --step allowlist-remove-alextest
$C expect --step alextest-removed --allowlist-absent survival=AlexTest --operator-absent survival=AlexTest
$C invoke POST /server/stop --caller site --body '{"world":"survival"}' --expect-status 202 --step stop-after-access
$C wait --world survival --status stopped --timeout 20
```

## Gotchas

- Never pass real player names or Xbox gamertags; `standin.py` seeds only invented test fixtures (`AlexTest`, `BuilderTest`, `CaseTest` -> `cAsEtEsT`, `BedrockTest`, `Bedrock Two`, `LinkedTest`, `UncachedTest`).
- `GET /server/allowlist` returns a flat `{"players": [...]}` array across all worlds, whereas `GET /server/operators` returns per-world `{"worlds": [{"id": ..., "operators": [...]}]}`.
- When Geyser returns `503` (`UncachedTest`) or Mojang returns `404` (`MissingTest`), launcher refuses the mutation before writing SSM or running SSM commands.
