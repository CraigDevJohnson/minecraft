import os
import re
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"

# The repository is public. A fork's pull request runs with a read-only token and no OIDC token, but
# pull_request_target, workflow_run, issue_comment and the other events below run the default branch's workflow
# as main on an event anyone can raise, which is the subject the health role trusts. Only these triggers are allowed.
ALLOWED_TRIGGERS = {"pull_request", "push", "schedule", "workflow_dispatch"}

# The only jobs that may request an OIDC token, each for the one role that trusts it.
OIDC_JOBS = {("deploy.yml", "deploy"), ("server-control.yml", "server"), ("minecraft-health.yml", "health")}

# A mapping key, which YAML also allows in quotes.
KEY = r"""["']?([A-Za-z0-9_-]+)["']?[ \t]*:"""

# The guard reads plain block YAML. An anchor, alias, merge key, tag or complex key could hide a trigger or a
# permission from it, so no workflow may use one: at the start of a value, a list item or a flow item.
SHORTCUT = r"""(^[ \t]*(-[ \t]+)*|:[ \t]+|[\[{,][ \t]*)([&*!]|<<[ \t]*:)|^[ \t]*\?[ \t]"""

# A quoted string, single or double.
QUOTED = r"""'[^']*'|"(?:[^"\\]|\\.)*\""""

# So could an escape in a double-quoted key ("id\u002dtoken" is id-token), or a character outside printable
# ASCII, which one YAML parser may read as a line break where another does not.
NOT_ASCII = r"[^\t\r\x20-\x7e]"

# The guard reads one line at a time, so a quoted scalar or flow collection may not run onto the next line: a quote
# that opens a value and does not close on its line, or a [ or { that opens one and is not closed on its line.
OPEN_QUOTE = r"""(^[ \t]*(-[ \t]+)*|:[ \t]+|[\[{,][ \t]*)["']"""
OPEN_FLOW = r"(^[ \t]*(-[ \t]+)*|:[ \t]+)[\[{]"


def workflows():
    return sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")])


def triggers(text):
    on = r"""^["']?on["']?[ \t]*:[ \t]*"""
    inline = re.search(r"(?m)" + on + r"(\S.*)$", text)
    if inline:
        return set(re.findall(r"[a-z_]+", inline.group(1)))
    block = re.search(r"(?ms)" + on + r"\n(.*?)(?=^\S)", text + "\nend:\n")
    return set(re.findall(r"(?m)^  " + KEY, block.group(1))) if block else set()


def yaml_shortcuts(text):
    """(line number, line) for every character outside printable ASCII, and for every anchor, alias, merge key, tag,
    complex key, double-quoted escape, or quoted scalar or flow collection left open, outside a block scalar."""
    found, scalar = [], None
    # Split on newlines only, so another line break stays on its line and is reported.
    for number, line in enumerate(text.split("\n"), 1):
        if re.search(NOT_ASCII, line):
            found.append((number, line.strip()))
            continue
        # A list item's keys sit after its dash, so that is where its block scalar's indent starts.
        indent = len(re.match(r"^[ \t]*(-[ \t]+)*", line).group(0))
        if scalar is not None and (not line.strip() or len(line) - len(line.lstrip()) > scalar):
            continue
        scalar = None
        code = re.sub(r"\$\{\{.*?\}\}", "x", line)
        escaped = any(s.startswith('"') and "\\" in s for s in re.findall(QUOTED, code))
        code = re.sub(QUOTED, "x", code)
        code = re.sub(r"(^|\s)#.*$", "", code).rstrip()
        if escaped or re.search(SHORTCUT, code) or re.search(OPEN_QUOTE, code) or flow_left_open(code):
            found.append((number, line.strip()))
        if re.search(r"(:[ \t]+|^[ \t]*(-[ \t]+)*)[|>][-+0-9]*$", code):
            scalar = indent
    return found


def flow_left_open(code):
    """Whether a flow collection that opens a value on this line is still open at its end."""
    start = re.search(OPEN_FLOW, code)
    depth = 0
    for character in code[start.end() - 1:] if start else "":
        depth += character in "[{"
        depth -= character in "]}"
        if depth == 0:
            return False
    return bool(start)


def oidc_requests(text):
    """(job, line) for every id-token permission, with the job it sits in (None outside any job)."""
    requests, job, in_jobs = [], None, False
    for line in text.splitlines():
        line = re.sub(r"(^|\s)#.*$", "", line).rstrip()
        if not line:
            continue
        if re.match(r"^\S", line):
            top = re.match(r"^" + KEY + r"\s*$", line)
            in_jobs, job = bool(top) and top.group(1) == "jobs", None
        named = re.match(r"^  " + KEY + r"\s*$", line)
        if in_jobs and named:
            job = named.group(1)
        if re.search(r"\bid-token\b", line) or re.search(r"\bwrite-all\b", line):
            requests.append((job, line.strip()))
    return requests


def security_job(name):
    job = re.search(rf"(?ms)^  {name}:\n(.*?)(?=^  \S|\Z)", (WORKFLOWS / "security.yml").read_text())
    if not job:
        raise AssertionError(f"Missing job in security.yml: {name}")
    return job[1]


class WorkflowTriggerTests(unittest.TestCase):
    def test_the_known_workflows_are_checked(self):
        names = {workflow.name for workflow in workflows()}
        self.assertTrue({"deploy.yml", "server-control.yml", "minecraft-health.yml", "validate.yml"} <= names)

    def test_workflows_are_plain_yaml_the_guard_can_read(self):
        for workflow in workflows():
            with self.subTest(workflow=workflow.name):
                self.assertEqual(yaml_shortcuts(workflow.read_text()), [])

    def test_no_workflow_runs_as_main_on_someone_elses_event(self):
        for workflow in workflows():
            with self.subTest(workflow=workflow.name):
                found = triggers(workflow.read_text())
                self.assertTrue(found, "no triggers parsed")
                self.assertLessEqual(found, ALLOWED_TRIGGERS)

    def test_only_the_three_role_jobs_request_an_oidc_token(self):
        seen = set()
        for workflow in workflows():
            for job, line in oidc_requests(workflow.read_text()):
                with self.subTest(workflow=workflow.name, job=job):
                    self.assertIn((workflow.name, job), OIDC_JOBS)
                    self.assertEqual(line, "id-token: write")
                    seen.add((workflow.name, job))
        self.assertEqual(seen, OIDC_JOBS)

    def test_version_reports_keep_security_read_only(self):
        security = (WORKFLOWS / "security.yml").read_text()
        self.assertEqual(triggers(security), {"pull_request", "push", "schedule", "workflow_dispatch"})
        self.assertRegex(security, r"(?m)^permissions:\n  contents: read\n(?:\n|$)")
        for name, command in [("upstream-drift", "python3 scripts/check_upstream.py --tools-only"),
                              ("go-toolchains", "python3 scripts/check_upstream.py --go-only"),
                              ("govulncheck", "scripts/scan_go.sh")]:
            with self.subTest(job=name):
                body = security_job(name)
                self.assertNotRegex(body, r"(?i)permissions:|github\.token|GH_TOKEN|GITHUB_TOKEN|secrets\.")
                self.assertIn("persist-credentials: false", body)
                self.assertIn("github.event_name == 'schedule'", body)
                self.assertIn("github.event_name == 'workflow_dispatch'", body)
                self.assertEqual("github.event_name == 'pull_request'" in body, name != "upstream-drift")
                self.assertIn(command, body)

    def test_the_secret_scan_reads_all_history_with_the_locked_gitleaks(self):
        body = security_job("secrets")
        self.assertIn("name: Secret scan\n", body)
        self.assertNotRegex(body, r"(?m)^    if:")
        self.assertIn("fetch-depth: 0\n", body)
        self.assertIn("run: python3 scripts/bootstrap_tools.py gitleaks\n", body)
        self.assertRegex(body, r"\.tools/bin/gitleaks git --redact .*--log-opts=\"--all --full-history\" \.\n")
        self.assertRegex(body, r"\.tools/bin/gitleaks dir --redact .*\.\n")
        self.assertNotIn("gitleaks/releases/download", (WORKFLOWS / "security.yml").read_text())

    def report(self, tool, status=0):
        step = textwrap.dedent(security_job(tool).rsplit("        run: |\n", 1)[1])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            stand_in = root / ".tools/bin" / tool
            stand_in.parent.mkdir(parents=True)
            stand_in.write_text(f'#!/usr/bin/env bash\nprintf "%s\\n" "$TFLINT_PLUGIN_DIR $*" >>calls\nexit {status}\n')
            stand_in.chmod(0o755)
            done = subprocess.run(["bash", "-eo", "pipefail", "-c", step], cwd=root, env={"PATH": os.environ["PATH"]},
                                  capture_output=True, timeout=30)
            calls = (root / "calls").read_text().replace(str(root), "ROOT")
        return done.returncode, [line.split() for line in calls.splitlines()]

    def test_the_tofu_reports_run_on_pull_requests_only_and_need_no_credentials(self):
        for name, title in [("tflint", "OpenTofu lint"), ("trivy", "OpenTofu configuration scan")]:
            with self.subTest(job=name):
                body = security_job(name)
                self.assertIn(f"name: {title}\n", body)
                self.assertIn("    if: github.event_name == 'pull_request'\n", body)
                self.assertIn("persist-credentials: false", body)
                self.assertNotRegex(body, r"(?i)permissions:|github\.token|GH_TOKEN|GITHUB_TOKEN|secrets\.|continue-on-error")
                self.assertRegex(body, rf"run: python3 scripts/bootstrap_tools\.py {name}\b")

    def test_the_lint_report_covers_both_roots_with_the_pinned_ruleset(self):
        self.assertIn("bootstrap_tools.py tflint tflint-ruleset-aws\n", security_job("tflint"))
        self.assertRegex((ROOT / ".tflint.hcl").read_text(), r'plugin "aws" \{\n  enabled = true\n\}')
        code, calls = self.report("tflint")
        self.assertEqual(code, 0)
        self.assertEqual(calls, [["ROOT/.tools/bin", "--force", "--config", "ROOT/.tflint.hcl", "--chdir", root]
                                 for root in ("infra", "infra/state-bootstrap")])

    def test_the_configuration_report_covers_both_roots_once(self):
        code, calls = self.report("trivy")
        self.assertEqual(code, 0)
        self.assertEqual([call[-1] for call in calls], ["infra", "infra/state-bootstrap"])
        for call in calls:
            self.assertEqual(call[0], "config")
            self.assertIn("--exit-code 0", " ".join(call))
            self.assertIn("--misconfig-scanners terraform", " ".join(call))
            self.assertLessEqual({"--skip-check-update", "--skip-version-check", "--disable-telemetry"}, set(call))
        # Trivy exits successfully with zero files if --skip-dirs excludes the scan root.
        self.assertIn("--skip-dirs infra/state-bootstrap", " ".join(calls[0]))
        self.assertNotIn("--skip-dirs", calls[1])

    def test_a_tool_error_fails_its_report(self):
        for tool in ("tflint", "trivy"):
            with self.subTest(tool=tool):
                self.assertNotEqual(self.report(tool, status=1)[0], 0)

    def test_the_parsers_catch_what_they_guard_against(self):
        self.assertEqual(triggers("on: [push, pull_request_target]\njobs:\n"), {"push", "pull_request_target"})
        self.assertEqual(triggers("on:\n  issue_comment:\n    types: [created]\n  push:\njobs:\n"), {"issue_comment", "push"})
        self.assertEqual(oidc_requests("permissions:\n  id-token: write\njobs:\n  x:\n    runs-on: a\n"), [(None, "id-token: write")])
        self.assertEqual(oidc_requests("jobs:\n  x:\n    permissions: write-all\n"), [("x", "permissions: write-all")])
        # YAML allows quoted keys; they count the same.
        self.assertEqual(triggers('on:\n  push:\n  "pull_request_target":\njobs:\n'), {"push", "pull_request_target"})
        self.assertEqual(triggers("'on':\n  workflow_run:\njobs:\n"), {"workflow_run"})
        quoted = 'jobs:\n  a:\n    runs-on: x\n  "b":\n    permissions:\n      "id-token": write\n'
        self.assertEqual(oidc_requests(quoted), [("b", '"id-token": write')])
        self.assertEqual(oidc_requests("jobs:\n  a:\n    # id-token: write is not needed\n"), [])
        self.assertEqual(oidc_requests("jobs:\n  x:\n    runs-on: a\npermissions: write-all\n"), [(None, "permissions: write-all")])
        # Anchors, aliases, merge keys, tags and complex keys are refused; shell text in a block scalar is not YAML.
        aliased = "run-name: &push pull_request_target\non: *push\njobs:\n"
        self.assertEqual([n for n, _ in yaml_shortcuts(aliased)], [1, 2])
        shared = "jobs:\n  a:\n    permissions: &oidc\n      id-token: write\n  b:\n    permissions: *oidc\n"
        self.assertEqual([n for n, _ in yaml_shortcuts(shared)], [3, 6])
        for line in ("  - *x", "a: [b, *x]", "a: {b: &x c}", "a: !!str b", "  <<: *x", "? a", "a: !b"):
            self.assertTrue(yaml_shortcuts(line), line)
        plain = "if: ${{ !cancelled() }}\nrun: echo a && b\nb: 'x: *y'\nc: |\n  test ! -f a && rm *.tmp\n  [ -n x ] || echo &\nd: e # *f\n"
        self.assertEqual(yaml_shortcuts(plain), [])
        # Only a lone | or > opens a block scalar, and a list item's sibling keys are still read.
        self.assertTrue(yaml_shortcuts("jobs:\n  b:\n    name: a |\n    permissions: *oidc\n"))
        self.assertTrue(yaml_shortcuts("steps:\n  - run: |\n      echo hi\n    with: *x\n"))
        # A double-quoted escape can spell a forbidden key the guard reads as something else; quoted text without
        # one, an escape in single quotes and an escape in a block scalar are fine.
        escaped = 'on:\n  push:\n  "pull\\u005frequest\\u005ftarget":\njobs:\n  b:\n    permissions:\n      "id\\u002dtoken": write\n'
        self.assertEqual([n for n, _ in yaml_shortcuts(escaped)], [3, 7])
        self.assertTrue(yaml_shortcuts('jobs:\n  "a\\x62":\n'))
        unescaped = "run: bash a.sh \"$MODE\"\nb: printf '%s\\n' x\nc: |\n  printf \"a\\tb\"\n"
        self.assertEqual(yaml_shortcuts(unescaped), [])
        # A quoted scalar or flow collection that runs onto the next line is refused, escaped or not; one closed on its
        # line, an apostrophe inside a plain scalar and shell brackets in a block scalar are fine.
        continued = 'on: [push, "\\\n  pull_request_target"]\n'
        self.assertEqual([n for n, _ in yaml_shortcuts(continued)], [1])
        for text in ("on: [push,\n  pull_request_target]\n", "jobs:\n  a:\n    permissions: 'write-\n      all'\n",
                     "  - {a: b,\n    c: d}\n", "x:\n  - 'a\n    b'\n"):
            self.assertTrue(yaml_shortcuts(text), text)
        closed = "on: [push, 'workflow_dispatch']\nname: it's a deploy\nb: {c: [d, e]}\nrun: |\n  if [ -n x ]; then\n"
        self.assertEqual(yaml_shortcuts(closed), [])
        # Only printable ASCII, so no parser can find a line break the guard does not, anywhere in the file.
        for character in ("\u2028", "\x85", "\x0b", "\ufeff", "\u00e9"):
            self.assertEqual([n for n, _ in yaml_shortcuts("jobs:\n  a: |\n    x" + character + "y\n")], [3], repr(character))


if __name__ == "__main__":
    unittest.main()
