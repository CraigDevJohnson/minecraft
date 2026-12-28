# Development setup

The foundation requires Python 3.11 or newer, Go at the version in [`lambda/idlestop/go.mod`](../lambda/idlestop/go.mod) for the [idle-stop](operations/idle-stop.md) and [launcher](operations/launcher.md) functions, and public network access for pinned tool and provider downloads. It does not require AWS credentials, Docker, EULA acceptance, or a running Minecraft server.

From the repository root, install the exact tool versions recorded in [`tools/lock.json`](../tools/lock.json):

```sh
python3 scripts/bootstrap_tools.py
```

The installer supports macOS and Linux on ARM64 and AMD64. It verifies each official release asset before atomically replacing `.tools/bin/<tool>`.

Use the project-local Task binary for all repository commands:

```sh
.tools/bin/task check
.tools/bin/task fmt
.tools/bin/task infra:validate
```

`check` runs the pinned Gitleaks against the working tree first. This step works offline and includes untracked files. A match stops the check and reports the rule and file with the value redacted. Keep real credentials outside the checkout. Git ignores common key files, but a directory scan still sees them. Run `.tools/bin/gitleaks dir --redact --verbose --no-banner .` to repeat just this step. The required `Secret scan` in CI also checks all Git history.

The remaining checks cover Bash syntax, ShellCheck, shfmt verification (including the host template), OpenTofu formatting, Python syntax/behavioral checks, gofmt, `go vet` and race-enabled Go tests for `lambda/idlestop` and `lambda/launcher` with the Go version each `go.mod` pins, and backend-free OpenTofu validation and mocked plan assertions for `infra` and `infra/state-bootstrap`. `fmt` updates shell/template, OpenTofu and Go formatting. `lambda:package` builds the reproducible idle-stop zip, and `lambda:package:launcher` the launcher zip. `infra:validate` runs only the isolated OpenTofu validation and assertion path. `server:status`, `server:start`, `server:stop`, `server:restore`, `server:mods`, `server:mod-on`, `server:mod-off` and `server:allowlist` send one signed request to the deployed launcher and run nothing locally; `WORLD=<id>` names the world ([cloud controls](operations/cloud-controls.md)). `inputs:pull` and `inputs:push` copy the two roots' private input files between the state bucket and `operator-config/inputs/` ([the private inputs](operations/cloud-controls.md#the-private-inputs)). The Pins workflow downloads the files in `runtime/crafty/server.json` and checks their SHA-256 with `scripts/check_pins.py`. Python is not statically typechecked; OpenTofu validation checks its configuration types and provider schemas.

OpenTofu runs against a temporary copy of source, with temporary home, data and provider cache directories and an empty CLI configuration. The clean environment discards inherited AWS credentials, OpenTofu variables/arguments and debug settings. AWS configuration paths point to nonexistent files and metadata access is disabled. Local auto-tfvars, overrides, state and initialized backend metadata are not copied. The regression test runs both roots with poisoned private files and CLI arguments and verifies that they remain unchanged. Public pinned provider downloads still require network access.

The approved test seams are infrastructure plan/policy assertions, storage and bootstrap OS boundaries, the Crafty adapter against a fake Crafty API and host, the world hosts' first-boot script against a fake operating system, the pin checker against fake downloads, the Launcher package, the workflow guards and policy examples, allowlist commands, the private input commands and the Deploy workflow's read of its inputs against a stand-in `aws`, and operator AWS/SSM orchestration with its DNS updates. Tests exercise public operations with controlled external boundaries; they never access live disks, launch Minecraft, or call AWS or Cloudflare. See [infrastructure operations](operations/infrastructure.md) for the live evidence still required.

## Review the OpenTofu reports

On pull requests, [Security](../.github/workflows/security.yml) runs two report-only jobs on `infra` and `infra/state-bootstrap`. **OpenTofu lint** runs TFLint with the AWS ruleset. **OpenTofu configuration scan** runs Trivy with its bundled checks. Each job reports findings in its log. Installation and command errors still fail the job. Neither job needs a backend, cloud credentials, or private inputs.

On Linux AMD64, run `python3 scripts/bootstrap_tools.py tflint tflint-ruleset-aws trivy` to install the same tools. Run the two report steps from the repository root. The default bootstrap skips these CI tools.

Both scanners parsed the roots pinned to OpenTofu 1.12.6. TFLint reported no issues. Trivy reported six findings in `infra` and two in `infra/state-bootstrap`.

| Check | Affected resources | What to review |
| --- | --- | --- |
| `AWS-0104` | `infra/network.tf` | The two web rules allow outbound HTTP and HTTPS for downloads and AWS APIs. WebRTC needs outbound UDP to client-selected ports. |
| `AWS-0178` | `infra/network.tf` | The VPC has no flow logs. Review log retention and cost before enabling them. |
| `AWS-0089` | `infra/storage.tf` and `infra/state-bootstrap/main.tf` | The backup and state buckets have no access logs. Review the log destination and retention. |
| `AWS-0132` | Backup and state buckets | Both use S3-managed AES-256 encryption. Review key access and recovery before switching to customer-managed keys. |

### Make the checks required

1. Review the first PR reports. Fix each finding or document an approved exception for that resource and rule. The table records observations only. All eight findings remain visible.
2. Remove `--force` from TFLint and change Trivy to `--exit-code 1`. Update the [workflow tests](../tests/test_workflow_triggers.py) for the new exit policy. Check that both jobs pass on the reviewed source and fail on a new finding.
3. With the owner's approval, add `OpenTofu lint` and `OpenTofu configuration scan` to the required checks in the `main` ruleset. Retain the existing checks.

## Check pinned releases

Every Monday at 07:23 UTC, [Security](https://github.com/CraigDevJohnson/minecraft/actions/workflows/security.yml) checks the release versions that Dependabot leaves to the maintainer. Choose **Run workflow** to check sooner. It also scans both Lambdas for known vulnerabilities. None of these jobs changes a pin or needs cloud credentials.

- `go-toolchains` reads the `toolchain` directive in each Lambda's `go.mod`. It also checks pull requests that change `lambda/`. The runner's Go version plays no part in the comparison.
- `upstream-drift` checks every version in `tools/lock.json`, including the CI tools, and the actionlint and zizmor downloads in `.github/workflows/security.yml`. It also checks the Crafty version in `runtime/crafty/server.json`, the AWS CLI version in `scripts/install_aws_cli.sh` and the scanner version in `scripts/scan_go.sh`. The OpenTofu version in `.opentofu-version` must match the lock.
- `govulncheck` scans each Lambda with the Go version its `go.mod` pins and fails on a known vulnerability the code can reach. It also scans pull requests that change `lambda/`. On a failure, the log ends with the newest patch of the pinned Go line. The job is not a required check, so a new advisory does not block other pull requests. Run `scripts/scan_go.sh` for the same scan. It downloads the pinned Go, the scanner and the advisory database.

Run `python3 scripts/check_upstream.py` for both version reports, or add `--go-only` or `--tools-only`. The command reads public release metadata. The offline tests in `task check` use fixtures.

A newer stable patch on the pinned major and minor fails the check. For example, with `1.12.6` pinned, `1.12.13` needs review even when `1.13.11` is available. A newer minor or major alone is informational. If the feed lists no release on the pinned line, the report shows `INFO`. Check the pin for a typo.

A missing pin, incomplete feed or failed request makes the report fail. The public endpoints can rate-limit requests. Retry later if the report shows HTTP 429. This check compares version labels. It does not verify artifact contents. When adding a new tool or Lambda, include it in [the release check](../scripts/check_upstream.py). Add a new Lambda to [the vulnerability scan](../scripts/scan_go.sh) too. The AWS CLI feed covers v2 tags only.

Review updates in a separate PR. Keep download checksums and duplicate pins in sync. Changing the AWS CLI installer [replaces every world host](operations/worlds.md), so plan that change with all worlds stopped.

## Shared instance contract

Each world of `runtime/crafty/server.json` (`survival`, `creative`, `adventure`) runs on a host of its own, as that host's one server instance, named by the world's id and run by Crafty Controller ([ADR 0009](adr/0009-one-host-per-world.md)). World, instance and mod IDs begin with a lowercase letter, contain only lowercase letters, digits, and hyphens, and are at most 32 characters. On a world host `/srv/minecraft` is a folder on the root disk; Crafty's configuration, server folders, staging and state live under `/srv/minecraft/crafty/`; archives go to `instances/<world>/crafty/` within the private environment bucket ([Crafty host](operations/crafty.md)). The family host of [ADR 0004](adr/0004-crafty-multiverse-rebuild.md), whose instance was `family` on a retained data disk, is removed from the configuration and retired by the Deploy the [worlds runbook](operations/worlds.md#the-family-hosts-retirement) describes; its archives stay under `instances/family/crafty/`.

The pinned server content (`runtime/crafty/server.json`) stays separate from mutable data; the adapter the Launcher carries applies it at each start ([ADR 0007](adr/0007-the-launcher-carries-the-host-adapter.md), [ADR 0008](adr/0008-the-adapter-applies-the-pinned-server-content.md)). Private deployment output supplies the AWS account and region, resource IDs, the public hostname and its Cloudflare zone ID, each world's host and hostname (`worlds` in the `deployment` output), and bucket names. Store that output under the ignored `operator-config/<environment>/` directory. AWS resource names and tags identify the project, environment, and purpose, adding the stable instance ID only for instance-scoped resources; an EC2 host ID never becomes an instance ID.

Starts, stops, restores, mod switches and allowlist changes go through the Launcher ([cloud controls](operations/cloud-controls.md)); the operator host commands that knew only the family host were removed with it. #8's live recovery proof of 2026-10-03 and #23's on-demand stop and cold-start proof of 2026-10-05 were recorded on the earlier Compose stack ([#8](https://github.com/CraigDevJohnson/minecraft/issues/8), [#23](https://github.com/CraigDevJohnson/minecraft/issues/23)), whose runbooks #70 retired; [CONTEXT.md](../CONTEXT.md) keeps the dated records. Household demonstrations are resolved by owner acceptance; the [server operations design](superpowers/specs/2026-09-07-server-operations-design.md) records the shared requirements that ADR 0004 did not change.
