import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]

PLAN_OUTPUT = """data.aws_caller_identity.current: Reading...
data.aws_caller_identity.current: Read complete after 0s [id=111122223333]
aws_s3_bucket.backups: Refreshing state... [id=private-bucket-name]
aws_iam_role.launcher: Refreshing state... [id=minecraft-family-launcher]

OpenTofu will perform the following actions:

  # aws_iam_role.launcher will be updated in-place
  ~ resource "aws_iam_role" "launcher" {
        name                  = "minecraft-family-launcher"
      ~ assume_role_policy    = jsonencode({"private": "input"})
    }

Plan: 0 to add, 1 to change, 0 to destroy.
"""

APPLY_OUTPUT = """aws_iam_role.launcher: Modifying... [id=minecraft-family-launcher]
aws_iam_role.launcher: Still modifying... [id=minecraft-family-launcher, 10s elapsed]
aws_iam_role.launcher: Modifications complete after 12s [id=minecraft-family-launcher]

Apply complete! Resources: 0 added, 1 changed, 0 destroyed.
"""

# What `tofu show -json` answers for the saved plan: private values that must never reach the log.
SHOW_OUTPUT = {"resource_changes": [
    {"address": "aws_iam_role.launcher", "change": {"actions": ["update"], "before": {"name": "minecraft-family-launcher"},
                                                    "after": {"name": "minecraft-family-launcher", "assume_role_policy": "private-policy"}}},
    {"address": "aws_s3_bucket.backups", "change": {"actions": ["no-op"], "before": {"bucket": "private-bucket-name"},
                                                    "after": {"bucket": "private-bucket-name"}}},
]}

FAKE_TOFU = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_TOFU_LOG"
for argument in "$@"; do
  case "$argument" in
  init) exit 0 ;;
  plan) cat "$FAKE_PLAN_OUTPUT"; exit 0 ;;
  show) cat "$FAKE_SHOW_OUTPUT"; exit "$FAKE_SHOW_EXIT" ;;
  apply) cat "$FAKE_APPLY_OUTPUT"; exit 0 ;;
  esac
done
exit 3
"""


def world(name, state, *actions):
    before = {"instance_state": state, "id": "private-instance-id"}
    after = None if actions == ("delete",) else before
    return {"address": f'aws_instance.world["{name}"]',
            "change": {"actions": list(actions) or ["no-op"], "before": before, "after": after}}


class DeployTofuSummaryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="deploy-tofu-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        (self.root / "scripts").mkdir()
        shutil.copy(ROOT / "scripts" / "deploy_tofu.sh", self.root / "scripts" / "deploy_tofu.sh")
        shutil.copy(ROOT / "scripts" / "plan_digest.py", self.root / "scripts" / "plan_digest.py")
        (self.root / "infra").mkdir()
        tofu = self.root / ".tools" / "bin" / "tofu"
        tofu.parent.mkdir(parents=True)
        tofu.write_text(FAKE_TOFU)
        tofu.chmod(tofu.stat().st_mode | stat.S_IXUSR)
        self.deploy_dir = self.root / "deploy"
        (self.deploy_dir / "packages").mkdir(parents=True)
        for name in ["deployment.tfvars", "backend.hcl", "packages/launcher.zip", "packages/idle-stop.zip"]:
            (self.deploy_dir / name).write_text("private\n")
        (self.root / "plan.txt").write_text(PLAN_OUTPUT)
        (self.root / "apply.txt").write_text(APPLY_OUTPUT)
        self.digest = self.write_plan()

    def write_plan(self, *changes):
        plan = json.dumps({"resource_changes": SHOW_OUTPUT["resource_changes"] + list(changes)})
        (self.root / "show.json").write_text(plan)
        return subprocess.run(["python3", str(ROOT / "scripts" / "plan_digest.py")], input=plan,
                              capture_output=True, text=True, check=True).stdout.strip()

    def run_script(self, mode, approved="", code=0, allow="false", show_exit=0):
        summary = self.root / "summary.md"
        summary.write_text("")
        (self.root / "tofu.log").write_text("")
        env = dict(os.environ, DEPLOY_DIR=str(self.deploy_dir), GITHUB_STEP_SUMMARY=str(summary),
                   FAKE_TOFU_LOG=str(self.root / "tofu.log"), FAKE_PLAN_OUTPUT=str(self.root / "plan.txt"),
                   FAKE_APPLY_OUTPUT=str(self.root / "apply.txt"), FAKE_SHOW_OUTPUT=str(self.root / "show.json"),
                   APPROVED_PLAN=approved, ALLOW_RUNNING_WORLDS=allow, FAKE_SHOW_EXIT=str(show_exit))
        completed = subprocess.run(["bash", str(self.root / "scripts" / "deploy_tofu.sh"), mode],
                                   capture_output=True, text=True, env=env, check=False)
        self.assertEqual(completed.returncode, code, completed.stderr)
        return completed.stdout + completed.stderr, summary.read_text(), (self.root / "tofu.log").read_text()

    def test_plan_summary_keeps_headers_and_totals_without_ids_or_values(self):
        output, summary, calls = self.run_script("plan")
        for shown in ["## OpenTofu plan", "  # aws_iam_role.launcher will be updated in-place",
                      "aws_s3_bucket.backups: Refreshing state...", "data.aws_caller_identity.current: Read complete after 0s",
                      "Plan: 0 to add, 1 to change, 0 to destroy."]:
            self.assertIn(shown, summary)
            self.assertIn(shown, output)
        for hidden in ["[id=", "private-bucket-name", "111122223333", "assume_role_policy", "private\": \"input", "private-policy"]:
            self.assertNotIn(hidden, summary)
            self.assertNotIn(hidden, output)
        self.assertNotIn("apply", calls.replace("-var-file", ""))
        # The plan's identity, which an apply run must be given.
        self.assertRegex(self.digest, r"^[0-9a-f]{16}$")
        self.assertIn(f"Plan digest: `{self.digest}`", summary)
        self.assertIn(f"mode `apply` and plan `{self.digest}`", summary)
        self.assertIn("No world hosts in this plan.", summary)

    def test_apply_needs_the_digest_of_the_plan_craig_read(self):
        _, _, calls = self.run_script("apply", code=1)
        self.assertEqual(calls, "", "nothing may run without an approved plan")
        _, summary, calls = self.run_script("apply", approved="0123456789abcdef", code=1)
        self.assertIn(" plan ", calls)
        self.assertNotIn(" apply ", calls)
        self.assertIn("Nothing was applied", summary)
        self.assertIn(f"mode `apply` and plan `{self.digest}`", summary)
        self.assertNotIn("## OpenTofu apply", summary)

    def test_apply_rechecks_unchanged_hosts_after_approval(self):
        approved = self.write_plan(world("survival", "stopped"))
        _, summary, _ = self.run_script("plan")
        self.assertIn(f"Plan digest: `{approved}`", summary)
        self.assertIn("survival: stopped", summary)

        for state in ("pending", "running", "stopping"):
            with self.subTest(state=state):
                self.assertEqual(approved, self.write_plan(world("survival", state)))
                output, summary, calls = self.run_script("apply", approved, code=1)
                self.assertNotIn(" apply ", calls)
                self.assertIn(f"survival: {state}", summary)
                self.assertIn("Nothing was applied", summary)
                self.assertRegex(output, r"::error::.*survival")

        self.write_plan(world("survival", "stopped"))
        _, summary, calls = self.run_script("apply", approved)
        self.assertIn(" apply ", calls)
        self.assertNotIn("allow_running_worlds", summary)

    def test_plan_lists_all_hosts_and_refusal_names_only_the_blockers(self):
        replacement = dict(world("winter-2", "running", "delete", "create"),
                           mode="managed", type="aws_instance", name="world", index="winter-2")
        replacement["change"]["after"] = {"instance_state": "stopped"}
        missing = {"address": 'aws_instance.world["adventure"]', "change": {"actions": ["delete"], "before": {}}}
        approved = self.write_plan(replacement, missing, world("creative", "stopping", "update"),
                                   world("survival", "stopped"), world("invalid", "private-value"))
        output, summary, calls = self.run_script("plan", allow="true")
        self.assertNotIn(" apply ", calls)
        for row in ["winter-2: running", "adventure: unknown", "creative: stopping", "survival: stopped", "invalid: unknown"]:
            self.assertIn(row, summary)
        self.assertNotIn("allow_running_worlds", summary)
        self.assertNotIn("private-", output + summary)

        output, summary, calls = self.run_script("apply", approved, code=1)
        self.assertNotIn(" apply ", calls)
        for name in ["winter-2", "adventure", "creative", "invalid"]:
            self.assertRegex(output, f"::error::.*{name}")
        self.assertNotRegex(output, r"::error::.*survival")
        self.assertNotIn("private-", output + summary)

    def test_stopped_hosts_and_new_worlds_can_apply(self):
        new = {"address": 'aws_instance.world["frontier"]',
               "change": {"actions": ["create"], "before": None, "after": {"instance_state": "running"}}}
        other = dict(world("other", "running"), address='module.other.aws_instance.world["other"]')
        approved = self.write_plan(world("creative", "stopped", "create", "delete"), new, other)
        _, summary, calls = self.run_script("apply", approved)
        self.assertIn(" apply ", calls)
        self.assertIn("creative: stopped", summary)
        self.assertIn("frontier: new", summary)
        self.assertNotIn("other", summary)

    def test_override_skips_only_the_world_check(self):
        approved = self.write_plan(world("creative", "running", "update"), world("adventure", None))
        _, summary, calls = self.run_script("apply", self.digest, code=1, allow="true")
        self.assertNotIn(" apply ", calls)
        self.assertIn("Nothing was applied", summary)
        self.assertNotIn("allow_running_worlds", summary)
        _, _, calls = self.run_script("apply", approved, code=1, allow="yes")
        self.assertEqual(calls, "")

        _, summary, calls = self.run_script("apply", approved, allow="true")
        self.assertIn(" apply ", calls)
        self.assertIn("creative: running", summary)
        self.assertIn("adventure: unknown", summary)
        self.assertRegex(summary, r"\*\*.*allow_running_worlds.*\*\*")

    def test_override_cannot_apply_an_unreadable_plan(self):
        invalid = world("private-id!", "running")
        mismatched = dict(world("creative", "running"), index="survival")
        for host in (None, invalid, mismatched):
            with self.subTest(host=host):
                if host is None:
                    (self.root / "show.json").write_text("{")
                else:
                    self.assertEqual(self.write_plan(host), self.digest)
                output, summary, calls = self.run_script("apply", self.digest, code=1, allow="true")
                self.assertNotIn(" apply ", calls)
                self.assertIn("could not be read", output)
                self.assertNotIn("private-id", output + summary)

    def test_a_stopped_host_cannot_hide_an_older_running_host(self):
        old = dict(world("survival", "running", "delete"), deposed="00000001")
        approved = self.write_plan(old, world("survival", "stopped"))
        output, _, calls = self.run_script("apply", approved, code=1)
        self.assertNotIn(" apply ", calls)
        self.assertRegex(output, r"::error::.*survival.*running")

    def test_failed_show_blocks_even_if_it_prints_a_valid_plan(self):
        _, _, calls = self.run_script("apply", self.digest, code=1, allow="true", show_exit=1)
        self.assertNotIn(" apply ", calls)

    def test_apply_summary_strips_ids_from_progress_lines(self):
        output, summary, calls = self.run_script("apply", approved=self.digest)
        for shown in ["## OpenTofu plan", "## OpenTofu apply", "aws_iam_role.launcher: Modifying...",
                      "aws_iam_role.launcher: Still modifying...", "aws_iam_role.launcher: Modifications complete after 12s",
                      "Apply complete! Resources: 0 added, 1 changed, 0 destroyed."]:
            self.assertIn(shown, summary)
        for hidden in ["[id=", "minecraft-family-launcher", "10s elapsed", "private-bucket-name"]:
            self.assertNotIn(hidden, summary)
            self.assertNotIn(hidden, output)
        self.assertIn(" apply ", calls)


if __name__ == "__main__":
    unittest.main()
