from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class InfrastructureValidationTests(unittest.TestCase):
    def test_validation_ignores_inherited_cli_configuration(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            fixture = Path(directory)
            (fixture / "scripts").mkdir()
            shutil.copy2(ROOT / "scripts/check.sh", fixture / "scripts/check.sh")
            shutil.copy2(ROOT / "scripts/validate_infra.py", fixture / "scripts/validate_infra.py")
            (fixture / ".tools/bin").mkdir(parents=True)
            (fixture / ".tools/bin/tofu").symlink_to(ROOT / ".tools/bin/tofu")
            (fixture / "infra").mkdir()
            (fixture / "infra/main.tf").write_text("terraform {}\n")
            state_root = fixture / "infra/state-bootstrap"
            state_root.mkdir()
            (state_root / "main.tf").write_text("terraform {}\n")
            private_files = {
                fixture / "infra/private.auto.tfvars": "invalid private input {",
                fixture / "infra/override.tf": "invalid private override {",
                fixture / "infra/terraform.tfstate": "private state sentinel",
                fixture / "infra/.terraform/terraform.tfstate": "private backend sentinel",
                state_root / "private.auto.tfvars": "invalid private state input {",
            }
            for path, content in private_files.items():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content)
            inherited_config = fixture / "inherited.tfrc"
            inherited_config.write_text("provider_installation {\n")
            temporary_data = fixture / "temporary-data"
            temporary_data.mkdir()
            environment = os.environ.copy()
            environment.update(
                TF_CLI_CONFIG_FILE=str(inherited_config),
                TERRAFORM_CONFIG=str(inherited_config),
                TF_LOG="DEBUG",
                TF_CLI_ARGS_init="-not-a-valid-option",
                TMPDIR=str(temporary_data),
            )
            environment.pop("TF_LOG_PATH", None)

            result = subprocess.run(
                ["bash", str(fixture / "scripts/check.sh"), "infra:validate"],
                env=environment,
                capture_output=True,
                text=True,
                timeout=30,
            )
            output = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, output)
            self.assertNotIn(str(inherited_config), output)
            self.assertNotIn("problems with the CLI configuration", output)
            self.assertEqual(output.count("Success! The configuration is valid."), 2, output)
            for path, content in private_files.items():
                self.assertEqual(path.read_text(), content)
                self.assertNotIn(content, output)
            self.assertNotIn("TF_CLI_ARGS", output)
            self.assertNotIn("DEBUG", output)
            self.assertEqual(list(temporary_data.iterdir()), [])
            self.assertEqual(
                inherited_config.read_text(), "provider_installation {\n"
            )


class GoVersionTests(unittest.TestCase):
    def test_each_module_is_checked_with_the_go_its_own_file_pins(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            fixture = Path(directory)
            for name in ("scripts", "tests", "infra", ".tools/bin", "bin", "lambda/idlestop", "lambda/launcher"):
                (fixture / name).mkdir(parents=True)
            shutil.copy2(ROOT / "scripts/check.sh", fixture / "scripts/check.sh")
            (fixture / "scripts/validate_infra.py").write_text("")
            (fixture / "tests/test_one.py").write_text(
                "import unittest\n\n\nclass One(unittest.TestCase):\n    def test_one(self):\n        pass\n"
            )
            for module, version in (("idlestop", "go1.25.9"), ("launcher", "go1.26.4")):
                (fixture / "lambda" / module / "go.mod").write_text(f"module x\n\ngo 1.24\n\ntoolchain {version}\n")
            for tool in (".tools/bin/tofu", ".tools/bin/shellcheck", ".tools/bin/shfmt", "bin/gofmt"):
                (fixture / tool).write_text("#!/usr/bin/env bash\n")
                (fixture / tool).chmod(0o755)
            (fixture / ".tools/bin/gitleaks").symlink_to(ROOT / ".tools/bin/gitleaks")
            calls = fixture / "calls"
            (fixture / "bin/go").write_text(
                '#!/usr/bin/env bash\nprintf "%s %s %s\\n" "${PWD##*/}" "$GOTOOLCHAIN" "$1" >>"$CALLS"\n'
            )
            (fixture / "bin/go").chmod(0o755)
            environment = os.environ | {
                "PATH": f"{fixture / 'bin'}:{os.environ['PATH']}", "CALLS": str(calls), "GOTOOLCHAIN": "local",
            }

            def check() -> subprocess.CompletedProcess[str]:
                calls.write_text("")
                return subprocess.run(
                    ["bash", str(fixture / "scripts/check.sh")],
                    env=environment,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )

            result = check()
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(
                calls.read_text().splitlines(),
                ["idlestop go1.25.9 vet", "idlestop go1.25.9 test", "launcher go1.26.4 vet", "launcher go1.26.4 test"],
            )

            # Without a pin, Go would fall back to the installed version without a word.
            (fixture / "lambda/launcher/go.mod").write_text("module x\n\ngo 1.24\n")
            result = check()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("lambda/launcher/go.mod has no toolchain directive", result.stderr)
            self.assertEqual(calls.read_text().splitlines(), ["idlestop go1.25.9 vet", "idlestop go1.25.9 test"])


class SecretScanTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "scripts").mkdir()
        (self.root / ".tools/bin").mkdir(parents=True)
        for name in ("Taskfile.yml", "scripts/check.sh"):
            shutil.copy2(ROOT / name, self.root / name)
        (self.root / ".tools/bin/gitleaks").symlink_to(ROOT / ".tools/bin/gitleaks")
        for tool in ("tofu", "shellcheck", "shfmt"):
            executable = self.root / ".tools/bin" / tool
            executable.write_text("#!/bin/sh\ntouch continued\n")
            executable.chmod(0o755)

    def check(self) -> str:
        result = subprocess.run(
            [str(ROOT / ".tools/bin/task"), "check"], cwd=self.root,
            capture_output=True, text=True, timeout=30,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / "continued").exists(), "another check ran after the secret scan")
        return result.stdout + result.stderr

    def test_secrets_stop_the_check_without_exposing_their_values(self) -> None:
        # Python folds literal concatenation into a scannable key in the .pyc file.
        key = "".join(("AKIA", "Q2W3E4R5T6Y7UIOP"))
        body = "c3ludGhldGljdGVzdG1hdGVyaWFs" * 5
        block = "-----BEGIN " + f"PRIVATE KEY-----\n{body}\n-----END PRIVATE KEY-----"
        for rule, content, value in (
            ("aws-access-token", f"aws_access_key_id = {key}", key),
            ("private-key", block, body),
        ):
            with self.subTest(rule=rule):
                (self.root / "notes.txt").write_text(content + "\n")
                output = self.check()
                self.assertFalse(any(part in output for part in (value[:10], value[-10:])),
                                 "the scan printed part of the synthetic secret")
                self.assertIn("REDACTED", output)
                self.assertIn(rule, output)
                self.assertIn("notes.txt", output)

    def test_a_missing_scanner_stops_the_check(self) -> None:
        (self.root / ".tools/bin/gitleaks").unlink()
        self.assertIn("missing project tool: gitleaks", self.check())


if __name__ == "__main__":
    unittest.main()
