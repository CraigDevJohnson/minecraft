import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Records each scan, and reports a finding in the modules FINDINGS names.
GO = """#!/usr/bin/env bash
[[ "$1" == run ]] || exit 0
printf '%s %s %s\\n' "${PWD##*/}" "$GOTOOLCHAIN" "$*" >>"$CALLS"
[[ " $FINDINGS " != *" ${PWD##*/} "* ]]
"""


class ScanGoTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for name in ("scripts", "bin", "lambda/launcher", "lambda/idlestop"):
            (self.root / name).mkdir(parents=True)
        shutil.copy(ROOT / "scripts/scan_go.sh", self.root / "scripts")
        (self.root / "scripts/check_upstream.py").write_text("import sys\nprint('newest patch', *sys.argv[1:], flush=True)\nraise SystemExit(1)\n")
        (self.root / "bin/go").write_text(GO)
        (self.root / "bin/go").chmod(0o755)
        self.pin("launcher", "toolchain go1.26.4 // why\n")
        self.pin("idlestop", "toolchain go1.25.9\n")

    def pin(self, module, directive):
        (self.root / "lambda" / module / "go.mod").write_text(f"module x\n\ngo 1.24\n\n{directive}")

    def scan(self, findings=""):
        calls = self.root / "calls"
        calls.write_text("")
        env = {**os.environ, "PATH": f"{self.root / 'bin'}:{os.environ['PATH']}", "CALLS": str(calls),
               "FINDINGS": findings, "GOTOOLCHAIN": "local"}
        result = subprocess.run([self.root / "scripts/scan_go.sh"], env=env, capture_output=True, text=True)
        return result, [line.split() for line in calls.read_text().splitlines()]

    def test_each_module_is_scanned_with_the_go_its_own_file_pins(self):
        result, calls = self.scan()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([call[:2] for call in calls], [["launcher", "go1.26.4"], ["idlestop", "go1.25.9"]])
        for call in calls:
            self.assertRegex(" ".join(call[2:]), r"^run golang\.org/x/vuln/cmd/govulncheck@v\d+\.\d+\.\d+ \./\.\.\.$")
        self.assertIn("lambda/launcher, go1.26.4 from go.mod", result.stdout)
        self.assertNotIn("newest patch", result.stdout)

    def test_a_finding_in_either_module_fails_after_both_are_scanned(self):
        for module in ("launcher", "idlestop"):
            with self.subTest(module=module):
                result, calls = self.scan(findings=module)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(len(calls), 2)
                self.assertTrue(result.stdout.endswith("newest patch --go-only\n"), result.stdout)

    def test_a_module_without_a_pin_fails_instead_of_using_another_go(self):
        self.pin("launcher", "")
        result, calls = self.scan()
        self.assertEqual(result.returncode, 1)
        self.assertIn("lambda/launcher/go.mod has no toolchain directive", result.stderr)
        self.assertEqual([call[:2] for call in calls], [["idlestop", "go1.25.9"]])


if __name__ == "__main__":
    unittest.main()
