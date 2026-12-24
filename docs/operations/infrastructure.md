# Host and retained infrastructure

Issue #4 implements the offline contract in the [approved Agent Brief](https://github.com/CraigDevJohnson/minecraft/issues/4#issuecomment-5579966412). It supplies no game runtime, live resources, or demonstrated recovery. Since 2026-11-10 the root declares one host per world ([ADR 0009](../adr/0009-one-host-per-world.md), [worlds](worlds.md)): `infra/worlds.tf` makes a world host for each world id in `runtime/crafty/server.json`. The family host of ADR 0004, with its retained data disk, its disk set-up and its zero-fill, is removed from the configuration and retired by the Deploy in [worlds](worlds.md#the-family-hosts-retirement); its archives stay in the backup bucket. World and instance IDs follow `^[a-z][a-z0-9-]{0,31}$`.

## Ownership and inventory

| Owner | Resources | Replacement and cost behavior |
| --- | --- | --- |
| `infra`: world hosts | One `m9g.large` per world (`aws_instance.world["<world>"]`, [change the type](#change-the-host-type)), each with an encrypted gp3 root disk, 20 GiB by default ([resize](#resize-the-world-hosts-root-disks)), and no data disk; tagged `Name = <resource_prefix>-<world>`, `World = <world>`, `Purpose = replaceable-host`. They share one AMI, the public subnet, the security group and the instance profile | Compute charges while a world runs. The world lives on the root disk, which persists while stopped and is deleted on termination; the archive in S3 from the world's last stop is the recovery point, and a replaced host restores it at the world's next start. A new host powers itself off after its first boot. |
| `infra`: retained backups | Private AES256 encrypted, versioned S3 bucket, ownership/public/TLS controls and lifecycle | Separate from host and state; `prevent_destroy`, no forced emptying; storage and requests continue while compute stops. |
| `infra`: network | VPC, public subnet, Internet gateway, route table/association, security group/rules; each host takes an auto-assigned public IPv4 address | The address is assigned at launch and on every start, billed only while the host runs, and released on stop. It changes on every start; the launcher points the world's existing A record, `<world>.<public_hostname>`, at it and parks the record while the host is stopped. No Elastic IP. Java TCP 25565, RakNet UDP 19132, built-in signaling TCP 19132 and WebRTC UDP 19133 for game ingress; no SSH or RCON ingress. No NAT gateway or paid VPC endpoints. |
| `infra`: budget | Monthly account cost budget, actual-cost email notice | Default $25; required private recipient from Craig. Account-wide, including unrelated account costs; a notification, never a spending cap or automatic stop. |
| `infra/state-bootstrap` | Separate state bucket with encryption, versioning, ownership/public/TLS/operator-only access | Independent configuration/state and locked backend; no age-based state expiration. No host access or customer-managed KMS key. See [state bootstrap](state-bootstrap.md). |

AWS-managed temporary instance-role credentials permit only basic Session Manager channels and current backup objects under each world's `instances/<world>/` prefix, with bucket listing limited to those prefixes. Every world host has the one role, so a world host can reach another world's archives ([ADR 0009](../adr/0009-one-host-per-world.md)). The retired family host's `instances/family/` is no longer granted. No state, IAM, EC2, bucket administration, or historical-version deletion permissions are granted to the host. The host deletes current backup objects only when [pruning after a verified backup](../adr/0004-crafty-multiverse-rebuild.md#weekly-recovery-points). S3 lifecycle expires superseded/deleted versions after 14 days and incomplete multipart uploads after one day; it never expires current completed recovery points by age.

SSM uses outbound HTTPS and requires a functioning, preinstalled agent. The host uses IMDSv2 with hop limit 1, keeping container access to instance credentials restricted. #6 must run its authorized S3 operations on the host or explicitly review any change to that boundary. Internet ingress still requires application allowlisting/authentication in #5. RCON must bind locally in that runtime. Host egress permits TCP 80/443 setup traffic and UDP destination ports 1–65535 for native ICE checks to client-selected candidates, as [ADR 0008](../adr/0008-the-adapter-applies-the-pinned-server-content.md) and the [Crafty host runbook](crafty.md#how-players-join) explain; no SSH keys or passwords are provisioned.

## Private deployment inputs and output

Since October 2026 the [Deploy workflow](cloud-controls.md#deploys) plans and applies this root from GitHub Actions, as the operator role, with the inputs below read from the state bucket and the backend settings held as an environment secret; the workstation commands in this section remain for the first state bootstrap and for an operator working without GitHub. They read the workstation's own private tfvars and backend files, which exist only on Craig's computer, so a cloud thread cannot run them as written. A cloud thread plans this root from the inputs the Deploy workflow reads instead, which it pulls from the state bucket ([cloud controls](cloud-controls.md#the-private-inputs)).

Copy `infra/deployment.tfvars.example` outside Git for #7. Review account/operator role, the administrator-created host permissions boundary ARN (`host_permissions_boundary_arn`; see [state bootstrap](state-bootstrap.md)), environment and stable resource prefix, region/AZ, exact AMI and publisher, backup name, the public hostname and its Cloudflare zone ID (`public_hostname`, `cloudflare_zone_id`; see [launcher](launcher.md)), and budget inputs. A private copy from before the family host's retirement may still set `data_filesystem_uuid`, `data_volume_size_gib`, `instance_ids` and `launcher.server_name`: OpenTofu warns about the three undeclared variables and ignores them and the extra `launcher` attribute, so remove them when the copy is next edited. The Cloudflare API token is never an OpenTofu input. The required AMI is Ubuntu 24.04 LTS ARM64, HVM/EBS, with cloud-init, Python 3, util-linux, e2fsprogs, and SSM Agent preinstalled. Validate the image's provenance and actual packages in #7. No moving AMI lookup or default live identifier is committed. No input names a world: the worlds come from `runtime/crafty/server.json`, each world's hostname is `<world>.<public_hostname>`, and the same AMI serves every host. Each host's bootstrap installs Ubuntu's `docker.io` and `docker-compose-v2`; the server content is pinned in `runtime/crafty/server.json` ([Crafty host](crafty.md#what-is-pinned)).

An AZ change replaces the subnet and every world host; stop every world first, so each world's archive is in S3. Keep both the sensitive main `deployment` output and bootstrap outputs in the private inventory; the main configuration cannot infer its backend's bucket settings.

After state creation/migration is approved and verified, use an isolated private copy of `infra` **and its sibling `scripts` directory** so template references resolve. Initialize with the private infrastructure backend configuration. Example #7 plan commands, not run by checks:

```sh
mkdir -p "$private_dir/infrastructure"
cp -R "$repo_dir/infra" "$repo_dir/scripts" "$private_dir/infrastructure/"
"$repo_dir/.tools/bin/tofu" -chdir="$private_dir/infrastructure/infra" init \
  -input=false -lockfile=readonly -backend-config="$private_dir/infrastructure.backend.hcl"
"$repo_dir/.tools/bin/tofu" -chdir="$private_dir/infrastructure/infra" plan \
  -var-file="$private_dir/infrastructure.tfvars" -out="$private_dir/infrastructure.tfplan"
"$repo_dir/.tools/bin/tofu" -chdir="$private_dir/infrastructure/infra" show -no-color \
  "$private_dir/infrastructure.tfplan" > "$private_dir/infrastructure-plan.txt"
```

Craig reviews the saved account-specific plan before authorizing its apply. Run that separately authorized apply so the private record holds its UTC window and caller:

```sh
caller_arn="$(aws sts get-caller-identity --query Arn --output text)" || exit 1
printf 'apply-start %s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$caller_arn" \
  >>"$private_dir/infrastructure-apply-window.txt" || exit 1
"$repo_dir/.tools/bin/tofu" -chdir="$private_dir/infrastructure/infra" apply \
  "$private_dir/infrastructure.tfplan" || exit 1
printf 'apply-end %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  >>"$private_dir/infrastructure-apply-window.txt" || exit 1
```

Then redirect `tofu output -json deployment` to a mode-600 private file. Do not publish outputs or plans as PR/CI artifacts. A new world host runs its first-boot script and powers itself off, and its hostname follows it at its world's next start through the launcher.

## Normal replacement and explicit destructive workflow

A world host is replaced without ceremony, because nothing on it is the only copy once its world has been stopped: stop the world, which stores its archive, then apply. The new host sets itself up and the world's next start restores the newest archive ([Crafty host](crafty.md#how-a-world-host-sets-itself-up)). Four things decide when a world host is replaced:

- **Any edit to `scripts/world-bootstrap.sh.tftpl` or `scripts/install_aws_cli.sh` replaces every world host**, because both are rendered into `user_data` with `user_data_replace_on_change = true`. The template takes only the world's id, the backup bucket, the region and that installer from OpenTofu, so a change to `runtime/crafty/server.json` replaces nothing.
- **A change to `world_host_generation` replaces every world host**, because a number above 1 adds a comment line to the first-boot script. A smaller root disk needs it ([resize](#resize-the-world-hosts-root-disks)). A change to `world_root_volume_gib` alone replaces nothing.
- **A stopped world host must not plan as a replacement.** EC2 releases the auto-assigned address on stop, and the provider then reads `associate_public_ip_address` as `false`. `ignore_changes` on that attribute keeps a plan taken while the host is stopped at no changes. A replacement still takes `true` from the configuration.
- **A world added to or removed from `server.json`** adds or destroys that world's host, parameters and idle-stop target ([worlds](worlds.md#add-a-world)).

Every Deploy runs with all worlds stopped, so a plan that replaces a world host never ends a game and never loses play. A world host that was running when it was replaced loses whatever was played since its last archive.

`prevent_destroy` and nonempty-bucket refusal block ordinary destroy/replacement plans for retained storage. They are not an IAM denial against a trusted operator deliberately removing code or using AWS directly. There is no repository `destroy` task. For any intentional deletion, reformatting, AZ migration, protection removal, state overwrite, or permanent version deletion: stop all writers, inventory exact resources and dependencies, verify an independent recoverable copy, prepare a separate change that names each protection being removed, produce a concrete destructive plan and rollback/recovery steps, and obtain Craig's explicit approval for those exact resources/actions before execution. Preserve state long enough to finish and verify the teardown; never remove it as part of routine compute replacement.

## Resize the world hosts' root disks

Two inputs decide the size of the root disks. Both apply to every world host.

| Input | Default | What a change does |
| --- | --- | --- |
| `world_root_volume_gib` | 20 | A higher number grows each disk in place. A lower number needs new hosts. Whole numbers from 8 to 64. |
| `world_host_generation` | 1 | Any change, up or down, replaces every world host. |

Set them in the private `deployment.tfvars`, the way every input changes ([one-time setup](cloud-controls.md#one-time-setup), step 5). Leave the defaults in `infra/variables.tf` alone, because a value in the private file overrides them. The shrink below ran in AWS on December 24, 2026 ([#142](https://github.com/CraigDevJohnson/minecraft/issues/142)). The growth has not been run there yet.

### Decide the size

1. Search each Launcher's log group in CloudWatch Logs for `start disk usage` ([disk warnings](launcher.md#disk-warnings)). The group keeps 30 days. Note the highest `used_percent` for each world. A world with no line has not started in that time, so start it once.
2. Turn each percentage into GiB: `used_percent` ÷ 100 × the current size in GiB.
3. Add the size of one more copy of the world, because a restore unpacks beside the current one. In a [shell on the host](crafty.md#open-a-shell-on-the-host), `sudo du -sh /srv/minecraft/crafty/servers` prints it. The sizes that `archives` lists are compressed, so they are too low for this.
4. Take the world with the largest total. Lower the size only if that total is under 70% of the new size, so the new size must be more than the total ÷ 0.70.

For example, with made-up figures, 40% of 20 GiB is 8 GiB. A 2 GiB copy makes 10 GiB, and 10 ÷ 0.70 is 14.3, so 15 GiB is the smallest size that passes. The filesystem is a little smaller than its disk, so the real percentage can differ by a few points.

Each GiB costs $0.08 a month on each host, or $0.24 for three worlds ([cost review](#cost-review)).

### Shrink the disks

A smaller disk means a new host, and one apply replaces all of them. Each world comes back from its newest archive.

1. **Stop every world** with the [Server control workflow](cloud-controls.md#the-server-control-workflow), and wait for `stopped`. Then run `archives` for each world and check that the newest ordinary timestamp matches its last stop. Do not go on without that archive. An `unarchived-…` folder that a restore left on a host goes with the host, so first save any play you still need from it ([recover from an archive](crafty.md#recover-from-an-archive)).
2. **Change both inputs together** in `deployment.tfvars`, and push the file with Craig's go-ahead. Set the generation to one more than its current value, which is 1 if the file does not name it:

   ```hcl
   world_root_volume_gib = <the new size>
   world_host_generation = 2
   ```

   Check the size before the push. The Deploy summary leaves out attribute values, so it does not show the size.
3. **Run the [Deploy workflow](cloud-controls.md#deploys)** with `mode` set to `plan`, and read its summary. Expect:
   - every `aws_instance.world["<world>"]` with `must be replaced`;
   - each Launcher function, the idle-stop function and their role policies with `will be updated in-place`, because they name the hosts' ids;
   - `Plan: 3 to add, 6 to change, 3 to destroy.` with three worlds, two Launcher sites and the idle stop on.

   Stop and report if the plan names anything else, such as a bucket or the network, or replaces only some of the hosts.
4. **Apply** with that plan's digest. Each new host boots once, sets itself up and powers off.
5. **Start each world.** Its first start sets the server up and restores the newest archive, so it can take longer than the Launcher waits ([launcher](launcher.md#a-worlds-first-start)). Check that it is the world from its last stop, and follow the [proof run](worlds.md#the-proof-run-for-a-world). The start's `start disk usage` line shows the percentage of the new disk.

Keep both lines in `deployment.tfvars` afterwards. Removing `world_host_generation`, or pushing an older copy of the file, puts the generation back to 1 and replaces every host again.

### If only the size was lowered

The plan then shows each `aws_instance.world["<world>"]` with `will be updated in-place`, not `must be replaced`. Do not apply it. The apply is expected to fail, because [an EBS volume cannot shrink](https://docs.aws.amazon.com/ebs/latest/userguide/ebs-modify-volume.html). That is AWS's documented behaviour and has not been tried in this project.

To recover, before or after a failed apply, raise `world_host_generation` by one, push the file and plan again. Go on from step 3 above.

### Grow the disks

**Grow a nearly full disk in place, and never replace its host to make room.** The last stop may have failed to store its archive, and then the disk holds the only copy of that play.

1. Stop every world, because Deploy refuses to apply while one runs.
2. Raise `world_root_volume_gib` in `deployment.tfvars` and push it with Craig's go-ahead. Leave `world_host_generation` as it is.
3. Run the Deploy plan. Expect every `aws_instance.world["<world>"]` with `will be updated in-place`, and `0 to destroy`. Stop if a host shows `must be replaced`.
4. Apply with the digest, then start each world and read its new `start disk usage` line. The percentage should fall.

Step 4 is the proof that the space can be used. AWS grows only the volume, and nothing in this repository grows the filesystem on it. Ubuntu's cloud-init normally grows the root partition and its filesystem at boot, but that has not been tried here. If the percentage does not fall, [extend the filesystem](https://docs.aws.amazon.com/ebs/latest/userguide/recognize-expanded-volume-linux.html) in a [shell on the host](crafty.md#open-a-shell-on-the-host).

## Change the host type

`instance_type` in `infra/worlds.tf` sets the EC2 type of every world host. Moving between two ARM64 types keeps each host and its disk. The provider stops the host, changes the type and starts it again, even if the host was already stopped. Choose a type with at least 8 GiB of memory, because each game may use up to 5 GB.

1. Check that AWS offers the new type in the hosts' Availability Zone, which the EC2 console shows for each host. This command prints the zones that offer it:

   ```sh
   aws ec2 describe-instance-type-offerings --profile workloads-readonly --region us-west-2 \
     --location-type availability-zone --filters "Name=instance-type,Values=<new type>" \
     --query 'InstanceTypeOfferings[].Location' --output text
   ```

2. Change the type in `infra/worlds.tf`, in the assertion in `infra/tests/infrastructure.tftest.hcl` and in the [inventory](#ownership-and-inventory). Update the prices in the [cost review](#cost-review) and in the [idle stop's cost](idle-stop.md#cost). Merge the change, because Deploy plans only `main`.
3. Stop every world, then run the [Deploy workflow](cloud-controls.md#deploys) with `mode` set to `plan`. Expect every `aws_instance.world["<world>"]` with `will be updated in-place`, and `0 to destroy`. Stop if a host shows `must be replaced`.
4. Apply with the plan's digest. The hosts are now on without a game, and the [idle stop](idle-stop.md) cannot stop them. Its alarm may email the maintainer within ten minutes, and again when it clears. Ignore both. The idle stop does not need a pause.
5. Stop each world with the [Server control workflow](cloud-controls.md#the-server-control-workflow) and `nobody_playing` ticked. The Launcher refuses that stop until the host has been up for ten minutes.
6. Start each world and join it from Java and from Bedrock.

To go back, make the same change with the old type.

## Cost review

The design's Oregon planning inputs remain estimates to revalidate in #7: `m9g.large` $0.0978/running hour, gp3 $0.08/GB-month, public IPv4 $0.005/hour, and an illustrative 10 GB average backup footprint. For a 730-hour month, each world host's root disk at the default 20 GiB is about $1.60 whether or not the world is played, $4.80 for three worlds. Each GiB more or less changes that by $0.08 a host, $0.24 for three ([resize](#resize-the-world-hosts-root-disks)). On top of the disks, each running world adds its own compute and public IPv4 by the hour. The public IPv4 address bills only while a host runs: with compute, that adds $4.11–$10.28 for 40–100 running hours of one host. With the disks above, a month of 40–100 world-hours in all is approximately $8.91–$15.08, **before S3 storage/versions/requests, traffic, taxes, monitoring, and temporary recovery resources**. An Elastic IP would instead bill about $3.65 every month, running or not. The hostnames' Cloudflare DNS is on the free plan. Retained resources continue billing when EC2 is stopped. Long-lived current recovery points and noncurrent versions count toward S3 usage; actual storage can exceed the example.

Reprice the exact region, instance/AMI, storage, public IPv4, AWS Budgets notification configuration, account allowances, and recovery test resources at deployment using [EC2 pricing](https://aws.amazon.com/ec2/pricing/on-demand/), [EBS pricing](https://aws.amazon.com/ebs/pricing/), [VPC pricing](https://aws.amazon.com/vpc/pricing/), and [S3 pricing](https://aws.amazon.com/s3/pricing/). Rates here are review inputs, not a bill forecast. The budget recipient remains a required private input; budget notifications can be delayed and do not cap spending.

## Evidence limits

`check` validates formatting, shell lint/syntax, Python syntax and behavioral tests, both OpenTofu roots, and mocked plan assertions without a remote backend or AWS credentials. The first-boot script tests replace only the operating-system boundary. Source-policy checks cover lifecycle safeguards that mocked plans do not expose. No check applies infrastructure or starts Minecraft.

#7 must prove effective IAM, approved AMI prerequisites, backend locking/migration, actual plan/apply, attachment/device discovery, SSM, network reachability, AWS capacity and the budget recipient. #8 proved persistence, host replacement and isolated recovery on 2026-10-03 on the earlier Compose stack ([#8](https://github.com/CraigDevJohnson/minecraft/issues/8)); the family host's proof was its [acceptance](crafty.md#acceptance), and each world host's is its [proof run](worlds.md#the-proof-run-for-a-world), not yet run. The first real plan with the world hosts, the account's on-demand vCPU quota for three more `m7g.large` hosts, and a world host's first boot are unproven until the [first Deploy](worlds.md#the-first-deploy). Craig resolved #9's console and family testing requirements on 2026-10-03; see the [current acceptance record](family-device-validation.md). That decision is separate from these technical proofs; green offline tests or PR CI do not establish live infrastructure or recovery outcomes.
