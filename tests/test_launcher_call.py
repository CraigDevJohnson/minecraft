import json
import os
import shutil
import stat
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "launcher_call.sh"

# A curl stand-in: answers from the scenario file, one line per request as STATUS<TAB>BODY, and records each
# request's method and path, and each request body it sends. The script reads the body and the status from curl's
# output.
FAKE_CURL = """#!/usr/bin/env bash
method=GET
for ((i = 1; i <= $#; i++)); do
  if [[ "${!i}" == --request ]]; then
    j=$((i + 1)); method="${!j}"
  fi
  if [[ "${!i}" == --data ]]; then
    j=$((i + 1)); printf '%s\\n' "${!j}" >> "$FAKE_CURL_BODIES"
  fi
done
url="${!#}"
if [[ "$url" == */mods && -n "$FAKE_PROFILE_CURL" ]]; then
  printf '%s\\n' "$@" >> "$FAKE_PROFILE_CURL"
fi
printf '%s %s\\n' "$method" "${url#https://abc123.lambda-url.us-west-2.on.aws}" >> "$FAKE_CURL_LOG"
line="$(head -n 1 "$FAKE_CURL_SCENARIO")"
tail -n +2 "$FAKE_CURL_SCENARIO" > "$FAKE_CURL_SCENARIO.next" && mv "$FAKE_CURL_SCENARIO.next" "$FAKE_CURL_SCENARIO"
if [[ -z "$line" ]]; then
  echo "no answer scripted for $method $url" >&2
  exit 7
fi
if [[ "$line" == curl_error* ]]; then
  echo "${line#*	}" >&2
  exit 7
fi
if [[ "$line" == invalid_json* ]]; then
  printf 'private bad json\\n200'
  exit 0
fi
printf '%s\\n%s' "${line#*	}" "${line%%	*}"
"""


DRILL = ["drill", "--world", "creative"]
STATUS = "GET /server?world=creative"
ARCHIVES = "GET /server/archives?world=creative"
STOPPED = (200, {"state": "stopped", "connection": {"address": "private"}})
READY = (200, {"state": "ready", "start_pending": False, "name": "private"})
NEWEST_ORDINARY = "20261212T123456Z.tar.gz"
KEPT = "keep/20261210T123456Z.tar.gz"
RELEASE = ["release", "--world", "creative", "--archive", KEPT]
RELEASED = (200, {"world": "creative", "released": KEPT, "detail": "private"})
ROWS = [
    {"name": "20261211T123456Z.tar.gz", "size": 123, "modified": "2026-12-15T12:35:00Z"},
    {"name": "keep/20261214T123456Z.tar.gz", "size": 789, "kept": True, "modified": "2026-12-14T12:35:00Z"},
    {"name": NEWEST_ORDINARY, "size": 4000000000, "modified": "2026-12-12T12:35:00Z"},
]


def listing(rows):
    return 200, {"world": "creative", "archives": rows, "detail": "private"}


RESTORING = [STOPPED, listing(ROWS), (202, {"state": "starting", "detail": "private"})]


def catalog(**settings):
    mods = [{"id": name, "enabled": enabled, "version": "1.2", "name": name, "default": False}
            for name, enabled in settings.items()]
    return 200, {"worlds": [{"id": "survival", "mods": []}, {"id": "creative", "mods": mods}]}


class LauncherCallTests(unittest.TestCase):
    """start, stop and restore end green only once the world's server is ready or stopped, whoever began the change."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="launcher-call-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        curl = self.bin / "curl"
        curl.write_text(FAKE_CURL)
        curl.chmod(curl.stat().st_mode | stat.S_IXUSR)
        sleep = self.bin / "sleep"
        sleep.write_text("#!/usr/bin/env bash\nexit 0\n")
        sleep.chmod(sleep.stat().st_mode | stat.S_IXUSR)

    def call(self, action, answers, *, use_profile=False, workflow=False, sleep_seconds=None, task=False,
             archive="private"):
        scenario = self.tmp / "scenario"
        scenario.write_text("".join(f"{status}\t{json.dumps(body)}\n" for status, body in answers))
        log = self.tmp / "requests"
        log.write_text("")
        self.bodies = self.tmp / "bodies"
        self.bodies.write_text("")
        env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}", LAUNCHER_URL="https://abc123.lambda-url.us-west-2.on.aws/",
                   AWS_ACCESS_KEY_ID="AKIAEXAMPLE", AWS_SECRET_ACCESS_KEY="example", FAKE_CURL_SCENARIO=str(scenario),
                   FAKE_CURL_LOG=str(log), FAKE_CURL_BODIES=str(self.bodies))
        env.pop("AWS_SESSION_TOKEN", None)
        if use_profile:
            aws = self.bin / "aws"
            aws.write_text('#!/usr/bin/env bash\necho aws >> "$FAKE_CURL_LOG"\nexit 1\n')
            aws.chmod(aws.stat().st_mode | stat.S_IXUSR)
            env.update(AWS_PROFILE="example", AWS_ACCESS_KEY_ID="", AWS_SECRET_ACCESS_KEY="")
        command = ["bash", str(SCRIPT), *action]
        profile_action = action[0].startswith("mods-") or task
        if profile_action:
            self.curl_args = self.tmp / "curl-args"
            self.curl_args.write_text("")
            env["FAKE_PROFILE_CURL"] = str(self.curl_args)
        if task:
            for key in ("WORLD", "FILE", "CONFIRM"):
                env.pop(key, None)
            command = [str(ROOT / ".tools/bin/task"), *action]
        if sleep_seconds is not None:
            clock = self.tmp / "clock"
            clock.write_text(f"sleep() {{ SECONDS=$((SECONDS + {sleep_seconds})); }}\n")
            env["BASH_ENV"] = str(clock)
        if workflow:
            source = (ROOT / ".github/workflows/server-control.yml").read_text()
            self.assertRegex(source, rf"(?m)^        options: \[[^\n]*\b{action[0]}\b")
            step = textwrap.dedent(source.rsplit("        run: |\n", 1)[1])
            self.summary = self.tmp / "summary"
            self.summary.write_text("")
            env.update(ACTION=action[0], WORLD=action[-1], NOBODY_PLAYING="true", ARCHIVE=archive,
                       GITHUB_STEP_SUMMARY=str(self.summary))
            command = ["bash", "-eo", "pipefail", "-c", step]
        completed = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, env=env, check=False)
        if profile_action:
            output = completed.stdout + completed.stderr
            self.assertNotRegex(output, r"abc123|AKIAEXAMPLE|Traceback")
            scrubbed = output.replace(str(self.tmp), "").replace(str(self.tmp.resolve()), "")
            self.assertNotIn("private", scrubbed)
            flags = self.curl_args.read_text().splitlines()
            if flags:
                credentials = Path(flags[flags.index("--config") + 1])
                self.assertFalse(credentials.exists())
                self.assertNotIn("AKIAEXAMPLE", self.curl_args.read_text())
        return completed, log.read_text().splitlines()

    def test_start_follows_a_start_someone_else_began(self):
        completed, requests = self.call(["start"], [(200, {"state": "starting"}), (200, {"state": "starting"}), (200, {"state": "ready"})])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(requests, ["POST /server/start", "GET /server", "GET /server"])
        self.assertIn("already under way", completed.stdout)

    def test_start_is_green_at_once_when_the_server_is_ready(self):
        completed, requests = self.call(["start"], [(200, {"state": "ready"})])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(requests, ["POST /server/start"])
        self.assertIn("already ready", completed.stdout)

    def test_start_fails_when_nothing_started_and_the_server_is_elsewhere(self):
        for state in ["maintenance", "stopping", "failed"]:
            completed, requests = self.call(["start"], [(200, {"state": state})])
            self.assertEqual(completed.returncode, 1, state)
            self.assertEqual(requests, ["POST /server/start"])
            self.assertIn(f"the server is {state}, not ready", completed.stderr)

    def test_start_follows_its_own_start_and_fails_where_it_settles(self):
        completed, requests = self.call(["start"], [(202, {"state": "starting"}), (200, {"state": "starting"}), (200, {"state": "failed"})])
        self.assertEqual(completed.returncode, 1)
        self.assertEqual(requests, ["POST /server/start", "GET /server", "GET /server"])
        self.assertIn("ended failed, not ready", completed.stderr)

    def test_stop_follows_a_stop_already_under_way(self):
        completed, requests = self.call(["stop"], [(200, {"state": "stopping"}), (200, {"state": "stopping"}), (200, {"state": "stopped"})])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(requests, ["POST /server/stop", "GET /server", "GET /server"])

    def test_stop_is_green_when_already_stopped_and_red_when_refused(self):
        completed, requests = self.call(["stop"], [(200, {"state": "stopped"})])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(requests, ["POST /server/stop"])
        completed, requests = self.call(["stop", "--force"], [(409, {"code": "players_online", "players": 2})])
        self.assertEqual(completed.returncode, 1)
        self.assertEqual(requests, ["POST /server/stop"])
        self.assertIn("players_online", completed.stderr)

    def test_stop_fails_when_nothing_stopped_and_the_state_is_unknown(self):
        completed, requests = self.call(["stop"], [(200, {"state": "unknown"})])
        self.assertEqual(completed.returncode, 1)
        self.assertEqual(requests, ["POST /server/stop"])
        self.assertIn("the server is unknown, not stopped", completed.stderr)

    def test_restore_follows_the_start_until_the_server_is_ready(self):
        completed, requests = self.call(["restore", "--archive", "20261016T031500Z.tar.gz"],
                                        [(202, {"state": "starting"}), (200, {"state": "starting"}), (200, {"state": "ready"})])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(requests, ["POST /server/restore", "GET /server", "GET /server"])
        self.assertEqual(self.sent(), [{"archive": "20261016T031500Z.tar.gz"}])

    def test_restore_fails_where_it_settles_when_that_is_not_ready(self):
        completed, requests = self.call(["restore", "--archive", "20261016T031500Z.tar.gz"],
                                        [(202, {"state": "starting"}), (200, {"state": "starting"}), (200, {"state": "failed"})])
        self.assertEqual(completed.returncode, 1)
        self.assertEqual(requests, ["POST /server/restore", "GET /server", "GET /server"])
        self.assertIn("ended failed, not ready", completed.stderr)

    def test_restore_is_red_when_refused_or_unconfirmed(self):
        completed, requests = self.call(["restore", "--archive", "20261016T031500Z.tar.gz"], [(409, {"code": "not_stopped", "state": "ready"})])
        self.assertEqual(completed.returncode, 1)
        self.assertEqual(requests, ["POST /server/restore"])
        self.assertIn("the restore was refused: not_stopped; the server is ready", completed.stderr)
        completed, requests = self.call(["restore", "--archive", "20261016T031500Z.tar.gz"], [(502, {"code": "restore_unconfirmed"})])
        self.assertEqual(completed.returncode, 1)
        self.assertEqual(requests, ["POST /server/restore"])
        self.assertIn("the launcher answered 502", completed.stderr)
        self.assertIn("restore_unconfirmed", completed.stdout)

    def test_restore_explains_archive_refusals_without_polling_or_printing_private_details(self):
        for status, code, reason in ((404, "archive_not_found", "archive was not found"),
                                     (409, "archive_incomplete", "missing its checksum"),
                                     (502, "archives_unconfirmed", "could not check the archive")):
            with self.subTest(code=code):
                completed, requests = self.call(["restore", "--archive", "20261016T031500Z.tar.gz"],
                                                [(status, {"code": code, "detail": "private"})])
                self.assertEqual(completed.returncode, 1)
                self.assertEqual(requests, ["POST /server/restore"])
                self.assertEqual(json.loads(completed.stdout), {"code": code})
                self.assertIn(reason, completed.stderr)
                self.assertNotIn("private", completed.stdout + completed.stderr)
                self.assertNotIn("server is unread", completed.stderr)

    def test_restore_refuses_anything_but_an_archive_name_before_any_request(self):
        for action in (["restore"], ["restore", "--archive"], ["restore", "--archive", ""],
                       ["restore", "--archive", "20261016T031500Z.tar.gz.sha256"], ["restore", "--archive", "20261016T031500Z.tar"],
                       ["restore", "--archive", "2026101T031500Z.tar.gz"], ["restore", "--archive", "20261016T031500.tar.gz"],
                       ["restore", "--archive", "s3://bucket/instances/family/crafty/"],
                       ["restore", "--archive", "20261016T031500Z.tar.gz\nx"], ["restore", "--archive", "x\n20261016T031500Z.tar.gz"]):
            with self.subTest(action=action):
                completed, requests = self.call(action, [])
                self.assertEqual(completed.returncode, 2, completed.stderr)
                self.assertEqual(requests, [])
                self.assertIn("restore --archive NAME", completed.stderr)

    def test_restore_requires_a_matching_world_for_an_s3_uri_or_key_before_looking_up_credentials(self):
        for prefix in ("instances/creative/crafty/", "s3://backups/instances/creative/crafty/"):
            for name in ("20261016T031500Z.tar.gz", "keep/20261016T031500Z.tar.gz"):
                for selection in ([], ["--world", "survival"]):
                    with self.subTest(archive=prefix + name, selection=selection):
                        completed, requests = self.call(["restore", "--archive", prefix + name, *selection], [], use_profile=True)
                        self.assertEqual((completed.returncode, requests), (2, []))
                        self.assertIn("--world", completed.stderr)

    def test_restore_sends_only_the_relative_name_with_the_matching_world(self):
        name = "20261016T031500Z.tar.gz"
        key = "instances/creative/crafty/" + name
        for archive in (key, "s3://backups/" + key):
            with self.subTest(archive=archive):
                completed, requests = self.call(["restore", "--world", "creative", "--archive", archive],
                                                [(202, {"state": "starting"}), (200, {"state": "ready"})])
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertEqual(requests, ["POST /server/restore", "GET /server?world=creative"])
                self.assertEqual(self.sent(), [{"world": "creative", "archive": name}])

    def test_restore_accepts_a_relative_kept_name_for_the_default_world(self):
        name = "keep/20261016T031500Z.tar.gz"
        completed, requests = self.call(["restore", "--archive", name], [(202, {"state": "starting"}), (200, {"state": "ready"})])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(requests, ["POST /server/restore", "GET /server"])
        self.assertEqual(self.sent(), [{"archive": name}])

    def test_kept_restore_sends_the_relative_name_and_reports_only_the_selected_world(self):
        name = "keep/20261016T031500Z.tar.gz"
        key = "instances/creative/crafty/" + name
        for archive in (name, key, "s3://backups/" + key):
            completed, requests = self.call(["restore", "--archive", archive, "--world", "creative"], [
                (202, {"state": "starting"}), (200, {"state": "ready", "kept_archive": key, "detail": "private"})])
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(self.sent(), [{"world": "creative", "archive": name}])
            self.assertEqual(requests, ["POST /server/restore", "GET /server?world=creative"])
            self.assertIn(key, completed.stdout)
            self.assertNotIn("private", completed.stdout)

    def test_restore_does_not_turn_arbitrary_paths_into_archive_names(self):
        name = "20261016T031500Z.tar.gz"
        for prefix in ("keep/keep/", "keep/../", "../keep/", "keeper/", "x/keep/", "keep//", "keep/./",
                       "instances/creative/crafty/keep/keep/", "s3://bucket/x/instances/creative/crafty/keep/",
                       "s3://a..b/instances/creative/crafty/keep/"):
            completed, requests = self.call(["restore", "--world", "creative", "--archive", prefix + name], [])
            self.assertEqual((completed.returncode, requests), (2, []), prefix)

    def test_a_ready_ping_can_precede_the_start_result_for_the_first_world(self):
        key = "instances/survival/crafty/keep/20261016T031500Z.tar.gz"
        ready = {"state": "ready", "kept_archive": key, "id": "survival"}
        pending = (200, {"state": "ready", "start_pending": True})
        completed, requests = self.call(["start"], [(202, {"state": "starting"}), pending,
                                                   (200, {**ready, "worlds": [ready], "detail": "private"})])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(requests, ["POST /server/start", "GET /server", "GET /server"])
        self.assertIn(key, completed.stdout)
        self.assertNotIn("private", completed.stdout)
        completed, requests = self.call(["start"], [(202, {"state": "starting"})] + [pending] * 8)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(len(requests), 8)
        self.assertIn("still pending", completed.stdout)
        self.assertNotIn("kept_archive", completed.stdout)

        completed, requests = self.call(["start", "--world", "survival"], [pending, (200, ready)])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn(key, completed.stdout)
        self.assertEqual(requests, ["POST /server/start", "GET /server?world=survival"])

    def test_follow_waits_out_a_transient_status_but_reports_a_failed_start(self):
        key = "instances/survival/crafty/keep/20261016T031500Z.tar.gz"
        pending = [(202, {"state": "starting"}), (200, {"state": "ready", "start_pending": True})]
        completed, _ = self.call(["start", "--world", "survival"], pending + [
            (503, {}), (200, {"state": "unknown"}), (200, {"state": "ready", "kept_archive": key})])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn(key, completed.stdout)
        completed, _ = self.call(["start", "--world", "survival"], pending + [(200, {"state": "failed"})])
        self.assertEqual(completed.returncode, 1, completed.stderr)
        self.assertIn("failed", completed.stderr)

    def test_a_start_does_not_print_an_old_result_or_an_untrusted_key(self):
        key = "instances/survival/crafty/keep/20261016T031500Z.tar.gz"
        for invalid in (key.replace("survival", "creative"), key.replace("/keep/", "/"), key + "\nprivate",
                        key.replace("/keep/", "/keep/keep/"), key + "\n", "s3://bucket/" + key, ["private"]):
            completed, _ = self.call(["start", "--world", "survival"], [
                (202, {"state": "starting"}), (200, {"state": "ready", "kept_archive": invalid, "detail": "private"})])
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertNotIn("instances/", completed.stdout)
            self.assertNotIn("private", completed.stdout)
        completed, _ = self.call(["start"], [(200, {"state": "ready", "kept_archive": key, "detail": "private"})])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertNotIn(key, completed.stdout)
        self.assertNotIn("private", completed.stdout)

    def test_archive_actions_need_exactly_one_world_before_credentials(self):
        for action in ("archives", "drill"):
            for args in ([], ["--world", "none"], ["--world", ""], ["--world", "bad/id"],
                         ["--world", "creative", "--world", "survival"], ["--world", "creative", "--force"],
                         ["--world", "creative", "--archive", NEWEST_ORDINARY]):
                with self.subTest(action=action, args=args):
                    result, calls = self.call([action, *args], [], use_profile=True)
                    self.assertEqual((result.returncode, calls), (2, []))
                    self.assertIn("--world", result.stderr)

    def test_archives_lists_names_and_bytes_or_reports_an_empty_list(self):
        for rows in (ROWS, []):
            result, calls = self.call(["archives", "--world", "creative"], [listing(rows)])
            self.assertEqual(calls, [ARCHIVES])
            self.assertEqual(self.sent(), [])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("creative", result.stdout)
            self.assertNotIn("private", result.stdout + result.stderr)
            if not rows:
                self.assertIn("no archives", result.stdout.lower())
            for row in rows:
                self.assertIn(f'{row["name"]} {row["size"]} bytes', result.stdout)

    def test_archive_actions_reject_an_unconfirmed_or_invalid_list_in_full(self):
        bad_rows = [None, {}, {"name": NEWEST_ORDINARY, "size": -1}, {"name": NEWEST_ORDINARY, "size": True},
                    {"name": NEWEST_ORDINARY, "size": "private"}, {"name": NEWEST_ORDINARY, "size": 1, "kept": True},
                    {"name": "20260230T120000Z.tar.gz", "size": 2},
                    {"name": NEWEST_ORDINARY + "\nprivate", "size": 1}, {"name": "other/" + NEWEST_ORDINARY, "size": 2}]
        for response in [(502, {"detail": "private"}), (200, "private"), listing(None),
                         (200, {"world": "survival", "archives": ROWS}),
                         *(listing([ROWS[-1], bad]) for bad in bad_rows)]:
            for action in ("archives", "drill"):
                with self.subTest(action=action, response=response):
                    before = [STOPPED] if action == "drill" else []
                    result, calls = self.call([action, "--world", "creative"], [*before, response])
                    self.assertEqual(calls, [STATUS] * len(before) + [ARCHIVES])
                    self.assertEqual(result.returncode, 1)
                    self.assertNotIn("private", result.stdout + result.stderr)
                    self.assertNotIn(NEWEST_ORDINARY, result.stdout + result.stderr)

    def test_release_sends_one_named_archive_and_prints_only_its_name(self):
        result, calls = self.call(RELEASE, [RELEASED])
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, f"Released: {KEPT}\n", ""))
        self.assertEqual(calls, ["POST /server/archives/release"])
        self.assertEqual(self.sent(), [{"world": "creative", "archive": KEPT}])

    def test_release_needs_a_world_and_a_kept_name_before_credentials(self):
        world, name = RELEASE[1:3], RELEASE[3:]
        for args in ([], world, name, ["--world", "none", *name], ["--world", "", *name], ["--world", "bad/id", *name],
                     [*world, *name, "--force"], [*world, *world], [*name, *world], [*world, "--archive"],
                     *[[*world, "--archive", bad] for bad in (
                         "", NEWEST_ORDINARY, KEPT + ".sha256", KEPT + "\n", "x\n" + KEPT, "keep/" + KEPT, "keep/../" + KEPT,
                         "instances/creative/crafty/" + KEPT, "s3://backups/instances/creative/crafty/" + KEPT)]):
            with self.subTest(args=args):
                result, calls = self.call(["release", *args], [], use_profile=True)
                self.assertEqual((result.returncode, result.stdout, calls), (2, "", []))
                self.assertIn("--world ID", result.stderr)

    def test_release_explains_each_refusal_after_one_request(self):
        for status, code, reason in ((400, "bad_request", "Enter a kept archive name"),
                                     (409, "unknown_world", "does not know this world"),
                                     (404, "archive_not_found", "archive was not found"),
                                     (409, "no_newer_archive", "needs a newer ordinary archive"),
                                     (409, "restore_in_progress", "is being restored"),
                                     (502, "archives_unconfirmed", "could not check the archive"),
                                     (502, "release_unconfirmed", "Repeat the same release")):
            with self.subTest(code=code):
                result, calls = self.call(RELEASE, [(status, {"code": code, "detail": "private"})])
                self.assertEqual((result.returncode, result.stdout, calls), (1, "", ["POST /server/archives/release"]))
                self.assertIn(reason, result.stderr)
                self.assertNotIn("private", result.stderr)

    def test_release_never_claims_a_release_the_launcher_did_not_confirm(self):
        for answer in ((200, {"world": "survival", "released": KEPT}), (200, {"world": "creative", "released": NEWEST_ORDINARY}),
                       (200, {"world": "creative", "released": KEPT + "\n"}), (200, {"world": "creative\n", "released": KEPT}),
                       (200, {**RELEASED[1], "code": "release_unconfirmed"}),
                       (200, {"world": "creative"}), (200, ["private"]), (202, RELEASED[1]), (500, {"detail": "private"}),
                       ("invalid_json", {}), ("curl_error", "private")):
            with self.subTest(answer=answer):
                result, calls = self.call(RELEASE, [answer])
                self.assertEqual((result.returncode, result.stdout, calls), (1, "", ["POST /server/archives/release"]))
                self.assertIn("not confirmed. Repeat the same release", result.stderr)
                self.assertNotIn("private", result.stderr)

    def test_workflow_releases_the_entered_archive_and_shows_a_refusal_in_its_summary(self):
        for answer, code, text in ((RELEASED, 0, f"Released: {KEPT}"),
                                   ((409, {"code": "no_newer_archive", "detail": "private"}), 1, "needs a newer ordinary archive")):
            result, calls = self.call(["release", "creative"], [answer], workflow=True, archive=KEPT)
            self.assertEqual((result.returncode, calls), (code, ["POST /server/archives/release"]), result.stderr)
            self.assertEqual(self.sent(), [{"world": "creative", "archive": KEPT}])
            summary = self.summary.read_text()
            self.assertIn(text, summary)
            self.assertTrue(summary.endswith("```\n"))
            self.assertNotIn("private", summary + result.stdout + result.stderr)
        for world, archive in (("none", KEPT), ("creative", "")):
            result, calls = self.call(["release", world], [], workflow=True, archive=archive)
            self.assertEqual((result.returncode, calls), (2, []))
            self.assertIn("release requires --world ID --archive keep/NAME", self.summary.read_text())

    def test_drill_requires_a_confirmed_stopped_world_and_an_ordinary_archive(self):
        for response in [(200, {"state": state}) for state in
                         ("ready", "starting", "maintenance", "stopping", "failed", "unknown", "private", "stopped\n")] + [
                             (502, {"state": "stopped"}), (200, {"last_known": "stopped"})]:
            result, calls = self.call(DRILL, [response])
            self.assertEqual((result.returncode, calls), (1, [STATUS]))
            self.assertIn("stopped", result.stderr)
            self.assertNotIn("private", result.stdout + result.stderr)
        for rows in ([], [ROWS[1]]):
            result, calls = self.call(DRILL, [STOPPED, listing(rows)])
            self.assertEqual((result.returncode, calls), (1, [STATUS, ARCHIVES]))
            self.assertIn("ordinary", result.stderr)

    def test_drill_times_one_restore_and_one_unforced_stop_between_confirmed_states(self):
        pending = (200, {"state": "ready", "start_pending": True})
        starting = [(503, {"state": "ready"}), (200, {"state": "unknown"}), (200, {"state": "starting"})] + [pending] * 8
        stopping = [(200, {"state": "stopping"}), (502, {"state": "stopped"}), STOPPED]
        result, calls = self.call(DRILL, [*RESTORING, *starting, READY, (202, {"state": "stopping"}), *stopping],
                                  sleep_seconds=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [STATUS, ARCHIVES, "POST /server/restore", *([STATUS] * (len(starting) + 1)),
                                 "POST /server/stop", STATUS, STATUS, STATUS])
        self.assertEqual(self.sent(), [{"world": "creative", "archive": NEWEST_ORDINARY}, {"world": "creative"}])
        self.assertNotIn("private", result.stdout + result.stderr)
        self.assertIn("creative", result.stdout)
        self.assertIn(NEWEST_ORDINARY, result.stdout)
        phases = []
        for label in ("restore to ready", "ready to stopped", "total"):
            line = next(line for line in result.stdout.lower().splitlines() if line.startswith(label))
            self.assertRegex(line, r"\d+ seconds$")
            phases.append(int(line.split()[-2]))
        self.assertGreaterEqual(phases[0], 120)
        self.assertGreaterEqual(phases[1], 30)
        self.assertEqual(phases[2], phases[0] + phases[1])

    def test_drill_accepts_a_concurrent_stop(self):
        for stop in ([STOPPED], [(200, {"state": "stopping"}), STOPPED]):
            result, calls = self.call(DRILL, [*RESTORING, READY, *stop])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(calls, [STATUS, ARCHIVES, "POST /server/restore", STATUS, "POST /server/stop",
                                     *([STATUS] * (len(stop) - 1))])

    def test_drill_never_stops_after_an_unconfirmed_or_failed_restore(self):
        for restore in ([(409, {"code": "not_stopped"})], [(502, {"code": "private"})], [READY],
                        [(202, {"state": "failed"})], [RESTORING[-1], (200, {"state": "failed"})],
                        [RESTORING[-1], (200, {"state": "private"})],
                        [RESTORING[-1], (200, {"state": "ready", "start_pending": "false"})]):
            result, calls = self.call(DRILL, [STOPPED, listing(ROWS), *restore])
            self.assertEqual(calls, [STATUS, ARCHIVES, "POST /server/restore"] + [STATUS] * (len(restore) - 1))
            self.assertEqual(result.returncode, 1)
            self.assertIn(NEWEST_ORDINARY, result.stdout + result.stderr)
            self.assertNotIn("private", result.stdout + result.stderr)

    def test_drill_reports_a_refused_or_failed_stop_without_retry_or_private_details(self):
        for code in ("players_online", "players_unknown", "private"):
            result, calls = self.call(DRILL, [*RESTORING, READY, (409, {"code": code, "players": ["private"]})])
            self.assertEqual(calls, [STATUS, ARCHIVES, "POST /server/restore", STATUS, "POST /server/stop"])
            self.assertEqual(self.sent()[-1], {"world": "creative"})
            self.assertEqual(result.returncode, 1)
            self.assertIn(NEWEST_ORDINARY, result.stdout + result.stderr)
            self.assertNotIn("private", result.stdout + result.stderr)
            if code != "private":
                self.assertIn(code, result.stderr)
        result, calls = self.call(DRILL, [*RESTORING, READY, (202, {"state": "stopping"}), READY])
        self.assertEqual(result.returncode, 1)
        self.assertEqual(calls[-2:], ["POST /server/stop", STATUS])
        self.assertIn("joined", result.stderr)
        self.assertNotIn("private", result.stdout + result.stderr)

    def test_drill_does_not_retry_an_unconfirmed_write_or_print_transport_errors(self):
        for responses, path in (([STOPPED, listing(ROWS)], "restore"), ([*RESTORING, READY], "stop")):
            result, calls = self.call(DRILL, responses)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(calls.count(f"POST /server/{path}"), 1)
            self.assertEqual(calls[-1], f"POST /server/{path}")
            self.assertIn(NEWEST_ORDINARY, result.stdout)
            self.assertNotIn("lambda-url", result.stdout + result.stderr)

    def test_drill_retries_lost_poll_responses_but_sends_each_write_once(self):
        lost = ("curl_error", "private transport error")
        result, calls = self.call(DRILL, [*RESTORING, lost, READY, (202, {"state": "stopping"}), lost, STOPPED])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [STATUS, ARCHIVES, "POST /server/restore", STATUS, STATUS,
                                 "POST /server/stop", STATUS, STATUS])
        self.assertEqual(self.sent(), [{"world": "creative", "archive": NEWEST_ORDINARY}, {"world": "creative"}])
        self.assertNotIn("private", result.stdout + result.stderr)

    def test_drill_refuses_contradictory_states_with_no_further_write(self):
        for replies, writes in (
            ([(200, {"state": "stopped", "world": "survival"})], []),
            ([*RESTORING, (200, {"state": "ready", "code": "no_server"})], ["POST /server/restore"]),
            ([*RESTORING, READY, (202, {"state": "stopping"}), (200, {"state": "stopped", "start_pending": True})],
             ["POST /server/restore", "POST /server/stop"]),
        ):
            with self.subTest(reply=replies[-1]):
                result, calls = self.call(DRILL, replies)
                self.assertEqual(result.returncode, 1)
                self.assertEqual([call for call in calls if call.startswith("POST")], writes)
                self.assertNotIn("Total", result.stdout)

    def test_drill_stops_polling_when_the_launcher_refuses_a_read(self):
        result, calls = self.call(DRILL, [*RESTORING, (403, {"detail": "private"}), READY])
        self.assertEqual(result.returncode, 1)
        self.assertEqual(calls, [STATUS, ARCHIVES, "POST /server/restore", STATUS])
        self.assertIn("status", result.stderr)
        self.assertNotIn("private", result.stdout + result.stderr)

    def test_drill_reports_a_backup_lost_since_listing_in_the_workflow_summary(self):
        for status, code, reason in ((404, "archive_not_found", "not found"),
                                     (409, "archive_incomplete", "checksum"),
                                     (502, "archives_unconfirmed", "check the archive")):
            with self.subTest(code=code):
                result, calls = self.call(DRILL, [STOPPED, listing(ROWS), (status, {"code": code, "player": "private"})],
                                          workflow=True)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(calls, [STATUS, ARCHIVES, "POST /server/restore"])
                summary = self.summary.read_text()
                self.assertIn(NEWEST_ORDINARY, summary)
                self.assertIn(reason, summary)
                self.assertNotIn("private", summary + result.stdout + result.stderr)

    def test_drill_shares_one_deadline_across_both_waits(self):
        responses = [*RESTORING, READY, (202, {"state": "stopping"}), STOPPED]
        result, calls = self.call(DRILL, responses, sleep_seconds=45 * 60)
        self.assertEqual(result.returncode, 1)
        self.assertIn("timed out", result.stderr)
        self.assertEqual(calls, [STATUS, ARCHIVES, "POST /server/restore", STATUS, "POST /server/stop"])
        result, calls = self.call(DRILL, responses, sleep_seconds=61 * 60)
        self.assertEqual(result.returncode, 1)
        self.assertIn("timed out", result.stderr)
        self.assertEqual(calls, [STATUS, ARCHIVES, "POST /server/restore"])

    def test_workflow_requires_a_world_and_reports_a_failed_drill_even_with_nobody_playing_checked(self):
        for action in ("drill", "archives"):
            result, calls = self.call([action, "none"], [], workflow=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(calls, [])
            self.assertIn("--world", self.summary.read_text())
        result, calls = self.call(["archives", "creative"], [listing(ROWS)], workflow=True)
        self.assertEqual((result.returncode, calls), (0, [ARCHIVES]))
        self.assertIn(NEWEST_ORDINARY, self.summary.read_text())
        result, calls = self.call(DRILL, [*RESTORING, READY, (202, {"state": "stopping"}), STOPPED], workflow=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.sent(), [{"world": "creative", "archive": NEWEST_ORDINARY}, {"world": "creative"}])
        summary = self.summary.read_text()
        for item in (NEWEST_ORDINARY, "Restore to ready", "Ready to stopped", "Total"):
            self.assertIn(item, summary)
        self.assertNotIn("private", summary)

        result, calls = self.call(DRILL, [*RESTORING, READY, (409, {"code": "players_online", "players": ["private"]})],
                                  workflow=True)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.sent(), [{"world": "creative", "archive": NEWEST_ORDINARY}, {"world": "creative"}])
        summary = self.summary.read_text()
        self.assertIn("players_online", summary)
        self.assertIn(NEWEST_ORDINARY, summary)
        self.assertNotIn("private", summary + result.stdout + result.stderr)
        self.assertTrue(summary.endswith("```\n"))

    def sent(self):
        return [json.loads(line) for line in self.bodies.read_text().splitlines()]

    def test_a_named_world_is_sent_and_followed_by_itself(self):
        completed, requests = self.call(["start", "--world", "creative"], [(202, {"state": "starting"}), (200, {"state": "ready"})])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(requests, ["POST /server/start", "GET /server?world=creative"])
        self.assertEqual(self.sent(), [{"world": "creative"}])
        completed, requests = self.call(["stop", "--world", "creative", "--force"], [(202, {"state": "stopping"}), (200, {"state": "stopped"})])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(requests, ["POST /server/stop", "GET /server?world=creative"])
        self.assertEqual(self.sent(), [{"world": "creative", "force": True}])
        completed, requests = self.call(["restore", "--world", "creative", "--archive", "20261016T031500Z.tar.gz"],
                                        [(202, {"state": "starting"}), (200, {"state": "ready"})])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(requests, ["POST /server/restore", "GET /server?world=creative"])
        self.assertEqual(self.sent(), [{"world": "creative", "archive": "20261016T031500Z.tar.gz"}])

    def test_without_a_world_nothing_names_one_so_the_launcher_uses_its_first(self):
        completed, requests = self.call(["start"], [(202, {"state": "starting"}), (200, {"state": "ready"})])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(requests, ["POST /server/start", "GET /server"])
        self.assertEqual(self.sent(), [])
        completed, _ = self.call(["stop", "--force"], [(200, {"state": "stopped"})])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(self.sent(), [{"force": True}])

    def test_an_unknown_world_is_red(self):
        completed, requests = self.call(["start", "--world", "nowhere"], [(409, {"code": "unknown_world"})])
        self.assertEqual(completed.returncode, 1)
        self.assertEqual(requests, ["POST /server/start"])
        self.assertIn("unknown_world", completed.stdout)
        self.assertIn("the launcher answered 409", completed.stderr)

    def test_status_reports_the_http_error_without_printing_a_private_response(self):
        completed, _ = self.call(["status", "--world", "survival"], [(502, {"Message": "private response"})])
        self.assertEqual(completed.returncode, 1)
        self.assertIn("the launcher answered 502", completed.stderr)
        self.assertNotIn("private response", completed.stdout + completed.stderr)

    def test_status_lists_every_world_or_answers_for_the_one_named(self):
        java = {"java": {"address": "creative.mc.example.net"}}
        worlds = [{"id": "survival", "name": "Survival", "state": "stopped", "connection": {}},
                  {"id": "creative", "name": "Creative", "state": "ready", "connection": java}]
        completed, requests = self.call(["status"], [(200, {"name": "Survival", "state": "stopped", "worlds": worlds})])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(requests, ["GET /server"])
        self.assertEqual([line.split() for line in completed.stdout.splitlines()],
                         [["survival", "stopped"], ["creative", "ready", "creative.mc.example.net"]])
        answer = {"name": "Creative", "state": "ready", "connection": java}
        completed, requests = self.call(["status", "--world", "creative"], [(200, answer)])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(requests, ["GET /server?world=creative"])
        self.assertEqual(json.loads(completed.stdout), answer)
        completed, _ = self.call(["status"], [(500, {"code": "internal"})])
        self.assertEqual(completed.returncode, 1)
        self.assertIn("internal", completed.stdout)

    def test_mods_lists_each_worlds_mods_and_a_switch_names_the_world_and_the_mod(self):
        def mods(enabled):
            return {"worlds": [{"id": "creative", "name": "Creative", "mods": [
                {"id": "fawe", "name": "FastAsyncWorldEdit", "version": "2.16.2", "summary": "Bulk building tools.",
                 "bedrock": "Works.", "default": True, "enabled": enabled}]}]}
        completed, requests = self.call(["mods"], [(200, mods(True))])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(requests, ["GET /mods"])
        self.assertEqual([line.split() for line in completed.stdout.splitlines()],
                         [["creative", "(Creative)"], ["fawe", "on", "FastAsyncWorldEdit", "2.16.2"]])
        completed, requests = self.call(["mod-off", "--world", "creative", "--mod", "fawe"], [(200, mods(False))])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(requests, ["POST /mods"])
        self.assertEqual(self.sent(), [{"world": "creative", "mod": "fawe", "enabled": False}])
        self.assertIn("fawe             off FastAsyncWorldEdit 2.16.2 (usually on)", completed.stdout)
        self.assertIn("fawe is off for creative from its next start", completed.stdout)
        completed, _ = self.call(["mod-on", "--world", "creative", "--mod", "fawe"], [(200, mods(True))])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(self.sent(), [{"world": "creative", "mod": "fawe", "enabled": True}])
        completed, requests = self.call(["mod-on", "--world", "creative", "--mod", "gsit"], [(409, {"code": "unknown_mod"})])
        self.assertEqual(completed.returncode, 1)
        self.assertIn("unknown_mod", completed.stdout)
        self.assertNotIn("from its next start", completed.stdout)

    def profile(self, **settings):
        path = self.tmp / "saved mods.json"
        mods = {name: {"enabled": enabled, "version": "1.2"} for name, enabled in settings.items()}
        path.write_text(json.dumps({"schema_version": 1, "world": "creative", "mods": mods}))
        return ["--world", "creative", "--file", str(path)]

    def test_profile_options_are_checked_before_credentials(self):
        args = self.profile(sit=True)
        for action in ("mods-save", "mods-preview", "mods-apply"):
            confirm = ["--confirm"] if action == "mods-apply" else []
            for bad in (args[2:], args[:2], [*args, "--world", "creative"], [*args, "--file", "other"],
                        [*args[:-1], ""], args[:-1], [*args, "--force"], [*args, "--mod", "sit"], [*args, "--archive", ""],
                        [*args, "--confirm"], *[["--world", world, *args[2:]]
                                                for world in ("", "none", "Creative", "x/y", "a" * 33)]):
                with self.subTest(action=action, bad=bad):
                    result, calls = self.call([action, *bad, *confirm], [], use_profile=True)
                    self.assertEqual((result.returncode, calls), (2, []))
        result, calls = self.call(["mods-apply", *args], [], use_profile=True)
        self.assertEqual((result.returncode, calls), (2, []))
        self.assertIn("preview", result.stderr.lower())
        self.assertIn("--confirm", result.stderr)
        for option in ("--archive", "--edition", "--player"):
            for flag in ("--file", "--confirm"):
                result, calls = self.call(["status", option, flag], [], use_profile=True)
                self.assertEqual((result.returncode, calls), (2, []), (option, flag))
        for action in (["status"], ["start"], ["stop"], ["restore", "--archive", NEWEST_ORDINARY],
                       ["archives", *args[:2]], ["drill", *args[:2]], RELEASE, ["mods"],
                       ["mod-on", *args[:2], "--mod", "sit"], ["mod-off", *args[:2], "--mod", "sit"],
                       ["allowlist-add", "--edition", "java", "--player", "AlexTest"],
                       ["allowlist-remove", "--edition", "java", "--player", "AlexTest"]):
            for option in (args[2:], ["--confirm"]):
                result, calls = self.call([*action, *option], [], use_profile=True)
                self.assertEqual((result.returncode, calls), (2, []), (action, option))

    def test_bad_files_and_wrong_world_fail_before_credentials(self):
        args = self.profile(sit=True)
        path = Path(args[-1])
        valid = json.loads(path.read_text())
        result, calls = self.call(["mods-save", *args[:-1], str(self.tmp)], [], use_profile=True)
        self.assertEqual((result.returncode, calls), (1, []))
        for action in (["mods-preview"], ["mods-apply", "--confirm"]):
            for contents in ("private", json.dumps({**valid, "schema_version": 2}),
                             json.dumps({**valid, "world": "survival"}), None):
                with self.subTest(action=action, contents=contents):
                    if contents is None:
                        path.unlink()
                    else:
                        path.write_text(contents)
                    result, calls = self.call([*action, *args], [], use_profile=True)
                    self.assertEqual((result.returncode, calls), (1, []))

    def test_mod_profile_task_targets_quote_paths_and_require_explicit_confirmation(self):
        path = self.tmp / "two words ' $(echo oops).json"
        args = ["WORLD=creative", f"FILE={path}"]
        for action in ("server:mods-save", "server:mods-preview", "server:mods-apply"):
            for missing in (args[:1], args[1:]):
                result, calls = self.call([action, *missing, "CONFIRM=1"], [], task=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(calls, [])
        desired, live = catalog(sit=True), catalog(sit=False)
        result, calls = self.call(["server:mods-save", *args], [desired], task=True)
        self.assertEqual((result.returncode, calls), (0, ["GET /mods"]), result.stderr)
        self.assertTrue(path.is_file())
        result, calls = self.call(["server:mods-preview", *args], [live], task=True)
        self.assertEqual((result.returncode, calls), (0, ["GET /mods"]), result.stderr)
        for confirmation in ([], ["CONFIRM=yes"], ["CONFIRM=0"]):
            result, calls = self.call(["server:mods-apply", *args, *confirmation], [], task=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(calls, [])
            self.assertIn("--confirm", result.stderr)
        result, calls = self.call(["server:mods-apply", *args, "CONFIRM=1"], [live, desired, desired], task=True)
        self.assertEqual((result.returncode, calls), (0, ["GET /mods", "POST /mods", "GET /mods"]), result.stderr)

    def test_mod_profile_save_only_writes_the_selected_world_and_available_versions(self):
        path = self.tmp / "new folder" / "mods.json"
        args = ["mods-save", "--file", str(path), "--world", "creative"]
        answer = catalog(sit=True, flan=False)
        del answer[1]["worlds"][1]["mods"][0]["version"]
        result, calls = self.call(args, [answer])
        self.assertEqual((result.returncode, calls), (0, ["GET /mods"]), result.stderr)
        expected = {"schema_version": 1, "world": "creative",
                    "mods": {"flan": {"enabled": False, "version": "1.2"}, "sit": {"enabled": True}}}
        saved = json.dumps(expected, indent=2, sort_keys=True) + "\n"
        self.assertEqual(path.read_text(), saved)
        for bad in (catalog(), (200, {"worlds": []}), (502, {"detail": "private"}), catalog(sit=1)):
            result, calls = self.call(args, [bad])
            self.assertEqual((result.returncode, calls), (1, ["GET /mods"]))
            self.assertEqual(path.read_text(), saved)

    def test_mod_profile_preview_and_apply_leave_new_mods_untouched(self):
        args = self.profile(sit=False, flan=True, spark=True)
        live = catalog(spark=True, lithium=False, sit=True, flan=False)
        result, calls = self.call(["mods-preview", *args], [live])
        self.assertEqual((result.returncode, calls), (0, ["GET /mods"]), result.stderr)
        self.assertRegex(result.stdout, r"flan.*off -> on.*1\.2")
        self.assertRegex(result.stdout, r"sit.*on -> off.*1\.2")
        self.assertRegex(result.stdout.lower(), r"already matching: 1")
        self.assertRegex(result.stdout.lower(), r"untouched.*lithium")
        self.assertIn("no changes", result.stdout.lower())
        self.assertIn("next start", result.stdout)
        first = catalog(spark=True, lithium=False, sit=True, flan=True)
        last = catalog(spark=True, lithium=False, sit=False, flan=True)
        result, calls = self.call(["mods-apply", *args, "--confirm"], [live, first, last, last])
        self.assertEqual((result.returncode, calls), (0, ["GET /mods", "POST /mods", "POST /mods", "GET /mods"]))
        self.assertEqual(self.sent(), [{"world": "creative", "mod": "flan", "enabled": True},
                                       {"world": "creative", "mod": "sit", "enabled": False}])
        self.assertIn("next start", result.stdout)

    def test_mod_profile_rejects_every_incompatibility_before_the_first_write(self):
        args = self.profile(flan=True, removed=True, sit=True)
        changed = catalog(flan=False, sit=True)
        changed[1]["worlds"][1]["mods"][1]["version"] = "1.3"
        for action in (["mods-preview"], ["mods-apply", "--confirm"]):
            for reply, issues in ((changed, ("removed", "sit", "1.2", "1.3")),
                                  ((200, {"worlds": []}), ("creative",)),
                                  ((502, {"detail": "private"}), ("502",))):
                result, calls = self.call([*action, *args], [reply])
                self.assertEqual((result.returncode, calls), (1, ["GET /mods"]))
                for issue in issues:
                    self.assertIn(issue, result.stderr)

    def test_mod_profile_resumes_only_the_four_outstanding_switches_then_writes_nothing(self):
        names = "abcdefg"
        args = ["mods-apply", *self.profile(**dict.fromkeys(reversed(names), True)), "--confirm"]
        states = [catalog(**{name: index < count for index, name in enumerate(names)}) for count in range(8)]
        writes = [{"world": "creative", "mod": name, "enabled": True} for name in names]
        result, calls = self.call(args, [*states[:4], ("curl_error", "private"), states[3]])
        self.assertEqual((result.returncode, calls), (1, ["GET /mods", *(["POST /mods"] * 4), "GET /mods"]))
        self.assertEqual(self.sent(), writes[:4])
        report = result.stdout + result.stderr
        self.assertIn("Confirmed changes: a, b, c\n", report)
        self.assertIn("Unknowns: none\n", report)
        self.assertIn("Remaining differences: d, e, f, g\n", report)
        self.assertIn("preview", report.lower())
        result, calls = self.call(args, [*states[3:], states[-1]])
        self.assertEqual((result.returncode, calls), (0, ["GET /mods", *(["POST /mods"] * 4), "GET /mods"]))
        self.assertEqual(self.sent(), writes[3:])
        result, calls = self.call(args, [states[-1]])
        self.assertEqual((result.returncode, calls), (0, ["GET /mods"]))
        self.assertEqual(self.sent(), [])
        self.assertIn("already matches", result.stdout)
        result, calls = self.call([*args[:2], "survival", *args[3:]], [], use_profile=True)
        self.assertEqual((result.returncode, calls), (1, []))

    def test_mod_profile_uncertain_writes_are_never_retried_and_read_back_once(self):
        args = ["mods-apply", "--confirm", *self.profile(a=True, b=True, c=True)]
        initial = catalog(a=False, b=False, c=False)
        first = catalog(a=True, b=False, c=False)
        second = catalog(a=True, b=True, c=False)
        for interrupted in (("curl_error", "private abc123"), (502, {"detail": "private"}),
                            ("invalid_json", None), (200, {"detail": "private"})):
            for readback, confirmed, unknown in ((second, "a, b", "none"), ((503, {"detail": "private"}), "a", "b")):
                with self.subTest(interrupted=interrupted, readback=readback):
                    result, calls = self.call(args, [initial, first, interrupted, readback])
                    self.assertEqual((result.returncode, calls), (1, ["GET /mods", "POST /mods", "POST /mods", "GET /mods"]))
                    report = result.stdout + result.stderr
                    self.assertIn("uncertain", report.lower())
                    self.assertIn(f"Confirmed changes: {confirmed}\n", report)
                    self.assertIn(f"Unknowns: {unknown}\n", report)
                    self.assertIn("Remaining differences: c\n", report)
                    if unknown == "b":
                        self.assertIn("read-back failed", report.lower())
        flags = self.curl_args.read_text().splitlines()
        for flag in ("--disable", "--connect-timeout", "15", "--max-time", "60", "aws:amz:us-west-2:lambda"):
            self.assertEqual(flags.count(flag), 4)
        self.assertEqual(flags[0], "--disable")
        self.assertNotIn("--retry", flags)

    def test_mod_profile_refusal_is_a_known_difference_even_without_readback(self):
        args = ["mods-apply", "--confirm", *self.profile(a=True, b=True)]
        for status, code in ((409, "unknown_mod"), (409, "unknown_world"), (400, "bad_request"), (403, "private!")):
            result, calls = self.call(args, [catalog(a=False, b=False), (status, {"code": code, "detail": "private"}),
                                             ("curl_error", "private")])
            self.assertEqual((result.returncode, calls), (1, ["GET /mods", "POST /mods", "GET /mods"]))
            report = result.stdout + result.stderr
            self.assertIn(str(status), report)
            if status != 403:
                self.assertIn(code, report)
            self.assertIn("Remaining differences: a, b\n", report)
            self.assertIn("Unknowns: none", report)

    def test_mod_profile_stops_on_a_mismatch_or_drift_in_any_profile_mod(self):
        args = ["mods-apply", "--confirm", *self.profile(a=True, b=True, c=True)]
        initial = catalog(a=False, b=False, c=True)
        upgraded = catalog(a=True, b=False, c=True)
        upgraded[1]["worlds"][1]["mods"][0]["version"] = "2"
        for post in (initial, upgraded, catalog(a=True, b=False, c=False), catalog(a=True, b=True, c=True),
                     catalog(a=True, b=False)):
            result, calls = self.call(args, [initial, post, catalog(a=True, b=False)])
            self.assertEqual((result.returncode, calls), (1, ["GET /mods", "POST /mods", "GET /mods"]))
            report = result.stdout + result.stderr
            self.assertIn("conflict", report.lower())
            self.assertIn("Confirmed changes: a\n", report)
            self.assertIn("Unknowns: c\n", report)
            self.assertIn("Remaining differences: b\n", report)

    def test_mod_profile_requires_a_matching_final_readback(self):
        args = ["mods-apply", "--confirm", *self.profile(sit=False)]
        initial = catalog(sit=True)
        for readback in (initial, (502, {"detail": "private"}), ("invalid_json", None)):
            result, calls = self.call(args, [initial, catalog(sit=False), readback])
            self.assertEqual((result.returncode, calls), (1, ["GET /mods", "POST /mods", "GET /mods"]))
            self.assertIn("read-back", (result.stdout + result.stderr).lower())

    def test_mod_profile_conflict_with_failed_readback_marks_drifted_switches_unknown(self):
        args = ["mods-apply", "--confirm", *self.profile(a=True, b=True, c=True, d=True)]
        initial = catalog(a=False, b=False, c=True, d=False)
        first = catalog(a=True, b=False, c=True, d=False)
        drifted = catalog(a=False, b=True, c=False, d=False)
        result, calls = self.call(args, [initial, first, drifted, (503, {"detail": "private"})])
        self.assertEqual((result.returncode, calls), (1, ["GET /mods", "POST /mods", "POST /mods", "GET /mods"]))
        report = result.stdout + result.stderr
        self.assertIn("Confirmed changes: none\n", report)
        self.assertIn("Unknowns: a, b, c\n", report)
        self.assertIn("Remaining differences: d\n", report)

    def test_mod_profile_http_408_and_mid_apply_unknown_world_mark_unknowns_when_readback_fails(self):
        args = ["mods-apply", "--confirm", *self.profile(a=True, b=True)]
        initial = catalog(a=False, b=False)
        first = catalog(a=True, b=False)
        result, calls = self.call(args, [initial, first, (408, {"detail": "private"}), (503, {"detail": "private"})])
        self.assertEqual((result.returncode, calls), (1, ["GET /mods", "POST /mods", "POST /mods", "GET /mods"]))
        report = result.stdout + result.stderr
        self.assertIn("uncertain", report.lower())
        self.assertIn("Confirmed changes: a\n", report)
        self.assertIn("Unknowns: b\n", report)
        self.assertIn("Remaining differences: none\n", report)

        result, calls = self.call(args, [initial, first, (200, {"worlds": []}), (503, {"detail": "private"})])
        self.assertEqual((result.returncode, calls), (1, ["GET /mods", "POST /mods", "POST /mods", "GET /mods"]))
        report = result.stdout + result.stderr
        self.assertIn("conflict", report.lower())
        self.assertIn("Confirmed changes: none\n", report)
        self.assertIn("Unknowns: a, b\n", report)
        self.assertIn("Remaining differences: none\n", report)

    def test_an_allowlist_change_takes_no_world_and_says_which_running_worlds_it_reached(self):
        answer = {"edition": "java", "operation": "add", "allowlist": "updated", "worlds": ["creative"]}
        completed, requests = self.call(["allowlist-add", "--edition", "java", "--player", "ExamplePlayer"], [(200, answer)])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(requests, ["POST /server/allowlist"])
        self.assertEqual(self.sent(), [{"operation": "add", "edition": "java", "name": "ExamplePlayer"}])
        self.assertIn("running worlds changed now: creative", completed.stdout)
        completed, _ = self.call(["allowlist-remove", "--edition", "bedrock", "--player", "Example Player"], [(200, dict(answer, worlds=[]))])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("no world is running", completed.stdout)
        completed, _ = self.call(["allowlist-add", "--edition", "java", "--player", "ExamplePlayer"], [(409, {"code": "unknown_player"})])
        self.assertEqual(completed.returncode, 1)
        self.assertEqual(completed.stdout.strip(), json.dumps({"code": "unknown_player"}))

    def test_a_bad_or_misplaced_world_or_mod_is_refused_before_any_request(self):
        for action in (["start", "--world"], ["start", "--world", ""], ["start", "--world", "Creative"], ["status", "--world", "a b"],
                       ["stop", "--world", "x&force=1"], ["mod-on", "--world", "creative"], ["mod-off", "--mod", "fawe"],
                       ["mod-on", "--world", "creative", "--mod", "../fawe"], ["mods", "--world", "creative"],
                       ["allowlist-add", "--world", "creative", "--edition", "java", "--player", "ExamplePlayer"]):
            with self.subTest(action=action):
                completed, requests = self.call(action, [])
                self.assertEqual(completed.returncode, 2, completed.stderr)
                self.assertEqual(requests, [])
                self.assertIn("usage:", completed.stderr)


if __name__ == "__main__":
    unittest.main()
