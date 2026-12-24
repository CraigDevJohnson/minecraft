"""Guard lifecycle/source guarantees that a creation-only mock plan cannot expose."""

from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
INFRA = ROOT / "infra"


def resource_blocks(directory):
    """Read formatter-normalized top-level resource blocks, not arbitrary HCL."""
    blocks = {}
    for path in directory.glob("*.tf"):
        text = path.read_text()
        for kind, name, body in re.findall(
            r'^resource "([^"]+)" "([^"]+)" \{\n(.*?)^\}', text, re.M | re.S
        ):
            blocks[f"{kind}.{name}"] = body
    return blocks


class ProtectedInfrastructurePolicyTests(unittest.TestCase):
    def test_the_family_host_is_retired(self):
        # The family host, its data disk and its two old records were removed once the worlds were proven
        # (docs/operations/worlds.md#the-family-hosts-retirement); nothing may bring them back.
        source = "\n".join(path.read_text() for path in INFRA.glob("*.tf"))
        for address in ("aws_instance.host", "aws_ebs_volume.data", "aws_volume_attachment.data",
                        "aws_ssm_parameter.launcher_state", "aws_ssm_parameter.idle_stop_state"):
            with self.subTest(address=address):
                self.assertNotRegex(source, r"\b%s\b" % re.escape(address))
        self.assertFalse(any(name.startswith(("aws_ebs_volume.", "aws_volume_attachment.")) for name in resource_blocks(INFRA)))
        for name in ("data_filesystem_uuid", "data_volume_size_gib", "instance_ids"):
            with self.subTest(variable=name):
                self.assertNotIn(f'variable "{name}"', (INFRA / "variables.tf").read_text())
        for path in ("scripts/host-bootstrap.sh.tftpl", "scripts/minecraft_storage.py", "scripts/install_crafty.sh", "scripts/minecraft_host.py"):
            with self.subTest(path=path):
                self.assertFalse((ROOT / path).exists())

    def test_the_world_hosts_boot_the_exact_looked_up_ami(self):
        source = (INFRA / 'host.tf').read_text()
        self.assertNotRegex(source, r'\bcount\s*=')
        self.assertRegex(source, r'data "aws_ami" "host"')
        self.assertRegex(resource_blocks(INFRA)['aws_instance.world'], r'ami\s*=\s*data\.aws_ami\.host\.id')

    def test_retained_resources_refuse_destroy(self):
        main = resource_blocks(INFRA)
        state = resource_blocks(INFRA / "state-bootstrap")
        protected = {
            name: body
            for name, body in main.items()
            if name.startswith("aws_s3_")
        }
        protected.update(state)
        self.assertIn("aws_s3_bucket.backups", protected)
        self.assertIn("aws_s3_bucket.state", protected)
        for name, body in protected.items():
            with self.subTest(resource=name):
                self.assertRegex(body, r"lifecycle\s*\{\s*prevent_destroy\s*=\s*true\s*\}")

    def test_auto_assigned_public_ip_does_not_force_host_replacement(self):
        # EC2 releases an auto-assigned address when the host stops, and the provider then
        # reads associate_public_ip_address=false. Without ignore_changes every plan taken
        # while the host is stopped, which is most of the time, would replace it.
        body = resource_blocks(INFRA)["aws_instance.world"]
        self.assertRegex(body, r"associate_public_ip_address\s*=\s*true")
        self.assertRegex(body, r"lifecycle\s*\{[^}]*ignore_changes\s*=\s*\[\s*associate_public_ip_address\s*\]")

    def test_no_root_declares_an_elastic_ip(self):
        # An allocated address bills all month; the hosts use an address billed only while running.
        for root in (INFRA, INFRA / "state-bootstrap"):
            with self.subTest(root=root.name):
                source = "\n".join(path.read_text() for path in root.glob("*.tf"))
                self.assertNotRegex(source, r"\baws_eip(?:_association)?\b")
        self.assertRegex(resource_blocks(INFRA)["aws_subnet.public"], r"map_public_ip_on_launch\s*=\s*false")

    def test_host_launch_waits_for_its_internet_route(self):
        # The address exists from first boot, so cloud-init reaches packages and SSM at once;
        # the Elastic IP association used to order this after the route.
        self.assertRegex(resource_blocks(INFRA)["aws_instance.world"], r"depends_on\s*=\s*\[[^\]]*\baws_route\.internet\b[^\]]*\baws_route_table_association\.public\b")

    def test_storage_identity_has_no_dependency_on_replaceable_compute(self):
        for directory in [INFRA, INFRA / "state-bootstrap"]:
            for name, body in resource_blocks(directory).items():
                if name.startswith("aws_s3_"):
                    with self.subTest(resource=name):
                        self.assertNotRegex(
                            body,
                            r"\b(?:aws_instance|aws_volume_attachment|aws_eip_association|aws_iam_instance_profile)\.",
                        )
                        self.assertNotRegex(body, r"\breplace_triggered_by\b")
        state_source = "\n".join(path.read_text() for path in (INFRA / "state-bootstrap").glob("*.tf"))
        self.assertNotRegex(state_source, r'\bmodule\s+"|\baws_instance\.')

    def test_a_world_host_keeps_its_world_on_its_own_root_disk(self):
        # A world host has no data disk (ADR 0009), and no other EBS volume is declared.
        blocks = resource_blocks(INFRA)
        world = blocks["aws_instance.world"]
        self.assertNotRegex(world, r"\bebs_block_device\s*\{")
        self.assertNotRegex(world, r"\binstance_market_options\s*\{")
        self.assertNotRegex(world, r"\bkey_name\s*=")
        self.assertRegex(world, r'instance_initiated_shutdown_behavior\s*=\s*"stop"')
        self.assertFalse(any(name.startswith(("aws_ebs_volume.", "aws_volume_attachment.")) for name in blocks))
        self.assertNotIn("aws_ebs_volume", (INFRA / "network.tf").read_text())

    def test_a_world_host_boots_the_reviewed_ami_and_holds_nothing_of_the_server_content(self):
        # Its user data carries the world's id, the bucket, the region, the AWS CLI installer and the host
        # generation only, so a change to the pinned server content never replaces a host.
        world = resource_blocks(INFRA)["aws_instance.world"]
        self.assertRegex(world, r"ami\s*=\s*data\.aws_ami\.host\.id")
        self.assertRegex(world, r'user_data_base64\s*=\s*base64gzip\(join\("", \[templatefile\(')
        self.assertIn("../scripts/world-bootstrap.sh.tftpl", world)
        self.assertIn("../scripts/install_aws_cli.sh", world)
        self.assertNotIn("server.json", world)
        self.assertNotIn("minecraft_storage", world)
        self.assertNotRegex(world, r"\bdata_volume_id\b|\bdata_filesystem_uuid\b")

    def test_only_separate_game_rules_can_introduce_ingress(self):
        blocks = resource_blocks(INFRA)
        self.assertEqual(
            {name for name in blocks if name.startswith("aws_security_group.")},
            {"aws_security_group.host"},
        )
        self.assertEqual(
            {name for name in blocks if "ingress" in name or name.startswith("aws_security_group_rule.")},
            {"aws_vpc_security_group_ingress_rule.game"},
        )
        self.assertNotRegex(blocks["aws_security_group.host"], r"\bingress\s*(?:=|\{)")

    def test_host_cannot_gain_static_credentials_or_extra_policies(self):
        blocks = resource_blocks(INFRA)
        role_policies = {name: body for name, body in blocks.items() if name.startswith("aws_iam_role_policy.")}
        self.assertEqual(
            {name for name, body in role_policies.items() if re.search(r"\brole\s*=\s*aws_iam_role\.host\.", body)},
            {"aws_iam_role_policy.ssm", "aws_iam_role_policy.backups"},
        )
        # The only other inline policies belong to the separate idle-stop and launcher function roles, never the host.
        self.assertEqual(set(role_policies), {"aws_iam_role_policy.ssm", "aws_iam_role_policy.backups", "aws_iam_role_policy.idle_stop", "aws_iam_role_policy.launcher"})
        self.assertRegex(role_policies["aws_iam_role_policy.idle_stop"], r"\brole\s*=\s*aws_iam_role\.idle_stop\[0\]\.id\b")
        self.assertRegex(role_policies["aws_iam_role_policy.launcher"], r"\brole\s*=\s*aws_iam_role\.launcher\[each\.key\]\.id\b")
        self.assertFalse(
            any(name.startswith(("aws_iam_access_key.", "aws_iam_role_policy_attachment.", "aws_iam_policy_attachment.")) for name in blocks)
        )

    def test_state_backends_require_encryption_and_native_locking(self):
        for path in [INFRA / "versions.tf", INFRA / "state-bootstrap/remote-backend.tf.example"]:
            with self.subTest(path=path.name):
                source = path.read_text()
                self.assertRegex(source, r'backend\s+"s3"\s*\{')
                self.assertRegex(source, r"\bencrypt\s*=\s*true\b")
                self.assertRegex(source, r"\buse_lockfile\s*=\s*true\b")

    def test_no_age_expiration_of_current_backups_or_state(self):
        backup_lifecycle = resource_blocks(INFRA)["aws_s3_bucket_lifecycle_configuration.backups"]
        # One whole-bucket rule never expires a current object; the only expiry is each world's own goal readings.
        self.assertEqual(len(re.findall(r"(?m)^  rule \{", backup_lifecycle)), 1)
        whole_bucket = re.search(r"(?m)^  rule \{.*?^  \}", backup_lifecycle, re.S).group(0)
        self.assertRegex(whole_bucket, r"noncurrent_version_expiration\s*\{\s*noncurrent_days\s*=\s*14")
        self.assertNotRegex(whole_bucket, r"(?<![a-z_])expiration\s*\{")
        dynamic_rules = re.findall(r'(?m)^  dynamic "rule" \{.*?^  \}', backup_lifecycle, re.S)
        self.assertEqual(len(dynamic_rules), 2)
        for rule in dynamic_rules:
            self.assertIn("for_each = toset(local.world_ids)", rule)
            self.assertRegex(rule, r'prefix\s*=\s*"instances/\$\{rule\.value\}/readings/"')
        self.assertRegex(dynamic_rules[0], r"expiration\s*\{\s*days\s*=\s*120\s*\}")
        self.assertRegex(dynamic_rules[1], r"expiration\s*\{\s*expired_object_delete_marker\s*=\s*true\s*\}")
        self.assertFalse(
            any(name.startswith("aws_s3_bucket_lifecycle_configuration.") for name in resource_blocks(INFRA / "state-bootstrap"))
        )

    def test_host_permission_boundary_grants_no_object_version_reads(self):
        import json
        boundary = json.loads((ROOT / "docs/operations/operator-role/host-boundary.json.example").read_text())
        actions = {action for statement in boundary["Statement"] for action in statement["Action"]}
        self.assertNotIn("s3:GetObjectVersion", actions)
        self.assertNotIn("s3:ListBucketVersions", actions)

    def test_deployment_outputs_are_private(self):
        self.assertRegex(
            (INFRA / "outputs.tf").read_text(),
            r'(?s)output "deployment" \{.*?sensitive\s*=\s*true',
        )


if __name__ == "__main__":
    unittest.main()
