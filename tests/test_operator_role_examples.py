"""Guard the reviewed operator-role and host-boundary examples against privilege regressions."""

from fnmatch import fnmatchcase
import json
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "docs/operations/operator-role"
ACCOUNT = "123456789012"
REGION = "us-west-2"
ROLE_PREFIX = "example-prefix-"
BOUNDARY_ARN = f"arn:aws:iam::{ACCOUNT}:policy/example-host-boundary"
BOUNDARY_SENSITIVE_ACTIONS = [
    "iam:CreateRole",
    "iam:PutRolePolicy",
    "iam:DeleteRolePolicy",
    "iam:AttachRolePolicy",
    "iam:DetachRolePolicy",
    "iam:PutRolePermissionsBoundary",
]
BOUNDARY_POLICY_CHANGES = [
    "iam:CreatePolicyVersion",
    "iam:DeletePolicy",
    "iam:DeletePolicyVersion",
    "iam:SetDefaultPolicyVersion",
]
EC2_SECURITY_SETTINGS = [
    "ec2:DisableEbsEncryptionByDefault",
    "ec2:ModifyEbsDefaultKmsKeyId",
    "ec2:ResetEbsDefaultKmsKeyId",
    "ec2:DisableSnapshotBlockPublicAccess",
    "ec2:DisableImageBlockPublicAccess",
    "ec2:EnableSerialConsoleAccess",
    "ec2:ModifySnapshotAttribute",
    "ec2:ModifyImageAttribute",
    "ec2:ModifyInstanceMetadataDefaults",
    "ec2:ModifyVpcBlockPublicAccessOptions",
    "ec2:DisableAllowedImagesSettings",
    "ec2:DeleteFlowLogs",
    "ec2:CreateNetworkInterfacePermission",
    "ec2:EnableAllowedImagesSettings",
    "ec2:ReplaceImageCriteriaInAllowedImagesSettings",
    "ec2:CreateVpcBlockPublicAccessExclusion",
    "ec2:ModifyVpcBlockPublicAccessExclusion",
    "ec2:DeleteVpcBlockPublicAccessExclusion",
]
HOST_POLICY_SOURCES = [ROOT / "infra/iam.tf"]
FUNCTION_POLICY_SOURCES = [ROOT / "infra/launcher.tf", ROOT / "infra/idle-stop.tf"]


def statements(name):
    return json.loads((EXAMPLES / f"{name}.json.example").read_text())["Statement"]


def as_list(value):
    return value if isinstance(value, list) else [value]


def matches(patterns, value):
    return any(fnmatchcase(value.lower(), pattern.lower()) for pattern in as_list(patterns))


def covers(statement, action, resource="*"):
    return matches(statement["Action"], action) and (resource == "*" or matches(statement["Resource"], resource))


def unconditionally_denied(policy, action, resource):
    return any(s["Effect"] == "Deny" and "Condition" not in s and covers(s, action, resource) for s in policy)


def host_policy_actions(path):
    """Read Action lists from formatter-normalized aws_iam_role_policy blocks, not arbitrary HCL."""
    actions = set()
    blocks = re.findall(r'^resource "aws_iam_role_policy" "[^"]+" \{\n(.*?)^\}', path.read_text(), re.M | re.S)
    for body in blocks:
        if "NotAction" in body:
            raise AssertionError(f"{path.name} uses NotAction, which this guard cannot bound")
        for value in re.findall(r'\bAction\s*=\s*(\[[^\]]*\]|"[^"]*")', body):
            actions.update(re.findall(r'"([^"]+)"', value))
    return blocks, actions


class OperatorRoleExampleTests(unittest.TestCase):
    def setUp(self):
        self.permissions = statements("permissions")
        self.boundary = statements("host-boundary")

    def test_sessions_allow_only_the_named_shell_and_private_forwarding_documents(self):
        documents = {resource for statement in self.permissions if statement['Effect'] == 'Allow'
                     and matches(statement['Action'], 'ssm:StartSession')
                     for resource in as_list(statement['Resource']) if ':document/' in resource}
        self.assertEqual(documents, {f'arn:aws:ssm:{REGION}:{ACCOUNT}:document/SSM-SessionManagerRunShell',
                                     f'arn:aws:ssm:{REGION}::document/AWS-StartPortForwardingSession'})

    def test_examples_are_explicit_allow_or_deny_documents(self):
        for name, policy in [("permissions", self.permissions), ("host-boundary", self.boundary)]:
            for statement in policy:
                with self.subTest(policy=name, sid=statement.get("Sid")):
                    self.assertIn(statement["Effect"], ("Allow", "Deny"))
                    self.assertIn("Action", statement)
                    self.assertIn("Resource", statement)
                    self.assertNotIn("NotAction", statement)
                    self.assertNotIn("NotResource", statement)

    def test_role_permission_changes_require_the_host_boundary(self):
        granted = set()
        for statement in self.permissions:
            if statement["Effect"] != "Allow":
                continue
            for action in BOUNDARY_SENSITIVE_ACTIONS:
                if matches(statement["Action"], action):
                    granted.add(action)
                    with self.subTest(sid=statement.get("Sid"), action=action):
                        condition = statement.get("Condition", {}).get("StringEquals", {})
                        self.assertEqual(condition.get("iam:PermissionsBoundary"), BOUNDARY_ARN)
        self.assertEqual(granted, set(BOUNDARY_SENSITIVE_ACTIONS))

    def test_boundaries_can_never_be_removed_or_rewritten(self):
        for role in [f"arn:aws:iam::{ACCOUNT}:role/{ROLE_PREFIX}host", f"arn:aws:iam::{ACCOUNT}:role/unrelated"]:
            self.assertTrue(unconditionally_denied(self.permissions, "iam:DeleteRolePermissionsBoundary", role))
        for action in BOUNDARY_POLICY_CHANGES:
            with self.subTest(action=action):
                self.assertTrue(unconditionally_denied(self.permissions, action, BOUNDARY_ARN))

    def test_boundary_policy_is_named_outside_the_role_prefix(self):
        name = BOUNDARY_ARN.rsplit("/", 1)[1]
        self.assertFalse(name.lower().startswith(ROLE_PREFIX))
        role_scopes = {
            resource
            for statement in self.permissions
            if statement["Effect"] == "Allow" and matches(statement["Action"], "iam:CreateRole")
            for resource in as_list(statement["Resource"])
        }
        self.assertEqual(role_scopes, {f"arn:aws:iam::{ACCOUNT}:role/{ROLE_PREFIX}*"})
        for statement in self.permissions:
            if statement["Effect"] == "Allow" and any(action.lower().startswith("iam:") for action in as_list(statement["Action"])):
                with self.subTest(sid=statement.get("Sid")):
                    self.assertFalse(matches(statement["Resource"], BOUNDARY_ARN))

    def test_boundary_allows_every_action_the_host_and_recovery_policies_grant(self):
        for path in HOST_POLICY_SOURCES:
            blocks, actions = host_policy_actions(path)
            self.assertGreaterEqual(len(blocks), 2, path)
            self.assertTrue(
                {"ssm:UpdateInstanceInformation", "ssmmessages:OpenDataChannel", "s3:GetObject", "s3:ListBucket"} <= actions,
                path,
            )
            for action in sorted(actions):
                with self.subTest(source=path.name, action=action):
                    self.assertRegex(action, r"^(ssm|ssmmessages|s3):[A-Za-z]+$")
                    self.assertTrue(any(s["Effect"] == "Allow" and covers(s, action) for s in self.boundary))
                    self.assertFalse(any(s["Effect"] == "Deny" and covers(s, action) for s in self.boundary))

    def test_launcher_boundary_allows_every_action_the_function_policies_grant(self):
        # The launcher and the idle stop reach the world hosts and their per-world records inside the boundary
        # the administrator already created, which scopes by the Project tag and the resource prefix.
        boundary = statements("launcher-boundary")
        for path in FUNCTION_POLICY_SOURCES:
            blocks, actions = host_policy_actions(path)
            self.assertEqual(len(blocks), 1, path)
            self.assertTrue({"ec2:StopInstances", "ssm:SendCommand", "ssm:PutParameter"} <= actions, path)
            for action in sorted(actions):
                with self.subTest(source=path.name, action=action):
                    self.assertTrue(any(s["Effect"] == "Allow" and covers(s, action) for s in boundary))

    def test_launcher_boundary_reads_only_goal_snapshots_in_its_account(self):
        reads = [s for s in statements("launcher-boundary") if s["Effect"] == "Allow" and covers(s, "s3:GetObject")]
        self.assertEqual(len(reads), 1)
        self.assertEqual(reads[0]["Condition"], {"StringEquals": {"s3:ResourceAccount": ACCOUNT}})
        prefix = "arn:aws:s3:::example-prefix-backups/instances/survival/"
        self.assertTrue(covers(reads[0], "s3:GetObject", prefix + "readings/20261221T010000Z.json"))
        for suffix in ("crafty/20261221T010000Z.tar.gz", "crafty/keep/20261221T010000Z.tar.gz",
                       "readings/other.json", "readings/20261221T010000Z.json.sha256"):
            self.assertFalse(covers(reads[0], "s3:GetObject", prefix + suffix), suffix)

    def test_launcher_boundary_deletes_only_kept_archives_in_its_account(self):
        boundary = statements("launcher-boundary")
        deletes = [s for s in boundary if s["Effect"] == "Allow" and any(covers(s, a) for a in (
            "s3:DeleteObject", "s3:DeleteObjectVersion"))]
        self.assertEqual([as_list(s["Action"]) for s in deletes], [["s3:DeleteObject"]])
        self.assertEqual(deletes[0]["Resource"], "arn:aws:s3:::example-prefix-*/instances/*/crafty/keep/*")
        self.assertEqual(deletes[0]["Condition"], {"StringEquals": {"s3:ResourceAccount": ACCOUNT}})
        prefix = "arn:aws:s3:::example-prefix-backups/instances/survival/"
        for name in ("20261221T010000Z.tar.gz", "20261221T010000Z.tar.gz.sha256"):
            self.assertTrue(covers(deletes[0], "s3:DeleteObject", prefix + "crafty/keep/" + name))
            self.assertFalse(covers(deletes[0], "s3:DeleteObject", prefix + "crafty/" + name))
        for other in (prefix + "readings/20261221T010000Z.json", "arn:aws:s3:::example-prefix-backups/inputs/keep/x",
                      "arn:aws:s3:::other-backups/instances/survival/crafty/keep/20261221T010000Z.tar.gz"):
            self.assertFalse(covers(deletes[0], "s3:DeleteObject", other), other)

    def test_boundary_bucket_access_stays_in_the_deployment_account(self):
        bucket_statements = [s for s in self.boundary if any(a.startswith("s3:") for a in as_list(s["Action"]))]
        self.assertGreaterEqual(len(bucket_statements), 2)
        for statement in bucket_statements:
            with self.subTest(sid=statement.get("Sid")):
                self.assertEqual(statement.get("Condition"), {"StringEquals": {"s3:ResourceAccount": ACCOUNT}})

    def test_ec2_account_security_settings_and_sharing_are_denied(self):
        for action in EC2_SECURITY_SETTINGS:
            with self.subTest(action=action):
                self.assertTrue(
                    any(
                        s["Effect"] == "Deny" and "Condition" not in s and s["Resource"] == "*" and matches(s["Action"], action)
                        for s in self.permissions
                    )
                )

    def test_wildcard_resource_grants_are_limited_to_the_deployment_region(self):
        wildcard = [s for s in self.permissions if s["Effect"] == "Allow" and "*" in as_list(s["Resource"])]
        self.assertTrue(any(covers(s, "cloudtrail:LookupEvents") for s in wildcard))
        for statement in wildcard:
            with self.subTest(sid=statement.get("Sid")):
                self.assertEqual(statement.get("Condition", {}).get("StringEquals", {}).get("aws:RequestedRegion"), REGION)

    def test_sessions_can_be_resumed_or_ended_only_by_their_starting_role_session(self):
        for action in ["ssm:TerminateSession", "ssm:ResumeSession"]:
            grants = [s for s in self.permissions if s["Effect"] == "Allow" and matches(s["Action"], action)]
            self.assertTrue(grants, action)
            for statement in grants:
                with self.subTest(action=action, sid=statement.get("Sid")):
                    self.assertEqual(
                        statement.get("Condition"),
                        {"StringLike": {"ssm:resourceTag/aws:ssmmessages:session-id": ["${aws:userid}*"]}},
                    )


if __name__ == "__main__":
    unittest.main()
