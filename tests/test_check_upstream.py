import contextlib
import io
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import check_upstream

WORKFLOW = ".github/workflows/security.yml"
TOFU_RELEASES = "https://api.github.com/repos/opentofu/opentofu/releases"
CRAFTY_RELEASES = "https://gitlab.com/api/v4/projects/crafty-controller%2Fcrafty-4/releases"
LOCKED = ["tofu", "task", "shellcheck", "shfmt", "gitleaks", "tflint", "tflint-ruleset-aws", "trivy"]
TOOLS = [*LOCKED, "actionlint", "zizmor", "crafty", "aws-cli", "govulncheck"]
MODULES = ["lambda/launcher/go.mod", "lambda/idlestop/go.mod"]


def release(tag, **flags):
    return {"tag_name": "v" + tag, "draft": False, "prerelease": False, **flags}


class UpstreamTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.summary = self.root / "summary"
        self.summary.write_text("Previous step\n")
        for name in ["tools/lock.json", ".opentofu-version", WORKFLOW, "runtime/crafty/server.json",
                     "scripts/install_aws_cli.sh", "scripts/scan_go.sh", *MODULES]:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(re.sub(r"\d+\.\d+\.\d+", "2.9.8", (ROOT / name).read_text()))
        self.versions = ["2.9.8"]
        self.calls = []

    def fetch(self, url):
        self.calls.append(url)
        if url == "https://go.dev/dl/?mode=json&include=all":
            return ([{"version": "go" + v, "stable": True} for v in self.versions] +
                    [{"version": "go1.9", "stable": True}, {"version": "go2.9rc1", "stable": False}]), {}
        if url == "https://api.github.com/repos/aws/aws-cli/git/matching-refs/tags/2.":
            return [{"ref": "refs/tags/" + v} for v in self.versions], {}
        if url == "https://api.github.com/repos/golang/vuln/git/matching-refs/tags/v":
            return [{"ref": "refs/tags/v" + v} for v in self.versions], {}
        if url.partition("?")[0] == CRAFTY_RELEASES:
            return ([{"tag_name": v, "upcoming_release": False} for v in self.versions] +
                    [{"tag_name": "2.9.99", "upcoming_release": True}]), {}
        self.assertRegex(url, r"^https://api\.github\.com/repos/[\w-]+/[\w-]+/releases\?")
        return ([release(v) for v in self.versions] +
                [release("2.9.99", prerelease=True), release("2.9.90", draft=True), release("2.9.89-rc1")]), {}

    def report(self, *args, status=0, fetch=None):
        def snapshot():
            return {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file() and p != self.summary}

        before = snapshot()
        output = io.StringIO()
        with patch.object(check_upstream, "ROOT", self.root), patch.object(check_upstream, "fetch", fetch or self.fetch), \
                patch.dict(os.environ, GITHUB_STEP_SUMMARY=str(self.summary)), contextlib.redirect_stdout(output):
            code = check_upstream.main(args)
        self.assertEqual(code, status, output.getvalue())
        self.assertEqual(snapshot(), before)
        summary = self.summary.read_text()
        self.assertTrue(summary.startswith("Previous step\n"))
        for line in output.getvalue().splitlines():
            self.assertIn(line, summary)
        return output.getvalue()

    def test_shellcheck_moving_tags_do_not_hide_its_numbered_releases(self):
        def aliases(url):
            data, headers = self.fetch(url)
            if "/koalaman/shellcheck/" in url:
                data.extend({"tag_name": tag, "draft": False, "prerelease": False} for tag in ("stable", "latest"))
            return data, headers

        self.assertIn("OK shellcheck", self.report("--tools-only", fetch=aliases))
        self.versions = ["2.9.10", "2.11.0"]
        self.assertIn("UPDATE shellcheck pinned 2.9.8, latest on this line 2.9.10",
                      self.report("--tools-only", fetch=aliases, status=1))
        self.versions = []
        self.assertIn("ERROR shellcheck", self.report("--tools-only", fetch=aliases, status=1))

    def test_current(self):
        output = self.report()
        for name in TOOLS:
            self.assertIn(f"OK {name} pinned 2.9.8, latest on this line 2.9.8", output)
        for name in MODULES:
            self.assertIn(f"OK {name} pinned go2.9.8, latest on this line 2.9.8", output)
        self.assertEqual(len(set(self.calls)), len(TOOLS) + 1)
        self.assertEqual(len(self.calls), len(TOOLS) + 1)

    def test_all_outdated_by_numeric_patch_even_with_a_newer_minor(self):
        self.versions = ["2.10.0", "2.9.10", "2.9.9"]
        output = self.report(status=1)
        for name in TOOLS + MODULES:
            pin = "go2.9.8" if name in MODULES else "2.9.8"
            self.assertIn(f"UPDATE {name} pinned {pin}, latest on this line 2.9.10, newer line 2.10.0", output)

    def test_only_newer_line_is_informational(self):
        self.versions = ["2.11.0", "2.9.8"]
        self.assertEqual(self.report().count("OK "), len(TOOLS + MODULES))
        self.calls.clear()
        self.versions = ["2.11.0"]
        output = self.report("--tools-only")
        self.assertEqual(output.count("not listed, newer line 2.11.0"), len(TOOLS))
        self.assertEqual(output.count("INFO "), len(TOOLS))
        self.assertNotIn("lambda", output)
        self.assertFalse(any("go.dev" in url for url in self.calls))

    def test_distinct_go_toolchains_share_one_request(self):
        (self.root / "lambda/launcher/go.mod").write_text("go 1.20\n\ntoolchain go1.24.8\n")
        self.versions = ["2.9.8", "1.24.12"]
        output = self.report("--go-only", status=1)
        self.assertIn("UPDATE lambda/launcher/go.mod pinned go1.24.8, latest on this line 1.24.12, newer line 2.9.8", output)
        self.assertIn("OK lambda/idlestop/go.mod pinned go2.9.8", output)
        self.assertEqual(len(self.calls), 1)

    def test_older_line_on_next_page_uses_the_original_host(self):
        pages = {
            TOFU_RELEASES: ({"Link": '<https://wrong.invalid/>; rel="next"'}, release("2.9.10")),
            CRAFTY_RELEASES: ({"X-Next-Page": "2"}, {"tag_name": "2.9.10", "upcoming_release": False}),
        }

        def fetch(url):
            endpoint, _, query = url.partition("?")
            if endpoint not in pages:
                return self.fetch(url)
            headers, update = pages[endpoint]
            page = parse_qs(query).get("page")
            if page == ["1"]:
                return self.fetch(url)[0], headers
            self.assertEqual(page, ["2"])
            return [update], {}

        output = self.report("--tools-only", fetch=fetch, status=1)
        self.assertIn("UPDATE tofu", output)
        self.assertIn("UPDATE crafty", output)

    def test_an_advertised_but_empty_second_page_is_incomplete(self):
        def interrupted(url):
            endpoint, _, query = url.partition("?")
            if endpoint != TOFU_RELEASES:
                return self.fetch(url)
            if parse_qs(query).get("page") == ["1"]:
                return [release("2.9.8")], {"Link": '<https://unused.invalid/>; rel="next"'}
            return [], {}

        self.assertIn("ERROR tofu", self.report("--tools-only", fetch=interrupted, status=1))

    def test_a_failed_lookup_names_the_reason_without_echoing_response_text(self):
        for status, data, cause in [(429, b"private", "HTTP 429"), (302, b"private", "HTTP 302"),
                                    (200, b"private", "invalid JSON"), (200, b"private" * 10, "size limit")]:
            with self.subTest(cause=cause), patch("http.client.HTTPSConnection") as connection, \
                    patch.object(check_upstream, "MAX_BYTES", 20):
                response = connection.return_value.getresponse.return_value
                response.status = status
                response.read.return_value = data
                report = self.report("--go-only", status=1, fetch=check_upstream.fetch)
                self.assertEqual(report.count(cause), 2)
                self.assertNotIn("private", report)
                self.assertEqual(connection.call_count, 1)

    def test_incompatible_groups_fail_before_fetching(self):
        with self.assertRaises(SystemExit) as error, contextlib.redirect_stderr(io.StringIO()):
            self.report("--go-only", "--tools-only")
        self.assertEqual(error.exception.code, 2)
        self.assertEqual(self.calls, [])

    def test_local_errors_leave_other_results_visible(self):
        workflow = self.root / WORKFLOW
        text = workflow.read_text().replace("actionlint_2.9.8_", "actionlint_1.2.3_")
        workflow.write_text(text + "          curl --output zizmor.tar.gz https://example.invalid/duplicate\n")
        (self.root / "lambda/launcher/go.mod").write_text("go 1.23.4\n")
        (self.root / "scripts/install_aws_cli.sh").write_text("version=bad\n")
        output = self.report(status=1)
        self.assertIn("ERROR actionlint the release tag and asset name disagree", output)
        for name in ["zizmor", "lambda/launcher/go.mod", "aws-cli"]:
            self.assertIn(f"ERROR {name} missing, ambiguous or malformed local pin", output)
        self.assertIn("OK lambda/idlestop", output)

    def test_only_active_workflow_downloads_supply_pins(self):
        workflow = self.root / WORKFLOW
        old = "# https://github.com/rhysd/actionlint/releases/download/v0.1.0/old.tar.gz"
        workflow.write_text(workflow.read_text() + "\n" + old + "\n")
        installer = self.root / "scripts/install_aws_cli.sh"
        installer.write_text('version="2.9.8"  # CLI pin\n')
        output = self.report("--tools-only")
        self.assertIn("OK actionlint pinned 2.9.8", output)
        self.assertIn("OK aws-cli pinned 2.9.8", output)

    def test_the_lock_supplies_the_pin_of_every_locked_tool(self):
        path = self.root / "tools/lock.json"
        lock = json.loads(path.read_text())
        self.assertEqual(sorted(lock["tools"]), sorted(LOCKED))
        for tool in lock["tools"].values():
            tool["version"] = "2.9.7"
        path.write_text(json.dumps(lock))
        (self.root / ".opentofu-version").write_text("2.9.7\n")
        output = self.report("--tools-only", status=1)
        for name in LOCKED:
            self.assertIn(f"UPDATE {name} pinned 2.9.7, latest on this line 2.9.8", output)
        self.assertEqual(output.count("UPDATE "), len(LOCKED))

    def test_an_aws_cli_major_outside_the_v2_feed_needs_review(self):
        (self.root / "scripts/install_aws_cli.sh").write_text("version=3.0.0\n")
        output = self.report("--tools-only", status=1)
        self.assertIn("ERROR aws-cli the release feed covers AWS CLI v2 only", output)
        self.assertFalse(any("aws/aws-cli" in url for url in self.calls))

    def test_the_scanner_pin_may_be_on_any_major(self):
        (self.root / "scripts/scan_go.sh").write_text("version=1.9.0 # govulncheck\n")
        self.versions = ["2.9.8", "1.9.3", "1.10.0"]
        self.assertIn("UPDATE govulncheck pinned 1.9.0, latest on this line 1.9.3, newer line 2.9.8",
                      self.report("--tools-only", status=1))

    def test_tofu_file_is_required_and_must_agree(self):
        path = self.root / ".opentofu-version"
        path.unlink()
        missing = self.report(status=1)
        self.assertIn("missing or malformed .opentofu-version", missing)
        self.assertNotIn("OK tofu", missing)
        path.write_text("1.20.3\n")
        mismatch = self.report(status=1)
        self.assertIn(".opentofu-version 1.20.3 disagrees", mismatch)
        self.assertNotIn("OK tofu", mismatch)
        self.assertIn("OK task", mismatch)

    def test_invalid_or_unavailable_sources_do_not_hide_later_results(self):
        def fetch(url):
            if "/opentofu/" in url:
                raise TimeoutError("<html>upstream message")
            if "/go-task/" in url:
                return [release("2.9.8"), release("2.9.10", draft="false")], {}
            if "/shellcheck/" in url:
                return {"message": "<html>"}, {}
            if "go.dev" in url:
                return [], {}
            return self.fetch(url)

        output = self.report(fetch=fetch, status=1)
        self.assertNotIn("<html>", output)
        self.assertIn("request timed out", output)
        self.assertEqual(output.count("missing or malformed upstream releases"), 2)
        self.assertEqual(output.count("no stable releases found"), 2)
        self.assertIn("OK aws-cli", output)
