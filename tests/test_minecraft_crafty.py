import contextlib
import datetime
import errno
import hashlib
import http.client
import io
import json
import os
import shutil
import socket
import stat
import subprocess
import threading
import time
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
import unittest.mock
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import minecraft_crafty as crafty  # noqa: E402
import minecraft_content as content  # noqa: E402

SERVER_ID = "0f0e0d0c-0b0a-4908-8706-050403020100"


def config(root: Path, instance: str = "family") -> dict:
    return {
        "schema_version": 1, "runtime": "crafty", "crafty_url": "https://127.0.0.1:8443",
        "token_file": "/etc/minecraft/crafty-api.token", "data_root": str(root),
        "instances": {instance: {"server_name": instance, "java_port": 25565}},
        "backup": {"bucket": "family-backups", "region": "us-west-2"},
        "timeouts": {"start": 60, "stop": 60},
    }


def provisioned(root: Path, instance: str = "family") -> Path:
    """Mark the host as one a start has finished setting up, as every host that has run a game is."""
    marker = root / "crafty" / "state" / f"{instance}-provisioned"
    crafty.write_durably(marker, {"restored": None})
    return marker


class FakeAPI:
    def __init__(self, running=False, start_after=1, stop_after=1, name="family"):
        self.name = name
        self.is_running = running
        self.start_after = start_after
        self.stop_after = stop_after
        self.pending = None
        self.actions = []
        self.created = []
        self.no_servers = False
        self.console = []
        self.on_console = None
        self.command = "java -Xms1024M -Xmx5120M -jar fabric-server-launch.jar nogui"
        self.crash_detection = False
        self.patches = []
        self.patch_overrides = {}
        self.log = []

    def request(self, method, path, body=None, text=None):
        if path.endswith("/stdin"):
            if not self.is_running:
                raise crafty.CraftyError("Crafty API POST request was refused")
            self.console.append((path.split("/")[-2], text))
            if self.on_console:
                self.on_console(text)
            return {"status": "ok"}
        if path == "/api/v2/servers" and method == "POST":
            self.created.append(body)
            self.no_servers = False
            return {"status": "ok", "data": {"new_server_id": SERVER_ID}}
        if path == "/api/v2/servers":
            if self.no_servers:
                return {"status": "ok", "data": []}
            return {"status": "ok", "data": [{"server_id": SERVER_ID, "server_name": self.name, "path": f"/crafty/servers/{SERVER_ID}"}]}
        if path.endswith("/stats"):
            if self.pending:
                action, remaining = self.pending
                if remaining <= 0:
                    self.is_running = action == "start_server"
                    self.pending = None
                else:
                    self.pending = (action, remaining - 1)
            return {"status": "ok", "data": {"running": self.is_running}}
        if "/action/" in path:
            action = path.rsplit("/", 1)[-1]
            self.actions.append(action)
            self.log.append(action)
            self.pending = (action, self.start_after if action == "start_server" else self.stop_after)
            return {"status": "ok"}
        if path == f"/api/v2/servers/{SERVER_ID}" and method == "GET":
            self.log.append("settings")
            return {"status": "ok", "data": {"server_id": SERVER_ID, "execution_command": self.command,
                                             "crash_detection": self.crash_detection}}
        if path == f"/api/v2/servers/{SERVER_ID}" and method == "PATCH":
            self.patches.append(body)
            self.log.append("patch")
            stored = body | self.patch_overrides
            self.command = stored.get("execution_command", self.command)
            self.crash_detection = stored.get("crash_detection", self.crash_detection)
            return {"status": "ok"}
        raise AssertionError(path)


def member(name: str, kind=tarfile.REGTYPE, data: bytes = b"", linkname: str = "") -> tuple:
    """One archive member and its content, for archives a stop would never write."""
    info = tarfile.TarInfo(name)
    info.type, info.linkname, info.mode = kind, linkname, 0o755 if kind == tarfile.DIRTYPE else 0o644
    info.size = len(data) if kind == tarfile.REGTYPE else 0
    return info, data if kind == tarfile.REGTYPE else None


class FakeHost:
    def __init__(self, api):
        self.api = api
        self.clock = 0.0
        self.calls = []
        self.stored = {}
        self.metadata = {}
        self.copies = []
        self.compose = None
        self.compose_failures = 0
        self.on_compose_up = None
        self.bootstrapped = None
        self.on_start_service = None
        self.address = "34.212.10.20"
        self.artifacts = {}
        self.failing_downloads = set()
        self.working = set()  # (st_dev, st_ino) of the folders a game works in
        self.on_flush = None

    def works_in(self, folder):
        if self.working is None:
            raise OSError("the process table could not be read")
        info = os.stat(folder, follow_symlinks=False)
        return (info.st_dev, info.st_ino) in self.working

    def read_compose(self):
        return self.compose.read_bytes() if self.compose.exists() else None

    def write_compose(self, content):
        self.calls.append(("compose", "write"))
        self.compose.write_bytes(content)

    def compose_up(self):
        self.calls.append(("compose", "up"))
        if self.compose_failures:
            self.compose_failures -= 1
            raise crafty.CraftyError("docker compose did not bring Crafty up")
        if self.on_compose_up:
            self.on_compose_up()

    def start_service(self):
        self.calls.append(("service", "start"))
        if self.on_start_service:
            self.on_start_service()

    def public_ipv4(self):
        self.calls.append(("imds",))
        if self.address is None:
            raise crafty.CraftyError("cannot read the host's public IPv4 for NetherNet")
        return self.address

    def fetch(self, url, sha256, target):
        self.calls.append(("fetch", url))
        data = self.artifacts[url]
        if url in self.failing_downloads or hashlib.sha256(data).hexdigest() != sha256:
            raise crafty.CraftyError("download failed")
        target.write_bytes(data)

    def monotonic(self):
        return self.clock

    def sleep(self, seconds):
        self.clock += seconds

    def now(self):
        return datetime.datetime(2026, 10, 10, 18, 0, 0, tzinfo=datetime.timezone.utc)

    def port_open(self, port):
        return self.api.is_running

    boot = "boot-1"

    def boot_id(self):
        return self.boot

    def flush(self):
        self.calls.append(("flush",))
        if self.on_flush:
            self.on_flush()

    def lock(self, path):
        return contextlib.nullcontext()

    def download(self, region, bucket, key, read):
        self.calls.append(("s3", "cp-down", key))
        read(io.BytesIO(self.stored[key]))

    def upload(self, region, bucket, key, expected_size, write):
        self.calls.append(("s3", "cp", key))
        sink = io.BytesIO()
        write(sink)
        self.stored[key] = sink.getvalue()

    def storage(self, root):
        return {"size_bytes": 100, "available_bytes": 60, "used_percent": 40}

    reading_failure = None

    def store_reading(self, region, bucket, key, body):
        self.calls.append(("s3", "put-reading", key))
        if self.reading_failure:
            raise self.reading_failure
        if body is None:
            self.stored[key] = b""
        elif key in self.stored:
            raise crafty.CraftyError("AWS put-object failed")
        else:
            self.stored[key] = body.read_bytes()

    def aws(self, region, *arguments):
        self.calls.append(arguments)
        operation = arguments[1]
        key = arguments[arguments.index("--key") + 1] if "--key" in arguments else None
        if operation == "cp":
            bucket = "s3://family-backups/"
            source, target = arguments[2:4]
            if (arguments[0] != "s3" or not source.startswith(bucket) or not target.startswith(bucket)
                    or arguments[4:] != ("--copy-props", "none", "--only-show-errors") or source == target):
                raise AssertionError(arguments)
            self.copies.append((source, target))
            self.stored[target[len(bucket):]] = self.stored[source[len(bucket):]]
            return {}
        if operation == "put-object":
            body = Path(arguments[arguments.index("--body") + 1]).read_bytes()
            self.stored[key] = body
            return {}
        if operation == "head-object":
            return {"ContentLength": len(self.stored[key]), "Metadata": self.metadata.get(key, {})}
        if operation == "get-object":
            if key not in self.stored:
                raise crafty.CraftyError("AWS get-object failed")
            Path(arguments[-1]).write_bytes(self.stored[key])
            return {}
        if operation == "list-objects-v2":
            prefix = arguments[arguments.index("--prefix") + 1]
            return {"Contents": [{"Key": key, "Size": len(data)} for key, data in self.stored.items() if key.startswith(prefix)]}
        if operation == "delete-object":
            self.stored.pop(key, None)
            return {}
        raise AssertionError(operation)


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        server_dir = self.root / "crafty" / "servers" / SERVER_ID
        (server_dir / "survival").mkdir(parents=True)
        (server_dir / "survival" / "level.dat").write_bytes(b"world")
        (server_dir / "server.properties").write_bytes(b"level-name=survival\n")
        self.marker = provisioned(self.root)

    def tearDown(self):
        self.temporary.cleanup()

    def adapter(self, api):
        host = FakeHost(api)
        return crafty.Adapter(config(self.root), api, host), host

    def test_start_waits_for_crafty_and_the_java_port(self):
        api = FakeAPI()
        adapter, _ = self.adapter(api)
        result = adapter.start("family")
        self.assertEqual(api.actions, ["start_server"])
        self.assertEqual(result["application"], "running")
        self.assertTrue(result["ready"])
        self.assertEqual(result["backup"], "pending")
        self.assertEqual(result["storage"]["used_percent"], 40)

    def test_start_without_a_manifest_enables_crash_detection_and_leaves_the_command_alone(self):
        api = FakeAPI()
        api.command = "custom launch"
        adapter, _ = self.adapter(api)
        properties = self.root / "crafty" / "servers" / SERVER_ID / "server.properties"
        properties.write_bytes(b"custom=value")
        self.assertNotIn("changed_properties", adapter.start("family"))
        self.assertEqual(properties.read_bytes(), b"custom=value")
        self.assertEqual(api.patches, [{"crash_detection": True}])
        self.assertEqual(api.log, ["settings", "patch", "settings", "start_server"])
        self.assertEqual(api.command, "custom launch")
        api.is_running = False
        api.log.clear()
        adapter.start("family")
        self.assertEqual(api.log, ["settings", "start_server"])

    def test_start_requires_crafty_to_keep_crash_detection_as_a_boolean(self):
        api = FakeAPI()
        api.crash_detection = 1
        api.patch_overrides["crash_detection"] = 1
        adapter, _ = self.adapter(api)
        with self.assertRaisesRegex(crafty.CraftyError, "crash detection"):
            adapter.start("family")
        self.assertEqual(api.log, ["settings", "patch", "settings"])
        self.assertIs(api.patches[0]["crash_detection"], True)

    def test_start_waits_for_crafty_to_boot(self):
        api = FakeAPI()
        original, attempts = api.request, []

        def request(method, path, *rest):
            attempts.append(path)
            if len(attempts) < 3:
                raise crafty.CraftyError("Crafty API GET request failed")
            return original(method, path, *rest)

        api.request = request
        adapter, _ = self.adapter(api)
        self.assertTrue(adapter.start("family")["ready"])

    def test_start_of_a_running_server_sends_no_action(self):
        api = FakeAPI(running=True)
        adapter, _ = self.adapter(api)
        adapter.start("family")
        self.assertEqual(api.log, [])

    def test_start_times_out_without_reporting_ready(self):
        api = FakeAPI(start_after=10_000)
        adapter, _ = self.adapter(api)
        with self.assertRaises(crafty.CraftyError):
            adapter.start("family")

    def test_drain_stops_then_stores_a_verified_archive(self):
        api = FakeAPI(running=True)
        adapter, host = self.adapter(api)
        result = adapter.host_drain()
        self.assertEqual(api.actions, ["stop_server"])
        self.assertEqual(result, {"draining": True, "instances": {"family": {"instance": "family", "application": "stopped", "backup": "complete"}}})
        key = "instances/family/crafty/20261010T180000Z.tar.gz"
        self.assertIn(("s3", "cp", key), host.calls)
        digest = hashlib.sha256(host.stored[key]).hexdigest()
        self.assertEqual(host.stored[f"{key}.sha256"], f"{digest}  20261010T180000Z.tar.gz\n".encode())
        put = next(call for call in host.calls if call[1] == "put-object")
        self.assertIn("--if-none-match", put)
        state = json.loads((self.root / "crafty" / "state" / "family.json").read_text())
        self.assertEqual((state["key"], state["sha256"]), (key, digest))
        self.assertFalse(any((self.root / "crafty" / "staging").iterdir()))
        with tarfile.open(fileobj=io.BytesIO(host.stored[key])) as bundle:
            self.assertEqual(bundle.extractfile("family/survival/level.dat").read(), b"world")

    def test_drain_blocks_starts_until_the_host_reboots(self):
        api = FakeAPI(running=True)
        api.crash_detection = True
        adapter, host = self.adapter(api)
        adapter.host_drain()
        self.assertEqual(api.log, ["stop_server", "settings", "patch", "settings"])
        self.assertIs(api.crash_detection, False)
        self.assertTrue(adapter.host_status()["draining"])
        with self.assertRaises(crafty.CraftyError):
            adapter.start("family")
        self.assertEqual(api.actions, ["stop_server"])
        host.boot = "boot-2"
        self.assertFalse(adapter.host_status()["draining"])
        self.assertTrue(adapter.start("family")["ready"])
        self.assertEqual(api.patches, [{"crash_detection": False}, {"crash_detection": True}])
        self.assertIs(api.crash_detection, True)

    def pending_restart_on_storage(self, api, host):
        # Crafty's watcher checks the current setting when it handles the crash.
        api.crash_detection = True
        aws = host.aws

        def check_crash_then_aws(*arguments):
            host.aws = aws
            if api.crash_detection:
                api.is_running = True
            return aws(*arguments)

        host.aws = check_crash_then_aws

    def test_stop_disarms_a_pending_restart_before_archiving_an_already_crashed_game(self):
        api = FakeAPI()
        adapter, host = self.adapter(api)
        self.pending_restart_on_storage(api, host)
        self.assertEqual(adapter.stop("family")["backup"], "complete")
        self.assertEqual(api.log, ["settings", "patch", "settings"])
        self.assertEqual(api.patches, [{"crash_detection": False}])
        self.assertFalse(api.is_running)
        self.assertIn("instances/family/crafty/20261010T180000Z.tar.gz.sha256", host.stored)

    def test_a_watcher_retires_even_if_the_reply_to_disabling_it_is_lost(self):
        api = FakeAPI()
        adapter, host = self.adapter(api)
        self.archived(adapter, host)
        key = "instances/family/crafty/20261010T180000Z.tar.gz"
        api.crash_detection = True
        checks = []
        request = api.request

        def lose_reply(method, path, body=None):
            reply = request(method, path, body)
            if method == "PATCH":
                raise crafty.CraftyError("lost reply")
            return reply

        def tick(seconds):
            FakeHost.sleep(host, seconds)
            if host.monotonic() >= 30 and not checks:
                checks.append(api.crash_detection)

        host.sleep = tick
        api.request = lose_reply
        with self.assertRaisesRegex(crafty.CraftyError, "lost reply"):
            adapter.restore("family", key)
        api.request = request
        adapter.restore("family", key)
        self.assertTrue(adapter.start("family")["ready"])
        self.assertEqual(checks, [False])
        self.assertIs(api.crash_detection, True)
        self.assertEqual(api.actions, ["start_server"])

    def test_drain_requires_a_boolean_false_before_archiving(self):
        api = FakeAPI(running=True)
        api.crash_detection = True
        api.patch_overrides["crash_detection"] = 0
        adapter, host = self.adapter(api)
        with self.assertRaisesRegex(crafty.CraftyError, "crash detection"):
            adapter.host_drain()
        self.assertEqual(api.log, ["stop_server", "settings", "patch", "settings"])
        self.assertIs(api.patches[0]["crash_detection"], False)
        self.assertEqual(host.calls, [])
        self.assertTrue(adapter.draining())
        api.patch_overrides.clear()
        self.assertEqual(adapter.host_drain()["instances"]["family"]["backup"], "complete")
        self.assertIs(api.crash_detection, False)
        self.assertEqual(api.actions, ["stop_server"])

    def test_shutdown_drain_after_an_operator_stop_does_not_archive_again(self):
        api = FakeAPI(running=True)
        adapter, host = self.adapter(api)
        adapter.host_drain()
        stored = dict(host.stored)
        barrier = self.root / "crafty" / "state" / "host-drain.json"
        before = barrier.stat()
        api.crash_detection = True
        api.patch_overrides["crash_detection"] = True
        with self.assertRaisesRegex(crafty.CraftyError, "crash detection"):
            adapter.host_drain()
        api.patch_overrides.clear()
        result = adapter.host_drain()
        self.assertIs(api.crash_detection, False)
        self.assertEqual(api.patches, [{"crash_detection": False}] * 2)
        self.assertEqual(adapter.host_drain(), result)
        self.assertEqual(len(api.patches), 2)
        self.assertTrue(os.path.samestat(before, barrier.stat()))
        self.assertEqual(sum(call[:2] == ("s3", "cp") for call in host.calls), 1)
        self.assertEqual(host.stored, stored)
        self.assertEqual(result["instances"]["family"], {"instance": "family", "application": "stopped", "backup": "complete"})

    def played_server(self):
        folder = self.root / "crafty" / "servers" / SERVER_ID
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "level.dat").write_bytes(b"first session")
        return folder

    def archived(self, adapter, host):
        """Stop the running server, storing its archive, then start the host again, as before a launcher restore."""
        adapter.host_drain()
        host.boot = "boot-2"

    def test_shutdown_drain_archives_again_after_play_from_the_crafty_ui(self):
        folder = self.played_server()
        api = FakeAPI(running=True)
        adapter, host = self.adapter(api)
        adapter.host_drain()
        # The EC2 stop failed, and the admin then played and stopped from Crafty's own UI.
        (folder / "level.dat").write_bytes(b"second session")
        host.now = lambda: datetime.datetime(2026, 10, 10, 19, 0, 0, tzinfo=datetime.timezone.utc)
        adapter.host_drain()
        self.assertEqual(sum(call[:2] == ("s3", "cp") for call in host.calls), 2)

    def test_restore_replaces_the_server_folder_with_a_verified_archive(self):
        folder = self.played_server()
        api = FakeAPI(running=True)
        api.crash_detection = True
        adapter, host = self.adapter(api)
        self.archived(adapter, host)
        key = "instances/family/crafty/20261010T180000Z.tar.gz"
        (folder / "level.dat").write_bytes(b"corrupted")
        (folder / "stray.txt").write_bytes(b"x")
        result = adapter.restore("family", key)
        self.assertEqual((folder / "level.dat").read_bytes(), b"first session")
        self.assertEqual(api.log, ["stop_server", "settings", "patch", "settings", "settings"])
        self.assertFalse(api.is_running)
        self.assertFalse((folder / "stray.txt").exists())
        self.assertEqual(result["restored"], key)
        self.assertEqual((Path(result["replaced"]) / "level.dat").read_bytes(), b"corrupted")

    def test_restore_disarms_a_pending_restart_before_reading_the_archive(self):
        folder = self.played_server()
        api = FakeAPI(running=True)
        adapter, host = self.adapter(api)
        self.archived(adapter, host)
        (folder / "level.dat").write_bytes(b"current")
        adapter.manifest = content_manifest()
        api.command = "custom launch"
        api.log.clear()
        host.calls.clear()
        self.pending_restart_on_storage(api, host)
        key = "instances/family/crafty/20261010T180000Z.tar.gz"
        api.patch_overrides["crash_detection"] = True
        with self.assertRaisesRegex(crafty.CraftyError, "crash detection"):
            adapter.restore("family", key)
        self.assertEqual(host.calls, [])
        self.assertEqual((folder / "level.dat").read_bytes(), b"current")
        api.patch_overrides.clear()
        adapter.restore("family", key)
        self.assertEqual(api.log, ["settings", "patch", "settings"] * 2)
        self.assertEqual(api.patches, [{"crash_detection": False}] * 2)
        self.assertEqual(api.command, "custom launch")
        self.assertFalse(api.is_running)
        self.assertEqual((folder / "level.dat").read_bytes(), b"first session")

    def test_restore_reads_the_checksum_older_archives_keep_in_metadata(self):
        folder = self.played_server()
        api = FakeAPI(running=True)
        adapter, host = self.adapter(api)
        self.archived(adapter, host)
        key = "instances/family/crafty/20261010T180000Z.tar.gz"
        host.metadata[key] = {"sha256": host.stored.pop(key + ".sha256").split()[0].decode()}
        (folder / "level.dat").write_bytes(b"corrupted")
        adapter.restore("family", key)
        self.assertEqual((folder / "level.dat").read_bytes(), b"first session")

    def test_restore_refuses_a_running_server_a_bad_checksum_or_a_foreign_key(self):
        folder = self.played_server()
        api = FakeAPI(running=True)
        api.crash_detection = True
        adapter, host = self.adapter(api)
        key = "instances/family/crafty/20261010T180000Z.tar.gz"
        with self.assertRaisesRegex(crafty.CraftyError, "stop the server"):
            adapter.restore("family", key)  # still running
        self.assertEqual(api.log, [])
        self.archived(adapter, host)
        (folder / "level.dat").write_bytes(b"current")
        with self.assertRaisesRegex(crafty.CraftyError, "this instance's archives"):
            adapter.restore("family", "instances/other/crafty/20261010T180000Z.tar.gz")
        host.stored[key + ".sha256"] = b"0" * 64 + b"  x\n"
        with self.assertRaisesRegex(crafty.CraftyError, "does not match its recorded SHA-256"):
            adapter.restore("family", key)
        self.assertEqual((folder / "level.dat").read_bytes(), b"current")
        self.assertEqual(list((self.root / "crafty" / "staging").glob("restore-*")), [])

    def test_a_game_visible_only_on_the_host_keeps_its_watcher(self):
        api = FakeAPI()
        adapter, host = self.adapter(api)
        self.archived(adapter, host)
        host.calls.clear()
        host.now = lambda: datetime.datetime(2026, 10, 10, 19, 0, tzinfo=datetime.timezone.utc)
        api.crash_detection = True
        info = self.played_server().stat()
        host.working.add((info.st_dev, info.st_ino))
        with self.assertRaises(crafty.CraftyError):
            adapter.restore("family", "instances/family/crafty/20261010T180000Z.tar.gz")
        self.assertEqual(host.calls, [])
        with self.assertRaises(crafty.CraftyError):
            adapter.stop("family")
        self.assertEqual(api.patches, [])
        self.assertEqual(host.calls, [])

    def test_retried_drain_archives_a_server_that_has_no_recorded_state(self):
        self.played_server()
        api = FakeAPI()  # already stopped: the first drain was interrupted after Crafty's UI session
        adapter, host = self.adapter(api)
        crafty.write_durably(self.root / "crafty" / "state" / "host-drain.json", {"boot_id": "boot-1"})
        self.assertEqual(adapter.host_drain()["instances"]["family"]["backup"], "complete")
        self.assertEqual(sum(call[:2] == ("s3", "cp") for call in host.calls), 1)

    def test_a_restart_already_in_flight_blocks_stop_restore_and_repeat_drain(self):
        folder = self.played_server()
        api = FakeAPI(running=True)
        adapter, host = self.adapter(api)
        adapter.host_drain()
        stored = dict(host.stored)
        host.now = lambda: datetime.datetime(2026, 10, 10, 19, 0, tzinfo=datetime.timezone.utc)
        request = api.request

        def restart_during_patch(method, path, *args):
            if method == "PATCH":
                # The watcher committed to a restart just before the PATCH. Stats and the port still look down.
                info = folder.stat()
                host.working.add((info.st_dev, info.st_ino))
            return request(method, path, *args)

        api.request = restart_during_patch
        key = "instances/family/crafty/20261010T180000Z.tar.gz"
        for action, args in ((adapter.host_drain, ()), (adapter.stop, ("family",)), (adapter.restore, ("family", key))):
            with self.subTest(action=action.__name__):
                api.crash_detection = True
                host.calls.clear()
                host.working.clear()
                host.boot = "boot-1" if action == adapter.host_drain else "boot-2"
                with self.assertRaises(crafty.CraftyError):
                    action(*args)
                self.assertIs(api.crash_detection, False)
                self.assertEqual(host.calls, [])
                self.assertEqual(host.stored, stored)
                self.assertEqual((folder / "level.dat").read_bytes(), b"first session")

    def test_an_upload_that_cannot_be_verified_is_removed_from_s3(self):
        self.played_server()
        api = FakeAPI(running=True)
        adapter, host = self.adapter(api)
        original = host.aws

        def aws(region, *arguments):
            if arguments[1] == "put-object":
                raise crafty.CraftyError("AWS put-object failed")
            return original(region, *arguments)

        host.aws = aws
        with self.assertRaises(crafty.CraftyError):
            adapter.host_drain()
        self.assertEqual(host.stored, {})
        self.assertEqual(adapter.backup_state("family"), "failed")

    def test_prune_counts_only_archives_with_a_checksum(self):
        adapter, host = self.adapter(FakeAPI())
        prefix = "instances/family/crafty/"
        verified = [f"{prefix}202610{day:02d}T000000Z.tar.gz" for day in range(1, 16)]
        orphans = [f"{prefix}20261020T000000Z.tar.gz", f"{prefix}20261021T000000Z.tar.gz"]
        for key in verified:
            host.stored[key], host.stored[key + ".sha256"] = b"a", b"b"
        for key in orphans:
            host.stored[key] = b"a"
        adapter.prune({"bucket": "family-backups", "region": "us-west-2"}, prefix)
        kept = sorted(key for key in host.stored if key.endswith(".tar.gz") and key + ".sha256" in host.stored)
        self.assertEqual(kept, verified[1:])
        self.assertNotIn(verified[0], host.stored)

    def test_restore_refuses_to_swap_under_a_server_started_meanwhile(self):
        folder = self.played_server()
        api = FakeAPI(running=True)
        adapter, host = self.adapter(api)
        self.archived(adapter, host)
        (folder / "level.dat").write_bytes(b"current")
        download = host.download

        def download_then_started(*arguments):
            download(*arguments)
            api.is_running = True

        host.download = download_then_started
        with self.assertRaisesRegex(crafty.CraftyError, "started during the restore"):
            adapter.restore("family", "instances/family/crafty/20261010T180000Z.tar.gz")
        self.assertEqual((folder / "level.dat").read_bytes(), b"current")

    def test_restore_puts_the_original_folder_back_when_the_swap_fails(self):
        folder = self.played_server()
        api = FakeAPI(running=True)
        adapter, host = self.adapter(api)
        self.archived(adapter, host)
        (folder / "level.dat").write_bytes(b"current")
        real, failed = Path.rename, []

        def rename(path, target):
            if Path(target) == folder and not failed:
                failed.append(path)
                raise OSError("disk error")
            return real(path, target)

        with unittest.mock.patch.object(Path, "rename", rename):
            with self.assertRaises(OSError):
                adapter.restore("family", "instances/family/crafty/20261010T180000Z.tar.gz")
        self.assertEqual((folder / "level.dat").read_bytes(), b"current")

    def test_restore_waits_for_crafty_to_boot(self):
        folder = self.played_server()
        api = FakeAPI(running=True)
        adapter, host = self.adapter(api)
        self.archived(adapter, host)
        (folder / "level.dat").write_bytes(b"corrupted")
        original, attempts = api.request, []

        def request(method, path, *rest):
            attempts.append(path)
            if len(attempts) < 3:
                raise crafty.CraftyError("Crafty API GET request failed")
            return original(method, path, *rest)

        api.request = request
        started = host.clock
        adapter.restore("family", "instances/family/crafty/20261010T180000Z.tar.gz")
        self.assertEqual((folder / "level.dat").read_bytes(), b"first session")
        self.assertEqual(host.clock - started, 10)

    def test_restore_refuses_a_world_host_that_has_not_finished_its_first_start(self):
        self.played_server()
        self.marker.unlink()
        api = FakeAPI(running=False)
        adapter, host = self.adapter(api)
        key = "instances/family/crafty/20261010T180000Z.tar.gz"
        with self.assertRaisesRegex(crafty.CraftyError, "^start the world once before restoring an archive into it$"):
            adapter.restore("family", key)
        self.assertNotIn(("s3", "cp-down", key), host.calls)

    def test_restore_refuses_while_the_host_is_draining(self):
        folder = self.played_server()
        api = FakeAPI(running=True)
        adapter, host = self.adapter(api)
        adapter.host_drain()  # the same boot: the launcher has not stopped the host yet
        (folder / "level.dat").write_bytes(b"current")
        key = "instances/family/crafty/20261010T180000Z.tar.gz"
        with self.assertRaisesRegex(crafty.CraftyError, "^host is draining; finish stopping the host before restoring$"):
            adapter.restore("family", key)
        self.assertEqual((folder / "level.dat").read_bytes(), b"current")
        self.assertNotIn(("s3", "cp-down", key), host.calls)

    def test_restore_removes_earlier_leftovers_and_nothing_else(self):
        self.played_server()
        api = FakeAPI(running=True)
        adapter, host = self.adapter(api)
        self.archived(adapter, host)
        staging = self.root / "crafty" / "staging"
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "level.dat").write_bytes(b"kept")
        for name in ("archived-family-20261001T000000Z", "archived-family-20261002T000000Z", "restore-abc_1234"):
            (staging / name / "world").mkdir(parents=True)
            (staging / name / "world" / "level.dat").write_bytes(b"old")
        # Another instance's folder, other work, folders named by hand, a file and a link are never removed, nor
        # anything a link points to. Nor is a replaced-* folder an earlier adapter left without checking its world.
        kept = ["content-abc12345", "archived-family-two-20261001T000000Z", "archived-family-20261003T000000Z", "restore-notes",
                "restore-old", "restore-old-copy", "restore-abc123456", "replaced-family-20261001T000000Z"]
        (staging / kept[0]).mkdir()
        (staging / kept[1]).mkdir()
        (staging / kept[2]).symlink_to(outside)
        (staging / kept[3]).write_bytes(b"a file")
        for name in kept[4:]:
            (staging / name).mkdir()
            (staging / name / "level.dat").write_bytes(b"kept")
        result = adapter.restore("family", "instances/family/crafty/20261010T180000Z.tar.gz")
        self.assertEqual(set(result), {"instance", "restored", "replaced"})
        self.assertEqual(result["replaced"], str(staging / "archived-family-20261010T180000Z"))
        self.assertEqual(sorted(path.name for path in staging.iterdir()), sorted([*kept, "archived-family-20261010T180000Z"]))
        self.assertEqual((outside / "level.dat").read_bytes(), b"kept")

    def test_restore_keeps_a_replaced_world_that_no_archive_holds(self):
        folder = self.played_server()
        api = FakeAPI(running=True)
        adapter, host = self.adapter(api)
        self.archived(adapter, host)
        staging = self.root / "crafty" / "staging"
        # Played again, then the host went down without a drain: this world is in no archive.
        (folder / "level.dat").write_bytes(b"third session, never archived")
        host.now = lambda: datetime.datetime(2026, 10, 11, 8, 0, tzinfo=datetime.timezone.utc)
        first = adapter.restore("family", "instances/family/crafty/20261010T180000Z.tar.gz")
        self.assertEqual(first["replaced"], str(staging / "unarchived-family-20261011T080000Z"))
        # The restored world is its archive's, so the next restore may remove the folder it replaces, but never
        # the unarchived one.
        host.now = lambda: datetime.datetime(2026, 10, 11, 8, 30, tzinfo=datetime.timezone.utc)
        second = adapter.restore("family", "instances/family/crafty/20261010T180000Z.tar.gz")
        self.assertEqual(second["replaced"], str(staging / "archived-family-20261011T083000Z"))
        host.now = lambda: datetime.datetime(2026, 10, 11, 9, 0, tzinfo=datetime.timezone.utc)
        adapter.restore("family", "instances/family/crafty/20261010T180000Z.tar.gz")
        self.assertEqual(sorted(path.name for path in staging.iterdir()),
                         ["archived-family-20261011T090000Z", "unarchived-family-20261011T080000Z"])
        self.assertEqual((staging / "unarchived-family-20261011T080000Z" / "level.dat").read_bytes(), b"third session, never archived")

    def test_restore_keeps_a_world_played_from_crafty_while_the_archive_downloaded(self):
        folder = self.played_server()
        api = FakeAPI(running=True)
        adapter, host = self.adapter(api)
        self.archived(adapter, host)
        staging = self.root / "crafty" / "staging"
        download = host.download

        def played_meanwhile(*arguments):
            # Started, played and stopped from Crafty's own UI while the archive streamed: stopped again at the swap.
            (folder / "level.dat").write_bytes(b"played during the download")
            download(*arguments)

        host.download = played_meanwhile
        host.now = lambda: datetime.datetime(2026, 10, 11, 8, 0, tzinfo=datetime.timezone.utc)
        first = adapter.restore("family", "instances/family/crafty/20261010T180000Z.tar.gz")
        self.assertEqual(first["replaced"], str(staging / "unarchived-family-20261011T080000Z"))
        self.assertEqual((staging / "unarchived-family-20261011T080000Z" / "level.dat").read_bytes(), b"played during the download")

    def test_restore_keeps_the_folder_it_moved_aside_when_crafty_starts_the_server_at_the_swap(self):
        # Started from Crafty's page just after the restore's last look. Crafty reports it at once, or only after its
        # half-second CPU sample, when only the host sees the game in its folder; or the look cannot be answered.
        for case in ("Crafty reports it", "only the host sees it", "the look fails", "no archive held the world"):
            with self.subTest(case=case):
                self.tearDown()
                self.setUp()
                folder = self.played_server()
                api = FakeAPI(running=True)
                adapter, host = self.adapter(api)
                self.archived(adapter, host)
                if case == "no archive held the world":
                    (folder / "level.dat").write_bytes(b"played since")
                staging = self.root / "crafty" / "staging"

                def started_at_the_swap():
                    if case == "Crafty reports it":
                        api.is_running = True
                    elif case == "the look fails":
                        host.working = None
                    else:
                        info = folder.stat()
                        host.working.add((info.st_dev, info.st_ino))
                    return datetime.datetime(2026, 10, 11, 8, 0, tzinfo=datetime.timezone.utc)

                host.now = started_at_the_swap
                with self.assertRaises(crafty.CraftyError) as caught:
                    adapter.restore("family", "instances/family/crafty/20261010T180000Z.tar.gz")
                self.assertEqual(str(caught.exception), "the server started as the restore swapped folders; kept "
                                 "staging/unarchived-family-20261011T080000Z; stop it, check which world it played, restore again")
                kept = staging / "unarchived-family-20261011T080000Z"
                self.assertEqual(sorted(path.name for path in staging.iterdir()), [kept.name])
                played = b"played since" if case == "no archive held the world" else b"first session"
                self.assertEqual((kept / "level.dat").read_bytes(), played)
                self.assertTrue((folder / "level.dat").exists())
                # Stopped and restored again, that folder stays.
                api.is_running, host.working = False, set()
                host.now = lambda: datetime.datetime(2026, 10, 11, 9, 0, tzinfo=datetime.timezone.utc)
                adapter.restore("family", "instances/family/crafty/20261010T180000Z.tar.gz")
                self.assertEqual((kept / "level.dat").read_bytes(), played)

    def test_restore_flushes_the_world_to_disk_before_recording_it(self):
        folder = self.played_server()
        api = FakeAPI(running=True)
        adapter, host = self.adapter(api)
        self.archived(adapter, host)
        state = adapter.state_path("family")
        before, seen = state.read_bytes(), []
        # At the flush the archive is in place, but the record still describes the world from before.
        host.on_flush = lambda: seen.append((state.read_bytes() == before, (folder / "level.dat").read_bytes()))
        adapter.restore("family", "instances/family/crafty/20261010T180000Z.tar.gz")
        self.assertEqual(seen, [(True, b"first session")])
        self.assertNotEqual(state.read_bytes(), before)

    def test_restore_refuses_a_game_crafty_has_not_reported_yet(self):
        # Started from Crafty's page within its half-second CPU sample of the last look, or while the restore read
        # the world: refused before the swap, with the world left in place.
        for case in ("only the host sees it", "Crafty reports it while the world is read"):
            with self.subTest(case=case):
                self.tearDown()
                self.setUp()
                folder = self.played_server()
                api = FakeAPI(running=True)
                adapter, host = self.adapter(api)
                self.archived(adapter, host)
                if case == "only the host sees it":
                    download = host.download

                    def started_during_download(*arguments):
                        download(*arguments)
                        info = folder.stat()
                        host.working.add((info.st_dev, info.st_ino))

                    host.download = started_during_download
                else:
                    unchanged = adapter.unchanged_backup

                    def started_meanwhile(instance):
                        api.is_running = True
                        return unchanged(instance)

                    adapter.unchanged_backup = started_meanwhile
                with self.assertRaises(crafty.CraftyError) as caught:
                    adapter.restore("family", "instances/family/crafty/20261010T180000Z.tar.gz")
                self.assertEqual(str(caught.exception), "the server was started during the restore; stop it and restore again")
                self.assertEqual((folder / "level.dat").read_bytes(), b"first session")
                self.assertEqual(list((self.root / "crafty" / "staging").iterdir()), [])

    def test_the_swap_failure_names_its_folder_within_the_launcher_s_limit(self):
        # The launcher drops an adapter reason over 200 bytes; instance names have at most 32 characters.
        name = "unarchived-" + "x" * 32 + "-20261011T080000Z"
        reason = f"the server started as the restore swapped folders; kept staging/{name}; stop it, check which world it played, restore again"
        self.assertLessEqual(len(json.dumps(reason)) - 2, 200)
        self.assertTrue(crafty.INSTANCE_ID.fullmatch("x" * 32))

    def test_restore_keeps_a_world_played_before_the_adapter_recorded_anything(self):
        # A fresh disk whose server was played from Crafty's own UI before the adapter's first start: no state
        # proves that play is in S3.
        folder = self.played_server()
        adapter, host = self.adapter(FakeAPI())
        self.assertEqual(adapter.backup_state("family"), "not-required")
        staging = self.root / "crafty" / "staging"
        key = self.stored_archive(host, [member("family", tarfile.DIRTYPE), member("family/level.dat", data=b"restored")])
        host.now = lambda: datetime.datetime(2026, 10, 12, 8, 0, tzinfo=datetime.timezone.utc)
        first = adapter.restore("family", key)
        self.assertEqual(first["replaced"], str(staging / "unarchived-family-20261012T080000Z"))
        host.now = lambda: datetime.datetime(2026, 10, 12, 8, 30, tzinfo=datetime.timezone.utc)
        adapter.restore("family", key)
        self.assertEqual(sorted(path.name for path in staging.iterdir()),
                         ["archived-family-20261012T083000Z", "unarchived-family-20261012T080000Z"])
        self.assertEqual((staging / "unarchived-family-20261012T080000Z" / "level.dat").read_bytes(), b"first session")
        self.assertEqual((folder / "level.dat").read_bytes(), b"restored")

    def stored_archive(self, host, members) -> str:
        """Store an archive of members with its checksum, as a stop stores its own."""
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as bundle:
            for info, data in members:
                bundle.addfile(info, None if data is None else io.BytesIO(data))
        key = "instances/family/crafty/20261011T180000Z.tar.gz"
        host.stored[key] = buffer.getvalue()
        host.stored[key + ".sha256"] = f"{hashlib.sha256(buffer.getvalue()).hexdigest()}  20261011T180000Z.tar.gz\n".encode()
        return key

    def test_restore_refuses_special_files_and_links_out_of_the_folder(self):
        folder = self.played_server()
        adapter, host = self.adapter(FakeAPI())
        staging = self.root / "crafty" / "staging"
        base = [member("family", tarfile.DIRTYPE), member("family/level.dat", data=b"restored")]
        refused = {
            "a FIFO": member("family/pipe", tarfile.FIFOTYPE),
            "a character device": member("family/null", tarfile.CHRTYPE),
            "a block device": member("family/disk", tarfile.BLKTYPE),
            "a link up and out": member("family/escape", tarfile.SYMTYPE, linkname="../../../outside"),
            "an absolute link": member("family/passwd", tarfile.SYMTYPE, linkname="/etc/passwd"),
            "a hard link out": member("family/hard", tarfile.LNKTYPE, linkname="../outside"),
            "an absolute hard link": member("family/shadow", tarfile.LNKTYPE, linkname="/etc/shadow"),
        }
        for case, bad in refused.items():
            with self.subTest(case=case):
                key = self.stored_archive(host, [*base, bad])
                with self.assertRaisesRegex(crafty.CraftyError, "^the archive could not be unpacked$"):
                    adapter.restore("family", key)
                self.assertEqual((folder / "level.dat").read_bytes(), b"first session")
                self.assertEqual(list(staging.iterdir()), [])
        # Links that stay inside the folder are the server's own and come back, with the owners and modes stored.
        key = self.stored_archive(host, [*base, member("family/latest", tarfile.SYMTYPE, linkname="level.dat"),
                                         member("family/copy", tarfile.LNKTYPE, linkname="family/level.dat")])
        adapter.restore("family", key)
        self.assertEqual((folder / "latest").readlink(), Path("level.dat"))
        self.assertEqual((folder / "copy").read_bytes(), b"restored")
        self.assertEqual(stat.S_IMODE((folder / "level.dat").stat().st_mode), 0o644)
        # An absolute name lands inside the folder being unpacked, never at that path.
        planted = self.root / "outside" / "planted"
        key = self.stored_archive(host, [*base, member(str(planted), data=b"planted")])
        adapter.restore("family", key)
        self.assertFalse(planted.exists())
        self.assertEqual((folder / "level.dat").read_bytes(), b"restored")

    def test_restored_members_keep_their_owners(self):
        # The adapter runs as root, and the server's files belong to the account Crafty runs it as: the "data"
        # filter alone would make every restored file root's.
        info, _ = member("family/level.dat", data=b"x")
        info.uid, info.gid, info.uname, info.gname = 1000, 1000, "crafty", "crafty"
        kept = crafty.restored_member(info, str(self.root))
        self.assertEqual((kept.uid, kept.gid, kept.uname, kept.gname), (1000, 1000, "crafty", "crafty"))

    def test_a_full_disk_while_unpacking_says_to_grow_the_disk(self):
        folder = self.played_server()
        api = FakeAPI(running=True)
        adapter, host = self.adapter(api)
        self.archived(adapter, host)
        (folder / "level.dat").write_bytes(b"current")
        staging = self.root / "crafty" / "staging"
        for number, raised in ((errno.ENOSPC, crafty.CraftyError), (errno.EIO, OSError)):
            def fail(*arguments, number=number):
                raise OSError(number, os.strerror(number))

            with self.subTest(errno=number), unittest.mock.patch.object(tarfile.TarFile, "makefile", fail):
                with self.assertRaises(raised) as caught:
                    adapter.restore("family", "instances/family/crafty/20261010T180000Z.tar.gz")
                if raised is crafty.CraftyError:
                    self.assertEqual(str(caught.exception),
                                     "the data disk filled up while unpacking the archive; grow the disk, then restore again")
                else:
                    self.assertNotIsInstance(caught.exception, crafty.CraftyError)
                self.assertEqual((folder / "level.dat").read_bytes(), b"current")
                self.assertEqual(list(staging.glob("restore-*")), [])

    def test_the_cli_restore_prints_one_json_object(self):
        self.played_server()
        api = FakeAPI(running=True)
        adapter, host = self.adapter(api)
        self.archived(adapter, host)
        path = self.root / "operator.json"
        path.write_text(json.dumps(config(self.root)))
        key = "instances/family/crafty/20261010T180000Z.tar.gz"
        arguments = ["--config", str(path), "restore", "family", "--key", key]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = crafty.main(arguments, api=api, host=host)
        self.assertEqual((code, json.loads(output.getvalue())), (0, {
            "instance": "family", "restored": key, "replaced": str(self.root / "crafty" / "staging" / "archived-family-20261010T180000Z")}))
        # An AWS CLI that stalls with its stream open is killed, and the answer is still one JSON object.
        host.download = lambda *arguments: crafty.Host.download(host, *arguments)
        host.download_seconds = 0.2
        reader, writer = os.pipe()
        os.write(writer, host.stored[key][:100])
        process = unittest.mock.Mock(stdout=os.fdopen(reader, "rb"))
        killed = []

        def kill() -> None:
            if not killed:
                killed.append(True)
                os.close(writer)

        process.kill.side_effect = kill
        process.wait.return_value = -9
        # Should the download's own limit not end the read, this does, so the test fails instead of hanging.
        backstop = threading.Timer(5, kill)
        backstop.daemon = True
        backstop.start()
        self.addCleanup(backstop.cancel)
        output = io.StringIO()
        started = time.monotonic()
        with unittest.mock.patch.object(crafty.subprocess, "Popen", return_value=process), contextlib.redirect_stdout(output):
            code = crafty.main(arguments, api=api, host=host)
        self.assertLess(time.monotonic() - started, 4)
        self.assertEqual((code, json.loads(output.getvalue())), (1, {"error": "AWS download did not finish"}))
        process.kill.assert_called_with()

    def test_a_server_started_during_the_archive_fails_the_stop(self):
        self.played_server()
        api = FakeAPI(running=True)
        adapter, host = self.adapter(api)
        upload = host.upload

        def upload_then_started(*arguments):
            upload(*arguments)
            api.is_running = True  # started from Crafty's own UI while the archive uploaded

        host.upload = upload_then_started
        with self.assertRaises(crafty.CraftyError):
            adapter.host_drain()
        self.assertEqual(adapter.backup_state("family"), "failed")
        self.assertEqual(host.stored, {})  # the doubtful upload is not left as a recovery point

    def test_a_game_process_during_upload_prevents_a_recovery_point_even_before_stats_catch_up(self):
        folder = self.played_server()
        api = FakeAPI()
        api.crash_detection = True
        adapter, host = self.adapter(api)
        upload = host.upload

        def upload_then_started(*arguments):
            upload(*arguments)
            info = folder.stat()
            host.working.add((info.st_dev, info.st_ino))

        host.upload = upload_then_started
        with self.assertRaisesRegex(crafty.CraftyError, "changed while it was being archived"):
            adapter.host_drain()
        self.assertEqual(adapter.backup_state("family"), "failed")
        self.assertEqual(host.stored, {})

    def test_failed_prune_keeps_the_verified_backup(self):
        api = FakeAPI(running=True)
        adapter, host = self.adapter(api)
        original = host.aws

        def aws(region, *arguments):
            if arguments[1] == "list-objects-v2" and arguments[arguments.index("--prefix") + 1].endswith("/"):
                raise crafty.CraftyError("AWS list-objects-v2 failed")
            return original(region, *arguments)

        host.aws = aws
        with contextlib.redirect_stderr(io.StringIO()):
            result = adapter.host_drain()
        self.assertEqual(result["instances"]["family"]["backup"], "complete")
        self.assertEqual(adapter.backup_state("family"), "complete")

    def test_failed_upload_records_a_failed_backup(self):
        api = FakeAPI(running=True)
        adapter, host = self.adapter(api)
        host.aws = lambda region, *arguments: (_ for _ in ()).throw(crafty.CraftyError("AWS put-object failed"))
        with self.assertRaises(crafty.CraftyError):
            adapter.host_drain()
        self.assertEqual(adapter.backup_state("family"), "failed")
        self.assertEqual(adapter.status("family")["backup"], "failed")

    def test_server_that_never_stops_is_not_archived(self):
        api = FakeAPI(running=True, stop_after=10_000)
        api.crash_detection = True
        adapter, host = self.adapter(api)
        with self.assertRaises(crafty.CraftyError):
            adapter.host_drain()
        self.assertEqual(api.log, ["stop_server"])
        self.assertFalse(host.stored)

    def test_prune_keeps_the_newest_archives(self):
        api = FakeAPI()
        adapter, host = self.adapter(api)
        prefix = "instances/family/crafty/"
        for day in range(1, 20):
            host.stored[f"{prefix}202609{day:02d}T000000Z.tar.gz"] = b"x"
            host.stored[f"{prefix}202609{day:02d}T000000Z.tar.gz.sha256"] = b"x"
        host.stored[f"{prefix}notes.txt"] = b"keep"
        adapter.prune(config(self.root)["backup"], prefix)
        kept = sorted(key for key in host.stored if key.startswith(prefix))
        self.assertEqual(len(kept), 2 * crafty.KEEP_ARCHIVES + 1)
        self.assertNotIn(f"{prefix}20260901T000000Z.tar.gz.sha256", kept)
        self.assertIn(f"{prefix}notes.txt", kept)
        self.assertIn(f"{prefix}20260919T000000Z.tar.gz", kept)
        self.assertNotIn(f"{prefix}20260901T000000Z.tar.gz", kept)

    def test_unexpected_server_path_is_refused(self):
        adapter, _ = self.adapter(FakeAPI())
        with self.assertRaises(crafty.CraftyError):
            adapter.server_dir({"path": "/crafty/servers/../../etc"})
        with self.assertRaises(crafty.CraftyError):
            adapter.server_dir({"path": "/srv/elsewhere"})
        with self.assertRaises(crafty.CraftyError):
            adapter.server_dir({"path": "/crafty/servers//etc"})

    def test_host_status_matches_the_workstation_contract(self):
        api = FakeAPI()
        adapter, _ = self.adapter(api)
        result = adapter.host_status()
        self.assertEqual(result["draining"], False)
        self.assertEqual(result["instances"]["family"], {"instance": "family", "application": "stopped", "backup": "not-required", "ready": False})

    def test_a_host_no_start_has_finished_setting_up_drains_with_nothing_to_archive(self):
        # Crafty is not up, or holds no server or one not yet restored: the host can still be stopped, in the
        # answers the launcher's stop and the idle stop already accept, and nothing becomes the newest archive.
        self.marker.unlink()
        api = FakeAPI()
        api.request = lambda *arguments, **keywords: (_ for _ in ()).throw(crafty.CraftyError("Crafty API GET request failed"))
        adapter, host = self.adapter(api)
        self.assertEqual(adapter.host_status()["instances"]["family"],
                         {"instance": "family", "application": "stopped", "backup": "not-required", "ready": False})
        stopped = {"draining": True, "instances": {"family": {"instance": "family", "application": "stopped", "backup": "not-required"}}}
        self.assertEqual(adapter.host_drain(), stopped)
        self.assertTrue(adapter.host_status()["draining"])
        # EC2's shutdown runs the drain again.
        self.assertEqual(adapter.host_drain(), stopped)
        self.assertEqual(host.calls, [])
        with self.assertRaisesRegex(crafty.CraftyError, "host is draining"):
            adapter.start("family")


# Made-up players: a Java account and a Bedrock gamertag with its Floodgate UUID.
JAVA = {"uuid": "6b1f3c2e-9d4a-4f5e-8a7b-0c1d2e3f4a5b", "name": "Sample_Java"}
BEDROCK = {"uuid": "00000000-0000-0000-0009-01eed05d1009", "name": "Sample Player"}
RENAMED = {"uuid": "2f4e6a8c-1b3d-4e5f-9a0b-c1d2e3f4a5b6", "name": "Old_Name"}

def jar(artifact: dict) -> bytes:
    return f"{artifact['name']} {artifact['version']}".encode()


def repin(managed: dict) -> None:
    managed["sha256"] = hashlib.sha256(content._managed_file_bytes(managed)).hexdigest()


def pinned_manifest(transport: str = "both") -> dict:
    """The repository's manifest with stand-in jars, and the Geyser configuration of transport."""
    manifest = json.loads((ROOT / "runtime" / "crafty" / "server.json").read_text())
    for loader in manifest["loaders"].values():
        for artifact in loader["artifacts"]:
            artifact["sha256"] = hashlib.sha256(jar(artifact)).hexdigest()
        geyser = loader["managed_files"][0]
        version = geyser["content"]["config-version"]
        if transport == "raknet":  # Geyser has no RakNet alone from configuration version 12
            version = min(version, content.RAKNET_ALONE_LAST_VERSION)
        geyser["content"] = content._approved_geyser(version, dual_transport=transport == "both")
        repin(geyser)
    for name, mod in manifest["mods"].items():  # a world's content names a mod's jar by the mod's id
        mod["sha256"] = hashlib.sha256(jar(mod | {"name": name})).hexdigest()
    return manifest


def content_manifest(transport: str = "both", world: str = "survival", mods: list | None = None) -> dict:
    """What that manifest gives one world's server, with the world's default mods or the ones named."""
    return crafty.world_content(pinned_manifest(transport), world, mods)


def mod_jars(manifest: dict) -> list:
    """The names of the jars that content puts in mods/."""
    return sorted(Path(artifact["path"]).name for artifact in manifest["artifacts"] if artifact["path"].startswith("mods/"))


# The Compose file the retired by-hand installer wrote before NetherNet, byte for byte: a RakNet manifest leaves it alone.
INSTALLED_COMPOSE = """services:
  crafty:
    image: registry.gitlab.com/crafty-controller/crafty-4@sha256:7b6e87514259549647e15ceeaf73d238792e6d77e2c79fc744d5badc8d6e997c
    platform: linux/arm64
    restart: unless-stopped
    stop_grace_period: 180s
    environment:
      TZ: Etc/UTC
    ports:
      - "25565:25565/tcp"
      - "19132:19132/udp"
      - "127.0.0.1:8443:8443/tcp"
    volumes:
      - /srv/minecraft/crafty/backups:/crafty/backups
      - /srv/minecraft/crafty/logs:/crafty/logs
      - /srv/minecraft/crafty/servers:/crafty/servers
      - /srv/minecraft/crafty/config:/crafty/app/config
      - /srv/minecraft/crafty/import:/crafty/import
    logging:
      driver: json-file
      options:
        max-size: 10m
        max-file: "3"
"""

def utc(stamp: str) -> datetime.datetime:
    return datetime.datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=datetime.timezone.utc)


class RetentionTests(unittest.TestCase):

    CHECKSUM = b"c" * 90
    PREFIX = "instances/family/crafty/"

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        server_dir = self.root / "crafty" / "servers" / SERVER_ID
        (server_dir / "survival").mkdir(parents=True)
        (server_dir / "survival" / "level.dat").write_bytes(b"world")
        (server_dir / "server.properties").write_bytes(b"level-name=survival\n")
        provisioned(self.root)
        self.api = FakeAPI(running=True)
        self.host = FakeHost(self.api)
        self.adapter = crafty.Adapter(config(self.root), self.api, self.host)

    def tearDown(self):
        self.temporary.cleanup()

    def store(self, stamp: str, size: int = 1, verified: bool = True, world: str = "family") -> str:
        key = f"instances/{world}/crafty/{stamp}.tar.gz"
        self.host.stored[key] = b"a" * size
        if verified:
            self.host.stored[key + ".sha256"] = self.CHECKSUM
        return key

    def drain_at(self, stamp: str) -> str:
        self.host.now = lambda: utc(stamp)
        self.api.is_running = True
        with contextlib.redirect_stderr(io.StringIO()) as warnings:
            result = self.adapter.host_drain()
        self.warnings = warnings.getvalue()
        self.assertEqual(result["instances"]["family"]["backup"], "complete")
        return f"{self.PREFIX}{stamp}.tar.gz"

    def recovery_points(self) -> list[str]:
        return sorted(key for key in self.host.stored
                      if key.startswith(self.PREFIX) and key.endswith(".tar.gz") and key + ".sha256" in self.host.stored)

    def pair_bytes(self, keys) -> int:
        return sum(len(self.host.stored[key]) + len(self.host.stored[key + ".sha256"]) for key in keys)

    def test_a_busy_day_keeps_the_two_weekends_before_it(self):
        weekends = [self.store("20261121T150000Z"), self.store("20261128T150000Z")]
        busy = [self.store(f"20261209T{hour:02d}0000Z") for hour in range(6, 19)]
        newest = self.drain_at("20261209T200000Z")
        self.assertEqual(self.recovery_points(), weekends + busy + [newest])

    def test_each_week_keeps_only_its_newest_archive_with_a_checksum(self):
        week_1 = [self.store("20261130T000000Z"), self.store("20261205T120000Z")]
        unverified = self.store("20261206T235959Z", verified=False)
        week_2 = [self.store("20261123T000000Z"), self.store("20261129T235959Z")]
        recent = [self.store(f"20261209T{hour:02d}0000Z") for hour in range(6, 19)]
        incomplete = self.store("20261209T190000Z", verified=False)
        newest = self.drain_at("20261209T200000Z")
        self.assertEqual(self.recovery_points(), [week_2[1], week_1[1]] + recent + [newest])
        self.assertNotIn(unverified, self.host.stored)
        self.assertIn(incomplete, self.host.stored)
        self.assertNotIn(week_1[0] + ".sha256", self.host.stored)

    def test_the_week_in_progress_and_weeks_without_play_keep_nothing_more(self):
        outside_window = [self.store("20261031T120000Z"), self.store("20261107T120000Z")]
        week_4, week_2 = self.store("20261112T120000Z"), self.store("20261125T120000Z")
        this_week = [self.store(f"202612{day:02d}T{hour:02d}0000Z") for day in (7, 8) for hour in range(8, 18)]
        newest = self.drain_at("20261209T200000Z")
        self.assertEqual(self.recovery_points(), [week_4, week_2] + this_week[-13:] + [newest])
        for key in outside_window + this_week[:-13]:
            self.assertNotIn(key, self.host.stored)

    def test_weeks_are_utc_calendar_weeks_across_a_month_and_a_year(self):
        week_1 = [self.store("20261228T000000Z"), self.store("20261231T235959Z"), self.store("20270103T235959Z")]
        week_2 = [self.store("20261221T000000Z"), self.store("20261227T235959Z")]
        week_4 = self.store("20261207T000000Z")
        week_5 = [self.store("20261130T120000Z"), self.store("20261206T235959Z")]
        recent = [self.store(f"20270104T0000{second:02d}Z") for second in range(13)]
        newest = self.drain_at("20270104T000030Z")
        self.assertEqual(self.recovery_points(), [week_4, week_2[1], week_1[2]] + recent + [newest])
        for key in week_1[:2] + week_2[:1] + week_5:
            self.assertNotIn(key, self.host.stored)

    def test_weekly_archives_among_the_newest_14_keep_nothing_more(self):
        last = datetime.date(2026, 12, 5)
        saturdays = [self.store(f"{last - datetime.timedelta(weeks=n):%Y%m%d}T120000Z") for n in range(20, -1, -1)]
        newest = self.drain_at("20261209T200000Z")
        kept = self.recovery_points()
        self.assertEqual(kept, saturdays[-13:] + [newest])
        self.assertEqual(len(set(kept)), crafty.KEEP_ARCHIVES)

    def test_the_weekly_archives_add_at_most_four_pairs_of_bytes(self):
        sizes = {"20261110T120000Z": 4000, "20261114T120000Z": 4100, "20261117T120000Z": 3000,
                 "20261122T120000Z": 3100, "20261124T120000Z": 2000, "20261129T120000Z": 2100,
                 "20261201T120000Z": 1000, "20261206T120000Z": 1100}
        for stamp, size in sizes.items():
            self.store(stamp, size=size)
        recent = [self.store(f"20261209T{hour:02d}0000Z", size=500) for hour in range(6, 19)]
        newest = self.drain_at("20261209T200000Z")
        kept = self.recovery_points()
        previous_policy = recent + [newest]
        self.assertEqual(kept[-crafty.KEEP_ARCHIVES:], previous_policy)
        extra = kept[:-crafty.KEEP_ARCHIVES]
        self.assertEqual(extra, [f"{self.PREFIX}{stamp}.tar.gz" for stamp in
                                 ("20261114T120000Z", "20261122T120000Z", "20261129T120000Z", "20261206T120000Z")])
        self.assertEqual(self.pair_bytes(kept) - self.pair_bytes(previous_policy), 4100 + 3100 + 2100 + 1100 + 4 * len(self.CHECKSUM))

    def test_repeated_stops_retain_at_most_eighteen_pairs(self):
        stop = utc("20261209T200000Z")
        for days_ago in range(7 * 10):
            for hour in (8, 11, 14, 17, 19):
                day = stop - datetime.timedelta(days=days_ago)
                self.store(f"{day:%Y%m%d}T{hour:02d}0000Z")
        self.drain_at("20261209T200000Z")
        self.assertEqual(len(self.recovery_points()), 18)
        self.assertEqual(len([key for key in self.host.stored if key.startswith(self.PREFIX)]), 36)

    def test_invalid_timestamps_never_displace_a_weekly_recovery_point(self):
        november_31 = self.store("20261131T120000Z")
        invalid_hour = self.store("20261206T250000Z")
        sunday = self.store("20261206T235959Z")
        recent = [self.store(f"20261209T{hour:02d}0000Z") for hour in range(6, 19)]
        newest = self.drain_at("20261209T200000Z")
        self.assertEqual(self.recovery_points(), [sunday] + recent + [newest])
        for invalid in (november_31, invalid_hour):
            self.assertNotIn(invalid, self.host.stored)
            self.assertNotIn(invalid + ".sha256", self.host.stored)

    def test_a_failed_cleanup_keeps_every_retained_archive_and_the_next_stop_finishes_it(self):
        outside_window = [self.store("20261031T120000Z"), self.store("20261107T120000Z")]
        week_4, week_2 = self.store("20261112T120000Z"), self.store("20261125T120000Z")
        this_week = [self.store(f"202612{day:02d}T{hour:02d}0000Z") for day in (7, 8) for hour in range(8, 18)]
        original, deletes = self.host.aws, []

        def aws(region, *arguments):
            if arguments[1] == "delete-object":
                deletes.append(arguments)
                if len(deletes) == 3:
                    raise crafty.CraftyError("AWS delete-object failed")
            return original(region, *arguments)

        self.host.aws = aws
        first = self.drain_at("20261209T200000Z")
        self.assertIn("could not prune old archives", self.warnings)
        self.assertNotIn(outside_window[0], self.host.stored)
        for key in [outside_window[1], week_4, week_2, first] + this_week:
            self.assertIn(key, self.recovery_points())
        second = self.drain_at("20261209T210000Z")
        self.assertEqual(self.warnings, "")
        self.assertEqual(self.recovery_points(), [week_4, week_2] + this_week[-12:] + [first, second])

    def test_each_world_keeps_its_own_weeks(self):
        for stamp in ("20261103T120000Z", "20261112T120000Z", "20261118T120000Z", "20261125T120000Z", "20261202T120000Z"):
            self.store(stamp, world="creative")
        for hour in range(6, 21):
            self.store(f"20261208T{hour:02d}0000Z", world="creative")
        before = {key: value for key, value in self.host.stored.items() if "/creative/" in key}
        older = self.store("20261024T120000Z")
        recent = [self.store(f"20261209T{hour:02d}0000Z") for hour in range(6, 19)]
        newest = self.drain_at("20261209T200000Z")
        self.assertEqual(self.recovery_points(), recent + [newest])
        self.assertNotIn(older, self.host.stored)
        self.assertEqual({key: value for key, value in self.host.stored.items() if "/creative/" in key}, before)


# Where the Fabric worlds' Geyser keeps its configuration; the tests run the survival world.
GEYSER_CONFIG = "config/Geyser-Fabric/config.yml"
ADVERTISED = "java -Xms1024M -Xmx5120M -DgeyserAdvertiseAddresses=34.212.10.20 -jar fabric-server-launch.jar nogui"


class PropertyTests(unittest.TestCase):
    def test_only_the_effective_entry_changes_and_continuations_belong_to_their_key(self):
        before = (b" # max-players=1\\\r\n\t! comment\r\n\r\nunknown=\xff\\\n  max-players=7\n"
                  b"max-players=2\r\nmax-players\\:extra : 5\r\nmotd  A\\: B\\=C\\!\n")
        old = before + b"  max\\u002dpla\\\r\n\tyers : 4\\\n  2\r\npvp\ttrue\rview-distance=9"
        wanted = {"max-players": 7, "pvp": False, "motd": "A: B=C!", "view-distance": 8}
        expected = before + b"max-players=7\r\npvp=false\rview-distance=8"
        self.assertEqual(crafty.merge_properties(old, wanted), (expected, ["max-players", "pvp", "view-distance"]))
        self.assertEqual(crafty.merge_properties(expected, wanted), (expected, []))

    def test_equivalent_escapes_and_shadowed_duplicates_stay_byte_for_byte(self):
        old = (b"motd=no\nmotd = A\\u0020B\\\r\n   \\:C\\ud83c\\udf3f\n\tpvp : tru\\e\nmax\\-players  1\\u0030\n"
               b"unknown=keep\\\n  max-players=99\nmax-players\\=other=1")
        self.assertEqual(crafty.merge_properties(old, {"max-players": 10, "motd": "A B:C\U0001f33f", "pvp": True}), (old, []))

    def test_java_can_read_a_new_message_as_bytes_or_utf8(self):
        values = {"motd": "Caf\u00e9 \U0001f33f"}
        escaped = b"motd=Caf\\u00e9 \\ud83c\\udf3f\n"
        self.assertEqual(crafty.render_properties(values), escaped)
        self.assertEqual(crafty.merge_properties(b"motd=old\n", values), (escaped, ["motd"]))
        for existing in (escaped, b"motd=Caf\xe9 \\ud83c\\udf3f\n", "motd=Caf\u00e9 \U0001f33f\n".encode()):
            self.assertEqual(crafty.merge_properties(existing, values), (existing, []))

    def test_a_broken_unicode_escape_cannot_match_a_plain_value(self):
        self.assertEqual(crafty.merge_properties(b"motd=\\uZZZZ\n", {"motd": "uZZZZ"}), (b"motd=uZZZZ\n", ["motd"]))

    def test_added_keys_are_separate_even_after_an_unfinished_continuation(self):
        for old, gap in [(b"", b""), (b"# header\r\nother=1", b"\r\n"), (b"other=1\\", b"\n\n"),
                         (b"other=1\\\n", b"\n"), (b"other=1\\\\\n", b"")]:
            with self.subTest(old=old):
                values = {"pvp": True, "motd": " a\\b"}
                newline = b"\r\n" if b"\r\n" in old else b"\n"
                expected = old + gap + b"motd=\\ a\\\\b" + newline + b"pvp=true" + newline
                self.assertEqual(crafty.merge_properties(old, values), (expected, ["motd", "pvp"]))
                self.assertEqual(crafty.merge_properties(expected, values), (expected, []))


class ContentTests(unittest.TestCase):
    """A start first brings the stopped server to the pinned content (ADR 0008)."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.server = self.root / "crafty" / "servers" / SERVER_ID
        (self.server / "survival").mkdir(parents=True)
        (self.server / "world").mkdir()  # Default level before server.properties exists.
        (self.server / "survival" / "level.dat").write_bytes(b"world")
        self.manifest = content_manifest()
        self.raknet = content_manifest("raknet")
        # The server as the first import staged it: the RakNet release's jars, with the survival world's mods, and
        # its Geyser configuration.
        (self.server / "mods").mkdir()
        (self.server / "config" / "Geyser-Fabric").mkdir(parents=True)
        for artifact in self.raknet["artifacts"]:
            (self.server / artifact["path"]).write_bytes(jar(artifact))
        self.original_geyser_jar = (self.server / "mods" / "Geyser-Fabric.jar").read_bytes()
        (self.server / GEYSER_CONFIG).write_bytes(crafty._managed_file_bytes(self.raknet["managed_files"][0]))
        provisioned(self.root)

    def tearDown(self):
        self.temporary.cleanup()

    def adapter(self, api=None, manifest=None):
        api = api or FakeAPI()
        host = FakeHost(api)
        host.compose = self.root / "compose.yaml"
        host.compose.write_bytes(crafty.render_compose(self.raknet, self.root / "crafty"))
        for artifact in (manifest or self.manifest)["artifacts"]:
            host.artifacts[artifact["url"]] = jar(artifact)
        return crafty.Adapter(config(self.root), api, host, manifest or self.manifest), api, host

    def geyser_config(self) -> bytes:
        return (self.server / GEYSER_CONFIG).read_bytes()

    def changes(self, host) -> list:
        return [call for call in host.calls if call[0] in ("imds", "fetch", "compose")]

    def test_a_nethernet_start_applies_the_config_ports_and_address_before_the_server_starts(self):
        adapter, api, host = self.adapter()
        result = adapter.start("family")
        self.assertTrue(result["ready"])
        self.assertEqual(self.geyser_config(), crafty._managed_file_bytes(self.manifest["managed_files"][0]))
        compose = host.compose.read_text()
        for port in ('"25565:25565/tcp"', '"19132:19132/udp"', '"19132:19132/tcp"', '"19133:19133/udp"', '"127.0.0.1:8443:8443/tcp"'):
            self.assertIn(port, compose)
        self.assertEqual(api.command, ADVERTISED)
        self.assertEqual(api.patches, [{"execution_command": ADVERTISED, "crash_detection": True}])
        self.assertEqual(api.log, ["settings", "patch", "settings", "start_server"])
        # The jars already match, so nothing is downloaded.
        self.assertEqual(self.changes(host), [("imds",), ("compose", "write"), ("compose", "up")])

    def test_a_start_with_the_content_in_place_changes_nothing(self):
        adapter, api, host = self.adapter()
        adapter.start("family")
        api.is_running = False
        config_inode = (self.server / GEYSER_CONFIG).stat().st_ino
        host.calls.clear()
        api.log.clear()
        adapter.start("family")
        self.assertEqual(self.changes(host), [("imds",)])
        self.assertEqual(api.log, ["settings", "start_server"])
        self.assertEqual((self.server / GEYSER_CONFIG).stat().st_ino, config_inode)

    def test_a_new_address_replaces_the_one_crafty_launched_with(self):
        api = FakeAPI()
        api.crash_detection = True
        api.command = "java -Xms1024M -Xmx5120M -DgeyserAdvertiseAddresses=34.1.2.3 -jar fabric-server-launch.jar nogui"
        adapter, api, host = self.adapter(api)
        adapter.start("family")
        self.assertEqual(api.command, ADVERTISED)
        self.assertEqual(api.patches, [{"execution_command": ADVERTISED}])

    def test_a_failed_address_lookup_refuses_the_start_and_changes_nothing(self):
        adapter, api, host = self.adapter()
        host.address = None
        before = host.compose.read_bytes()
        with self.assertRaises(crafty.CraftyError):
            adapter.start("family")
        self.assertEqual(self.geyser_config(), crafty._managed_file_bytes(self.raknet["managed_files"][0]))
        self.assertEqual(host.compose.read_bytes(), before)
        self.assertEqual(api.log, [])

    def test_a_raknet_manifest_needs_no_address_and_drops_it_from_the_launch(self):
        api = FakeAPI()
        api.command = ADVERTISED
        adapter, api, host = self.adapter(api, self.raknet)
        adapter.start("family")
        self.assertEqual(api.command, "java -Xms1024M -Xmx5120M -jar fabric-server-launch.jar nogui")
        # The installed Compose file is the one wanted; Docker confirms it once, and the record says so after.
        self.assertEqual(self.changes(host), [("compose", "up")])
        api.is_running = False
        host.calls.clear()
        adapter.start("family")
        self.assertEqual(self.changes(host), [])

    def test_a_new_loader_needs_the_world_archived_as_it_is(self):
        properties = self.server / "server.properties"
        properties.write_bytes(b"max-players=1\n")
        manifest = content_manifest()
        manifest["server_properties"]["max-players"] = 10
        paper = manifest["artifacts"][0]
        self.assertEqual(paper["name"], "fabric")
        installed = jar(paper)  # the loader the server folder holds, from the repository's own pin
        paper["version"] += ".1"
        paper["sha256"] = hashlib.sha256(jar(paper)).hexdigest()
        adapter, api, host = self.adapter(manifest=manifest)
        with self.assertRaisesRegex(crafty.CraftyError, "archive"):
            adapter.start("family")
        self.assertEqual((self.server / "fabric-server-launch.jar").read_bytes(), installed)
        self.assertEqual(properties.read_bytes(), b"max-players=1\n")
        self.assertEqual(self.changes(host), [("imds",)])
        # Once the last archive holds the folder as it is, the new loader goes in, before anything else.
        adapter.stop("family")
        answer = adapter.start("family")
        self.assertIn("kept_archive", answer)
        self.assertIn("max-players", answer.get("changed_properties", []))
        self.assertIn(b"max-players=10\n", properties.read_bytes())
        self.assertEqual((self.server / "fabric-server-launch.jar").read_bytes(), jar(paper))
        self.assertEqual(api.actions, ["start_server"])

    def test_the_cli_keeps_the_previous_loader_through_twenty_stops_and_restores_it(self):
        world = "survival"
        path = self.root / "operator.json"
        path.write_text(json.dumps(config(self.root, world)))
        pinned = self.root / "server.json"
        pinned.write_text(json.dumps(pinned_manifest()))
        provisioned(self.root, world)
        _, api, host = self.adapter(FakeAPI(name=world))
        adapter = crafty.Adapter(config(self.root, world), api, host, self.manifest)
        loader = self.server / "fabric-server-launch.jar"
        loader.write_bytes(b"before the upgrade")
        adapter.stop(world)
        key = "instances/survival/crafty/20261010T180000Z.tar.gz"
        kept = "instances/survival/crafty/keep/20261010T180000Z.tar.gz"
        expected = {kept + suffix: host.stored[key + suffix] for suffix in ("", ".sha256")}
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = crafty.main(["--config", str(path), "start", world], api=api, host=host, manifest=pinned)
        self.assertEqual(code, 0, output.getvalue())
        self.assertEqual(json.loads(output.getvalue())["kept_archive"], kept)
        self.assertEqual({k: host.stored.get(k) for k in expected}, expected)
        self.assertFalse(any(call[:2] == ("s3", "cp-down") for call in host.calls))
        self.assertNotIn("kept_archive", adapter.start(world))
        before = host.now()
        level = self.server / world / "level.dat"
        original = level.read_bytes()
        for session in range(1, 21):
            host.now = lambda: before + datetime.timedelta(days=4 * session)
            level.write_text(f"after upgrade, session {session}")
            adapter.stop(world)
            if session < 20:
                self.assertNotIn("kept_archive", adapter.start(world))
        self.assertNotIn(key, host.stored)
        self.assertNotIn(key + ".sha256", host.stored)
        self.assertEqual({k: host.stored.get(k) for k in expected}, expected)
        host.stored[kept] += b"corrupt"
        with self.assertRaisesRegex(crafty.CraftyError, "SHA-256"):
            adapter.restore(world, kept)
        self.assertEqual(level.read_text(), "after upgrade, session 20")
        host.stored[kept] = expected[kept]
        self.assertEqual(adapter.restore(world, kept)["restored"], kept)
        self.assertEqual(level.read_bytes(), original)
        self.assertEqual(loader.read_bytes(), b"before the upgrade")
        self.assertEqual(adapter.start(world)["kept_archive"], kept)
        self.assertEqual(len(host.copies), 2)

    def test_an_older_restore_keeps_that_archive_and_only_that_archive(self):
        self.manifest["server_properties"]["max-players"] = 10
        adapter, api, host = self.adapter()
        properties = self.server / "server.properties"
        properties.write_bytes(b"local=old\nmax-players=1\n")
        loader = self.server / "fabric-server-launch.jar"
        loader.write_bytes(b"old")
        adapter.stop("family")
        properties.write_bytes(b"local=new\n")
        old = "instances/family/crafty/20261010T180000Z.tar.gz"
        loader.write_bytes(b"newer")
        host.now = lambda: datetime.datetime(2026, 10, 11, 18, tzinfo=datetime.timezone.utc)
        adapter.stop("family")
        adapter.restore("family", old)
        kept = "instances/family/crafty/keep/20261010T180000Z.tar.gz"
        self.assertEqual(properties.read_bytes(), b"local=old\nmax-players=1\n")
        self.assertEqual(adapter.start("family")["kept_archive"], kept)
        self.assertTrue(properties.read_bytes().startswith(b"local=old\nmax-players=10\n"))
        self.assertEqual({k: v for k, v in host.stored.items() if "/keep/" in k},
                         {kept: host.stored[old], kept + ".sha256": host.stored[old + ".sha256"]})

    def test_an_existing_rollback_point_must_match_and_is_never_replaced(self):
        adapter, api, host = self.adapter()
        loader = self.server / "fabric-server-launch.jar"
        loader.write_bytes(b"previous loader")
        adapter.stop("family")
        key = "instances/family/crafty/20261010T180000Z.tar.gz"
        kept = key.replace("crafty/", "crafty/keep/")
        for archive, checksum in [(host.stored[key], b"0" * 64), (b"short", host.stored[key + ".sha256"])]:
            host.stored[kept], host.stored[kept + ".sha256"] = archive, checksum
            with self.assertRaises(crafty.CraftyError):
                adapter.start("family")
            self.assertEqual((host.stored[kept], host.stored[kept + ".sha256"]), (archive, checksum))
            self.assertEqual(loader.read_bytes(), b"previous loader")
            self.assertEqual(api.actions, [])
        host.stored[kept] = host.stored[key]
        self.assertEqual(adapter.start("family")["kept_archive"], kept)
        self.assertEqual(host.copies, [])

    def test_a_short_copy_cannot_publish_the_checksum_or_change_the_loader(self):
        adapter, api, host = self.adapter()
        loader = self.server / "fabric-server-launch.jar"
        loader.write_bytes(b"previous loader")
        adapter.stop("family")
        kept = "instances/family/crafty/keep/20261010T180000Z.tar.gz"
        aws = host.aws

        def truncated(region, *args):
            result = aws(region, *args)
            if args[:2] == ("s3", "cp") and args[3].endswith(kept):
                host.stored[kept] = host.stored[kept][:-1]
            return result

        host.aws = truncated
        with self.assertRaises(crafty.CraftyError):
            adapter.start("family")
        self.assertNotIn(kept + ".sha256", host.stored)
        self.assertEqual(loader.read_bytes(), b"previous loader")
        self.assertEqual(api.actions, [])

    def test_a_failed_copy_leaves_the_neoforge_installation_alone_until_retry(self):
        adapter, api, host = self.adapter(manifest=content_manifest(world="adventure"))
        (self.server / "run.sh").write_bytes(b"installed")
        adapter.stop("family")
        original = crafty.fingerprint(self.server)
        aws = host.aws

        def interrupted(region, *args):
            if args[:2] == ("s3", "cp") and args[2].endswith(".sha256"):
                raise crafty.CraftyError("copy failed")
            return aws(region, *args)

        host.aws = interrupted
        with self.assertRaisesRegex(crafty.CraftyError, "copy failed"):
            adapter.start("family")
        self.assertEqual(api.actions, [])
        self.assertEqual(crafty.fingerprint(self.server), original)
        self.assertEqual((self.server / "run.sh").read_bytes(), b"installed")
        host.aws = aws
        kept = adapter.start("family")["kept_archive"]
        self.assertIn(kept + ".sha256", host.stored)
        self.assertFalse((self.server / "run.sh").exists())

    def test_a_retry_after_the_loader_changed_keeps_the_original_rollback_point(self):
        adapter, api, host = self.adapter()
        (self.server / "fabric-server-launch.jar").write_bytes(b"previous loader")
        adapter.stop("family")
        key = "instances/family/crafty/20261010T180000Z.tar.gz"
        kept = key.replace("crafty/", "crafty/keep/")
        host.compose_failures = 1
        with self.assertRaisesRegex(crafty.CraftyError, "Compose"):
            adapter.start("family")
        self.assertEqual(api.actions, [])
        self.assertEqual(host.stored[kept], host.stored[key])
        self.assertEqual(host.stored[kept + ".sha256"], host.stored[key + ".sha256"])
        retry = adapter.start("family")
        self.assertTrue(retry["ready"])
        self.assertNotIn("kept_archive", retry)
        self.assertEqual(len(host.copies), 2)

    def test_a_game_started_during_the_copy_blocks_the_upgrade(self):
        adapter, api, host = self.adapter()
        loader = self.server / "fabric-server-launch.jar"
        loader.write_bytes(b"old")
        adapter.stop("family")
        aws = host.aws

        def restart(region, *args):
            if args[:2] == ("s3", "cp"):
                api.is_running = True
            return aws(region, *args)

        host.aws = restart
        with self.assertRaises(crafty.CraftyError):
            adapter.start("family")
        self.assertEqual(loader.read_bytes(), b"old")
        self.assertEqual(api.actions, [])

    def test_a_loader_change_needs_a_matching_complete_pair(self):
        adapter, api, host = self.adapter()
        (self.server / "fabric-server-launch.jar").write_bytes(b"old")
        adapter.stop("family")
        state = json.loads(adapter.state_path("family").read_text())
        key = state["key"]
        stored = host.stored.copy()
        before = crafty.fingerprint(self.server)
        for change, missing in [({"key": key.replace("family", "other")}, None), ({"key": None}, None),
                                ({"backup": "failed"}, None), ({"sha256": "0" * 64}, None),
                                ({}, key), ({}, key + ".sha256")]:
            with self.subTest(change=change, missing=missing):
                adapter.record("family", **(state | change))
                host.stored = {k: v for k, v in stored.items() if k != missing}
                with self.assertRaises(crafty.CraftyError):
                    adapter.start("family")
                self.assertEqual(crafty.fingerprint(self.server), before)
                self.assertFalse(any("/keep/" in k for k in host.stored))
                self.assertEqual(api.actions, [])

    def test_a_kept_restore_refuses_foreign_keys_and_checks_the_digest_before_swapping(self):
        adapter, api, host = self.adapter()
        adapter.stop("family")
        key = "instances/family/crafty/20261010T180000Z.tar.gz"
        kept = key.replace("crafty/", "crafty/keep/")
        for invalid in ("instances/other/crafty/keep/", "keep/", "instances/family/crafty/keep/keep/",
                        "instances/family/crafty/keep/../", "instances/family/crafty/kept/"):
            with self.assertRaisesRegex(crafty.CraftyError, "key"):
                adapter.restore("family", invalid + "20261010T180000Z.tar.gz")
        host.stored[kept] = host.stored[key]
        host.metadata[kept] = {"sha256": hashlib.sha256(host.stored[kept]).hexdigest()}
        with self.assertRaisesRegex(crafty.CraftyError, "SHA-256"):
            adapter.restore("family", kept)
        host.stored[kept + ".sha256"] = b"0" * 64
        level = self.server / "survival" / "level.dat"
        level.write_bytes(b"still here")
        with self.assertRaisesRegex(crafty.CraftyError, "SHA-256"):
            adapter.restore("family", kept)
        self.assertEqual(level.read_bytes(), b"still here")
        self.assertEqual(api.actions, [])

    def test_plugin_jars_this_start_does_not_want_go_and_everything_else_stays(self):
        # A jar from an earlier manifest or a restored archive, one someone dropped in, and a link named like one:
        # a rebuilt host has no record of which is which, so every jar the start does not name goes.
        outside = self.root / "outside.jar"
        outside.write_bytes(b"keep")
        for name in ("Old.jar", "Unmanaged.jar"):
            (self.server / "mods" / name).write_bytes(b"old")
        (self.server / "mods" / "Linked.jar").symlink_to(outside)
        # A plugin's data folder, even one named like a jar, a file that is no jar, and jars deeper down stay.
        (self.server / "mods" / "Old").mkdir()
        (self.server / "mods" / "Old" / "data.yml").write_bytes(b"data")
        (self.server / "mods" / "Folder.jar").mkdir()
        (self.server / "mods" / "notes.txt").write_bytes(b"notes")
        (self.server / "mods" / "Old" / "library.jar").write_bytes(b"library")
        (self.server / "extra.jar").write_bytes(b"extra")
        adapter, api, host = self.adapter()
        adapter.start("family")
        self.assertEqual(sorted(path.name for path in (self.server / "mods").iterdir() if path.suffix == ".jar" and path.is_file()),
                         sorted(Path(artifact["path"]).name for artifact in self.manifest["artifacts"][1:]))
        self.assertFalse(os.path.lexists(self.server / "mods" / "Linked.jar"))
        self.assertEqual(outside.read_bytes(), b"keep")
        self.assertEqual((self.server / "mods" / "Old" / "data.yml").read_bytes(), b"data")
        self.assertTrue((self.server / "mods" / "Folder.jar").is_dir())
        self.assertEqual((self.server / "mods" / "notes.txt").read_bytes(), b"notes")
        self.assertEqual((self.server / "mods" / "Old" / "library.jar").read_bytes(), b"library")
        self.assertEqual((self.server / "extra.jar").read_bytes(), b"extra")
        self.assertEqual(self.changes(host), [("imds",), ("compose", "write"), ("compose", "up")])  # nothing was downloaded

    def test_a_mod_s_jar_under_a_new_name_replaces_the_old_one(self):
        adapter, api, host = self.adapter(manifest=self.raknet)
        adapter.start("family")
        manifest = content_manifest("raknet")
        sleep = next(artifact for artifact in manifest["artifacts"] if artifact["name"] == "sleep")
        old = self.server / sleep["path"]
        sleep["path"], sleep["version"] = "mods/sleep-4.6.0.jar", "4.6.0"
        sleep["sha256"] = hashlib.sha256(jar(sleep)).hexdigest()
        api.is_running = False
        adapter, api, host = self.adapter(api, manifest)
        adapter.stop("family")
        self.assertNotIn("kept_archive", adapter.start("family"))
        self.assertEqual(host.copies, [])
        self.assertFalse(old.exists())
        self.assertEqual((self.server / "mods" / "sleep-4.6.0.jar").read_bytes(), jar(sleep))

    def test_a_mod_that_is_off_loses_its_jar_and_keeps_its_files(self):
        claims = self.server / "config" / "flan" / "flan_config.json"
        with_flan = content_manifest(mods=["flan", "ledger", "sleep"])
        jars = {artifact["name"]: self.server / artifact["path"] for artifact in with_flan["artifacts"]}
        adapter, api, host = self.adapter(manifest=with_flan)
        adapter.start("family")
        managed = {item["path"]: item for item in with_flan["managed_files"]}
        self.assertEqual(claims.read_bytes(), crafty._managed_file_bytes(managed["config/flan/flan_config.json"]))
        self.assertTrue(jars["flan"].exists() and jars["sleep"].exists())
        # Switched off, the mod's jar goes; the file it shipped and the data it wrote stay for when it is on again.
        (claims.parent / "ClaimData").mkdir()
        claims.write_bytes(b"edited while the mod was off")
        api.is_running = False
        adapter, api, host = self.adapter(api, content_manifest(mods=["sleep", "ledger"]))
        adapter.start("family")
        self.assertFalse(jars["flan"].exists())
        self.assertTrue(jars["sleep"].exists())
        self.assertEqual(claims.read_bytes(), b"edited while the mod was off")
        self.assertTrue((claims.parent / "ClaimData").is_dir())
        self.assertEqual([call for call in host.calls if call[0] == "fetch"], [])
        # On again, its jar is downloaded and its file is the pinned one.
        api.is_running = False
        adapter, api, host = self.adapter(api, with_flan)
        adapter.start("family")
        self.assertEqual(jars["flan"].read_bytes(), b"flan 1.12.9")
        self.assertEqual(claims.read_bytes(), crafty._managed_file_bytes(managed["config/flan/flan_config.json"]))
        self.assertEqual([call for call in host.calls if call[0] == "fetch"],
                         [("fetch", "https://cdn.modrinth.com/data/Si383TIH/versions/729Y93ds/flan-26.4-1.12.9-fabric.jar")])

    def test_a_failed_download_changes_nothing_in_the_server_folder(self):
        manifest = content_manifest()
        for artifact in manifest["artifacts"]:
            if artifact["name"] in ("geyser-fabric", "floodgate-fabric"):
                artifact["version"] += "-next"
                artifact["sha256"] = hashlib.sha256(jar(artifact)).hexdigest()
        adapter, api, host = self.adapter(manifest=manifest)
        host.failing_downloads = {manifest["artifacts"][2]["url"]}
        with self.assertRaises(crafty.CraftyError):
            adapter.start("family")
        self.assertEqual((self.server / "mods" / "Geyser-Fabric.jar").read_bytes(), self.original_geyser_jar)
        self.assertEqual(self.geyser_config(), crafty._managed_file_bytes(self.raknet["managed_files"][0]))
        self.assertEqual(list((self.root / "crafty" / "staging").iterdir()), [])
        self.assertEqual(api.log, [])
        self.assertFalse((self.server / "server.properties").exists())

    def test_a_server_started_during_the_downloads_keeps_its_jars(self):
        manifest = content_manifest()
        geyser = manifest["artifacts"][2]
        geyser["version"] += "-next"
        geyser["sha256"] = hashlib.sha256(jar(geyser)).hexdigest()
        adapter, api, host = self.adapter(manifest=manifest)
        fetch = host.fetch
        host.fetch = lambda *args: (fetch(*args), setattr(api, "is_running", True))
        with self.assertRaisesRegex(crafty.CraftyError, "while its content was downloading"):
            adapter.start("family")
        self.assertEqual((self.server / "mods" / "Geyser-Fabric.jar").read_bytes(), self.original_geyser_jar)
        self.assertEqual(self.geyser_config(), crafty._managed_file_bytes(self.raknet["managed_files"][0]))
        self.assertEqual(api.log, [])

    def test_a_cut_off_download_is_an_adapter_error(self):
        host = crafty.Host()
        with unittest.mock.patch.object(crafty, "download", side_effect=http.client.IncompleteRead(b"")):
            with self.assertRaisesRegex(crafty.CraftyError, "cannot download Geyser.jar"):
                host.fetch("https://example.invalid/geyser", "0" * 64, self.root / "Geyser.jar")

    def test_downloaded_jars_keep_the_owner_and_mode_of_the_ones_they_replace(self):
        manifest = content_manifest()
        geyser = manifest["artifacts"][2]
        geyser["version"] += "-next"
        geyser["sha256"] = hashlib.sha256(jar(geyser)).hexdigest()
        target = self.server / geyser["path"]
        target.chmod(0o664)
        adapter, api, host = self.adapter(manifest=manifest)
        adapter.start("family")
        self.assertEqual(target.read_bytes(), jar(geyser))
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o664)
        self.assertEqual([name for name in os.listdir(self.server / "mods") if name.startswith(".")], [])

    def test_a_link_planted_for_a_pinned_file_is_replaced_never_followed(self):
        outside = self.root / "outside"
        outside.write_bytes(b"keep")
        config_path = self.server / GEYSER_CONFIG
        config_path.unlink()
        config_path.symlink_to(outside)
        jar_path = self.server / "mods" / "Geyser-Fabric.jar"
        jar_path.unlink()
        jar_path.symlink_to(outside)
        adapter, api, host = self.adapter()
        adapter.start("family")
        self.assertEqual(outside.read_bytes(), b"keep")
        self.assertFalse(config_path.is_symlink())
        self.assertEqual(config_path.read_bytes(), crafty._managed_file_bytes(self.manifest["managed_files"][0]))
        self.assertFalse(jar_path.is_symlink())
        self.assertEqual(jar_path.read_bytes(), self.original_geyser_jar)

    def test_a_folder_swapped_for_a_link_fails_the_start(self):
        elsewhere = self.root / "elsewhere"
        (self.server / "config").rename(elsewhere)
        (self.server / "config").symlink_to(elsewhere)
        adapter, api, host = self.adapter()
        with self.assertRaises(crafty.CraftyError):
            adapter.start("family")
        self.assertEqual((elsewhere / "Geyser-Fabric" / "config.yml").read_bytes(),
                         crafty._managed_file_bytes(self.raknet["managed_files"][0]))
        self.assertEqual(api.log, [])

    def test_compose_crafty_cannot_come_up_with_puts_the_previous_file_back(self):
        adapter, api, host = self.adapter()
        host.compose_failures = 1
        with self.assertRaises(crafty.CraftyError):
            adapter.start("family")
        self.assertEqual(host.compose.read_bytes(), crafty.render_compose(self.raknet, self.root / "crafty"))
        self.assertEqual(self.changes(host), [("imds",), ("compose", "write"), ("compose", "up"), ("compose", "write"), ("compose", "up")])
        self.assertEqual(api.log, [])

    def test_the_start_waits_until_the_recreated_crafty_lists_the_server(self):
        adapter, api, host = self.adapter()
        host.on_compose_up = lambda: setattr(api, "no_servers", True)
        host.sleep = lambda seconds: (setattr(api, "no_servers", False), FakeHost.sleep(host, seconds))
        adapter.start("family")
        self.assertEqual(api.actions, ["start_server"])

    def test_a_compose_file_docker_never_applied_is_applied_on_the_next_start(self):
        adapter, api, host = self.adapter()
        # A start cut off after writing the file, before Docker recreated Crafty.
        host.compose.write_bytes(crafty.render_compose(self.manifest, self.root / "crafty"))
        adapter.start("family")
        self.assertEqual(self.changes(host), [("imds",), ("compose", "up")])

    def test_a_retry_docker_cannot_apply_puts_back_the_file_it_last_applied(self):
        adapter, api, host = self.adapter(manifest=self.raknet)
        adapter.start("family")
        api.is_running = False
        applied = host.compose.read_bytes()
        # A start cut off after writing the new file, before Docker applied it; then Docker fails on the retry.
        adapter, api, host = self.adapter(api)
        host.compose.write_bytes(crafty.render_compose(self.manifest, self.root / "crafty"))
        host.compose_failures = 1
        with self.assertRaisesRegex(crafty.CraftyError, "previous Compose file is back"):
            adapter.start("family")
        self.assertEqual(host.compose.read_bytes(), applied)
        self.assertEqual(self.changes(host), [("imds",), ("compose", "up"), ("compose", "write"), ("compose", "up")])

    def test_staged_downloads_never_take_their_names_from_the_manifest(self):
        manifest = content_manifest()
        geyser = manifest["artifacts"][2]
        geyser["name"], geyser["version"] = "../../escape", geyser["version"] + "-next"
        geyser["sha256"] = hashlib.sha256(jar(geyser)).hexdigest()
        adapter, api, host = self.adapter(manifest=manifest)
        adapter.start("family")
        self.assertEqual((self.server / "mods" / "Geyser-Fabric.jar").read_bytes(), jar(geyser))
        self.assertFalse((self.root / "crafty" / "escape.jar").exists())
        self.assertEqual([path.name for path in self.root.rglob("escape*")], [])

    def test_docker_failing_on_an_unchanged_compose_file_leaves_it_alone(self):
        adapter, api, host = self.adapter(manifest=self.raknet)
        host.compose_failures = 1
        with self.assertRaisesRegex(crafty.CraftyError, "did not bring Crafty up"):
            adapter.start("family")
        self.assertEqual(self.changes(host), [("compose", "up")])
        self.assertEqual(host.compose.read_bytes(), crafty.render_compose(self.raknet, self.root / "crafty"))
        self.assertEqual(api.log, [])

    def test_properties_are_read_after_crafty_restarts(self):
        self.manifest["server_properties"]["max-players"] = 10
        adapter, api, host = self.adapter()
        properties = self.server / "server.properties"
        properties.write_bytes(b"local=before\n")
        host.on_compose_up = lambda: properties.write_bytes(b"local=after\nmax-players=1\n")
        adapter.start("family")
        self.assertTrue(properties.read_bytes().startswith(b"local=after\nmax-players=10\n"))

    def test_a_game_working_in_its_folder_before_crafty_reports_it_keeps_its_properties(self):
        adapter, api, host = self.adapter()
        properties = self.server / "server.properties"
        properties.write_bytes(b"max-players=1\n")
        info = self.server.stat()
        host.working.add((info.st_dev, info.st_ino))
        with self.assertRaises(crafty.CraftyError):
            adapter.start("family")
        self.assertEqual(api.actions, [])
        self.assertEqual(properties.read_bytes(), b"max-players=1\n")

    def test_a_server_started_while_crafty_restarts_fails_the_start(self):
        adapter, api, host = self.adapter()
        host.on_compose_up = lambda: setattr(api, "is_running", True)
        with self.assertRaisesRegex(crafty.CraftyError, "restarted"):
            adapter.start("family")
        self.assertEqual(api.log, [])
        self.assertFalse((self.server / "server.properties").exists())

    def test_a_server_started_while_the_launch_command_changes_fails_the_start(self):
        adapter, api, host = self.adapter()
        adapter.start("family")
        api.is_running = False
        host.address = "34.212.10.21"
        request = api.request

        def started_meanwhile(method, path, body=None, text=None):
            if method == "PATCH":
                api.is_running = True
            return request(method, path, body, text)

        api.request = started_meanwhile
        with self.assertRaisesRegex(crafty.CraftyError, "while its content was being applied"):
            adapter.start("family")
        self.assertEqual(api.actions, ["start_server"])

    def test_crafty_must_keep_the_new_launch_command(self):
        api = FakeAPI()
        api.patch_overrides["execution_command"] = api.command
        adapter, api, host = self.adapter(api)
        with self.assertRaisesRegex(crafty.CraftyError, "launch command"):
            adapter.start("family")
        self.assertIs(api.crash_detection, True)
        self.assertEqual(api.actions, [])

    def test_a_launch_command_change_must_leave_crash_detection_on(self):
        adapter, api, _ = self.adapter()
        api.crash_detection = True
        api.patch_overrides["crash_detection"] = False
        with self.assertRaisesRegex(crafty.CraftyError, "crash detection"):
            adapter.start("family")
        self.assertEqual(api.patches, [{"execution_command": ADVERTISED}])
        self.assertEqual(api.actions, [])

    def test_a_running_server_keeps_its_content(self):
        adapter, api, host = self.adapter(FakeAPI(running=True))
        self.assertNotIn("changed_properties", adapter.start("family"))
        self.assertFalse((self.server / "server.properties").exists())
        self.assertEqual(self.changes(host), [])
        self.assertEqual(self.geyser_config(), crafty._managed_file_bytes(self.raknet["managed_files"][0]))

    def test_the_launch_command_carries_one_address_before_the_jar(self):
        self.assertEqual(crafty.launch_command("java -Xmx5G -jar fabric-server-launch.jar nogui", "34.212.10.20"),
                         "java -Xmx5G -DgeyserAdvertiseAddresses=34.212.10.20 -jar fabric-server-launch.jar nogui")
        self.assertEqual(crafty.launch_command("java -jar fabric-server-launch.jar -DgeyserAdvertiseAddresses=1.1.1.1 nogui", None),
                         "java -jar fabric-server-launch.jar nogui")
        for command, address in (("java fabric-server-launch.jar", "34.212.10.20"), ("java -jar a.jar -jar b.jar", "34.212.10.20"),
                                 ("java -jar fabric-server-launch.jar", "10.0.0.5"), ("java -jar fabric-server-launch.jar", "203.0.113.9"),
                                 ("java -jar fabric-server-launch.jar", "34.212.10.20 -Devil=1")):
            with self.assertRaises(crafty.CraftyError):
                crafty.launch_command(command, address)

    def test_the_launch_command_launches_the_loader_s_jar(self):
        self.assertEqual(crafty.launch_command("java -Xmx5G -jar paper.jar nogui", "34.212.10.20", "server.jar"),
                         "java -Xmx5G -DgeyserAdvertiseAddresses=34.212.10.20 -jar server.jar nogui")
        self.assertEqual(crafty.launch_command("java -Xmx5G -jar paper.jar nogui", None, "fabric-server-launch.jar"),
                         "java -Xmx5G -jar fabric-server-launch.jar nogui")
        for command in ("java paper.jar nogui", "java -jar a.jar -jar b.jar"):
            with self.assertRaises(crafty.CraftyError):
                crafty.launch_command(command, None, "server.jar")

    def test_a_server_imported_as_paper_moves_to_its_loader_and_keeps_its_world(self):
        # The server as Paper left it: its jar and plugins, no loader jar, and Crafty still launching Paper.
        (self.server / "fabric-server-launch.jar").unlink()
        (self.server / "paper.jar").write_bytes(b"paper")
        (self.server / "plugins").mkdir()
        (self.server / "plugins" / "Old.jar").write_bytes(b"old")
        # Paper keeps the world's seed, game rules and weather with its overworld; the game keeps them in data/.
        papers = self.server / "survival" / "dimensions" / "minecraft" / "overworld" / "data" / "minecraft"
        papers.mkdir(parents=True)
        for name in crafty.PAPER_WORLD_FILES:
            (papers / name).write_bytes(name.encode())
        (papers / "raids.dat").write_bytes(b"the overworld's own")
        games = self.server / "survival" / "data" / "minecraft"
        games.mkdir(parents=True)
        (games / "weather.dat").write_bytes(b"already here")
        api = FakeAPI()
        api.command = "java -Xms1024M -Xmx5120M -jar paper.jar nogui"
        adapter, api, host = self.adapter(api)
        # The loader is new to the folder, so the last archive must hold the world as Paper left it.
        with self.assertRaisesRegex(crafty.CraftyError, "archive"):
            adapter.start("family")
        self.assertFalse((self.server / "fabric-server-launch.jar").exists())
        self.assertTrue((papers / "world_gen_settings.dat").exists())
        adapter.stop("family")
        adapter.start("family")
        self.assertEqual(api.command, "java -Xms1024M -Xmx5120M -DgeyserAdvertiseAddresses=34.212.10.20 -jar fabric-server-launch.jar nogui")
        self.assertEqual((self.server / "fabric-server-launch.jar").read_bytes(), jar(self.manifest["artifacts"][0]))
        # Nothing of Paper's is removed, and the world is where it was.
        self.assertEqual((self.server / "survival" / "level.dat").read_bytes(), b"world")
        self.assertEqual((self.server / "plugins" / "Old.jar").read_bytes(), b"old")
        self.assertEqual((self.server / "paper.jar").read_bytes(), b"paper")
        # The world's settings are where the loader reads them; a file already there and the overworld's own stay.
        for name in crafty.PAPER_WORLD_FILES:
            self.assertEqual((games / name).read_bytes(), b"already here" if name == "weather.dat" else name.encode())
        self.assertEqual(sorted(path.name for path in papers.iterdir()), ["raids.dat", "weather.dat"])

    def test_a_new_neoforge_installer_runs_at_the_next_launch(self):
        manifest = content_manifest(world="adventure", mods=["flan-neoforge"])
        (self.server / "run.sh").write_bytes(b"an earlier install")
        adapter, api, host = self.adapter(manifest=manifest)
        adapter.stop("family")
        adapter.start("family")
        # The starter jar runs the installer beside it only when it finds no run script.
        self.assertFalse((self.server / "run.sh").exists())
        self.assertLess(api.log.index("patch"), api.log.index("start_server"))
        self.assertEqual((self.server / "neoforge-installer.jar").read_bytes(), jar(manifest["artifacts"][1]))
        self.assertEqual(api.command, "java -Xms1024M -Xmx5120M -DgeyserAdvertiseAddresses=34.212.10.20 -jar server.jar nogui")
        self.assertEqual(sorted(path.name for path in (self.server / "mods").iterdir()),
                         ["Floodgate-Neoforge.jar", "Geyser-NeoForge.jar", "flan-26.4-1.12.9-neoforge.jar"])
        # With the installer in place, the run script it wrote stays.
        (self.server / "run.sh").write_bytes(b"this install")
        api.is_running = False
        adapter, api, host = self.adapter(api, manifest)
        adapter.start("family")
        self.assertEqual((self.server / "run.sh").read_bytes(), b"this install")

    def test_neoforge_s_log_lines_answer_the_allowlist_commands(self):
        prefix = "[11Nov2026 12:00:00.000] [Server thread/INFO] [net.minecraft.server.MinecraftServer/]: "
        self.assertTrue(crafty.RELOADED.fullmatch(prefix + "Reloaded the whitelist"))
        self.assertEqual(crafty.LISTED.fullmatch(prefix + "There are 2 whitelisted player(s): A, B").group(1), "A, B")
        # Chat and /say put their sender after the colon, on NeoForge as elsewhere.
        for said in ("<Sample_Java> Reloaded the whitelist", "[Sample_Java] Reloaded the whitelist"):
            self.assertIsNone(crafty.RELOADED.fullmatch(prefix + said))

    def test_a_raknet_compose_file_is_the_one_installed_before_nethernet(self):
        self.assertEqual(crafty.render_compose(self.raknet, Path("/srv/minecraft/crafty")), INSTALLED_COMPOSE.encode())

    def test_only_the_approved_geyser_configurations_are_accepted(self):
        self.assertEqual(crafty.bedrock_transport(self.manifest), "both")
        self.assertEqual(crafty.bedrock_transport(self.raknet), "raknet")
        for change in ({"webrtc-port": 19134}, {"signaling": {"mode": "xbox"}}, {"transport": "nethernet"}):
            manifest = content_manifest()
            manifest["managed_files"][0]["content"]["bedrock"].update(change)
            repin(manifest["managed_files"][0])
            with self.assertRaises(crafty.CraftyError):
                crafty.bedrock_transport(manifest)
        # Geyser 2.12 selects NetherNet alone when no transport is named, so RakNet alone names it from version 11.
        raknet = content_manifest("raknet")
        self.assertEqual(raknet["managed_files"][0]["content"]["bedrock"]["transport"], "raknet")
        del raknet["managed_files"][0]["content"]["bedrock"]["transport"]
        repin(raknet["managed_files"][0])
        with self.assertRaises(crafty.CraftyError):
            crafty.bedrock_transport(raknet)
        # Geyser 2.11's version 8 and 2.12's versions 11 and 12, and no other.
        for version, accepted in ((7, False), (8, True), (9, False), (10, False), (11, True), (12, True), (13, False)):
            for transport in ("both", "raknet"):
                if transport == "raknet" and version > content.RAKNET_ALONE_LAST_VERSION:
                    continue
                with self.subTest(version=version, transport=transport):
                    manifest = content_manifest(transport)
                    geyser = manifest["managed_files"][0]
                    geyser["content"] = content._approved_geyser(version, dual_transport=transport == "both")
                    repin(geyser)
                    if accepted:
                        self.assertEqual(crafty.bedrock_transport(manifest), transport)
                    else:
                        with self.assertRaises(crafty.CraftyError):
                            crafty.bedrock_transport(manifest)
        # Geyser 2.12.1 build 1280 loads "raknet" as NetherNet alone, so version 12 approves no RakNet alone, nor the
        # version 11 form relabelled 12.
        raknet = content_manifest("raknet")
        raknet["managed_files"][0]["content"]["config-version"] = 12
        repin(raknet["managed_files"][0])
        with self.assertRaises(crafty.CraftyError):
            crafty.bedrock_transport(raknet)

    def cli_start(self, *flags, api=None, manifest=None, world="survival"):
        """Run `start` as the launcher sends it to a world's host, which this server folder is the survival world's.
        Answers the exit code, the JSON answer, the API and the host."""
        path = self.root / "operator.json"
        path.write_text(json.dumps(config(self.root, world)))
        pinned = self.root / "server.json"
        pinned.write_text(json.dumps(pinned_manifest()))
        provisioned(self.root, world)
        _, api, host = self.adapter(api or FakeAPI(name=world))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = crafty.main(["--config", str(path), "start", world, *flags], api=api, host=host, manifest=manifest or pinned)
        return code, json.loads(output.getvalue()), api, host

    def test_the_cli_applies_world_and_base_properties_before_start_and_leaves_a_match_alone(self):
        properties = self.server / "server.properties"
        old = b"# local\r\nmax-players=1\r\nextra=\xff\nmotd=old text"
        properties.write_bytes(old)
        properties.chmod(0o640)
        pinned = self.root / "custom.json"
        manifest = pinned_manifest()
        manifest["base"]["server_properties"] = {"server-port": 25565, "max-players": 12, "motd": "base text"}
        manifest["worlds"][0]["server_properties"] = {"motd": "world text"}
        pinned.write_text(json.dumps(manifest))
        api, loaded = FakeAPI(name="survival"), []
        request = api.request

        def seen(method, path, body=None, text=None):
            if path.endswith("/action/start_server"):
                loaded.append(properties.read_bytes())
            return request(method, path, body, text)

        api.request = seen
        code, answer, _, host = self.cli_start(api=api, manifest=pinned)
        self.assertEqual((code, answer["ready"]), (0, True))
        self.assertEqual(answer.get("changed_properties"), ["max-players", "motd", "server-port"])
        self.assertNotIn("world text", json.dumps(answer))
        self.assertNotIn("old text", json.dumps(answer))
        self.assertEqual(stat.S_IMODE(properties.stat().st_mode), 0o640)
        self.assertFalse(any(call[0] == "fetch" for call in host.calls))
        expected = b"# local\r\nmax-players=12\r\nextra=\xff\nmotd=world text\nserver-port=25565\n"
        self.assertEqual(loaded, [expected])
        api.is_running = False
        os.utime(properties, (1000, 1000))
        before = properties.stat()
        code, answer, _, _ = self.cli_start(api=api, manifest=pinned)
        self.assertEqual(code, 0)
        self.assertNotIn("changed_properties", answer)
        after = properties.stat()
        self.assertEqual((after.st_ino, after.st_mtime_ns), (before.st_ino, before.st_mtime_ns))
        self.assertEqual(loaded, [expected, expected])

    def test_another_start_repairs_drift_with_everything_else_in_place(self):
        self.manifest["server_properties"]["difficulty"] = "normal"
        adapter, api, host = self.adapter()
        properties = self.server / "server.properties"
        expected = crafty.render_properties(self.manifest["server_properties"])
        properties.write_bytes(expected)
        adapter.start("family")
        properties.write_bytes(expected.replace(b"difficulty=normal", b"difficulty=easy"))
        api.is_running = False
        host.calls.clear()
        api.log.clear()
        result = adapter.start("family")
        self.assertEqual(result.get("changed_properties"), ["difficulty"])
        self.assertEqual(properties.read_bytes(), expected)
        self.assertEqual(self.changes(host), [("imds",)])
        self.assertEqual(api.log, ["settings", "start_server"])

    def test_a_game_started_while_reading_properties_keeps_its_file(self):
        properties = self.server / "server.properties"
        open_file = os.open

        def start_during_read(name, *args, **kwargs):
            if name == "server.properties":
                api.is_running = True
            return open_file(name, *args, **kwargs)

        for original in (b"max-players=1\n", crafty.render_properties(self.manifest["server_properties"])):
            properties.write_bytes(original)
            api = FakeAPI(name="survival")
            with unittest.mock.patch.object(os, "open", side_effect=start_during_read):
                code, _, _, _ = self.cli_start(api=api)
            self.assertEqual((code, api.actions), (1, []))
            self.assertEqual(properties.read_bytes(), original)

    def test_an_invalid_property_cannot_change_any_line_or_leak_a_value(self):
        properties = self.server / "server.properties"
        properties.write_bytes(b"max-players=1\n")
        pinned = self.root / "custom.json"
        for key, value in [("invalid name", "private"), ("motd", "private\rline"), ("motd", "private\nline"),
                           ("motd", "private\x00"), ("motd", "private\ud800"), ("motd", ["private"])]:
            manifest = pinned_manifest()
            manifest["worlds"][0]["server_properties"][key] = value
            pinned.write_text(json.dumps(manifest))
            code, answer, api, _ = self.cli_start(manifest=pinned)
            self.assertEqual((code, api.actions), (1, []))
            self.assertNotIn("private", json.dumps(answer))
            self.assertEqual(properties.read_bytes(), b"max-players=1\n")

    def test_server_properties_must_be_a_regular_file(self):
        properties = self.server / "server.properties"
        outside = self.root / "outside"
        outside.write_bytes(b"untouched")
        properties.symlink_to(outside)
        code, _, api, _ = self.cli_start()
        self.assertEqual((code, api.actions), (1, []))
        self.assertTrue(properties.is_symlink())
        self.assertEqual(outside.read_bytes(), b"untouched")
        properties.unlink()
        os.mkfifo(properties)
        code, _, api, _ = self.cli_start()
        self.assertEqual((code, api.actions), (1, []))
        self.assertTrue(stat.S_ISFIFO(properties.stat().st_mode))
        properties.unlink()
        properties.mkdir()
        code, _, api, _ = self.cli_start()
        self.assertEqual((code, api.actions), (1, []))
        self.assertTrue(properties.is_dir())

    def test_an_oversized_file_is_never_truncated_to_make_room_for_properties(self):
        properties = self.server / "server.properties"
        for size in (crafty.PROPERTIES_LIMIT, crafty.PROPERTIES_LIMIT + 1):
            properties.write_bytes(b"#" * size)
            code, _, api, _ = self.cli_start()
            self.assertEqual((code, api.actions), (1, []))
            self.assertEqual(properties.read_bytes(), b"#" * size)

    def test_a_failed_read_or_write_preserves_the_original_and_blocks_start(self):
        properties = self.server / "server.properties"
        properties.write_bytes(b"untouched")
        open_file, replace = os.open, os.replace

        def unreadable(name, *args, **kwargs):
            if name == "server.properties":
                raise PermissionError(errno.EACCES, "permission denied")
            return open_file(name, *args, **kwargs)

        def fail(source, target, **kwargs):
            if target == "server.properties":
                raise OSError(errno.ENOSPC, "disk full")
            replace(source, target, **kwargs)

        for operation, failure in [("open", unreadable), ("replace", fail)]:
            with self.subTest(operation=operation), unittest.mock.patch.object(os, operation, side_effect=failure):
                code, _, api, _ = self.cli_start()
                self.assertEqual((code, api.actions), (1, []))
                self.assertEqual(properties.read_bytes(), b"untouched")
                self.assertEqual(list(self.server.glob(".server.properties.*")), [])

    def test_the_cli_start_applies_the_manifest_beside_the_adapter_and_fails_without_it(self):
        code, answer, api, host = self.cli_start(manifest=self.root / "missing.json")
        self.assertEqual((code, answer), (1, {"error": "cannot read the pinned server content"}))
        self.assertEqual(api.log, [])
        code, answer, api, host = self.cli_start()
        self.assertEqual(code, 0)
        self.assertEqual((answer["instance"], answer["application"], answer["ready"]), ("survival", "running", True))
        self.assertEqual(api.log, ["settings", "patch", "settings", "start_server"])

    def plugins(self) -> list:
        return sorted(path.name for path in (self.server / "mods").iterdir() if path.suffix == ".jar")

    def test_the_cli_start_turns_on_the_mods_it_names_and_the_world_s_defaults_without_any(self):
        base = ["Floodgate-Fabric.jar", "Geyser-Fabric.jar", "fabric-api.jar"]
        code, _, api, host = self.cli_start("--mods=sleep")
        self.assertEqual((code, self.plugins()), (0, sorted([*base, "sleep.jar"])))
        code, _, api, host = self.cli_start("--mods=")
        self.assertEqual((code, self.plugins()), (0, base))
        self.assertEqual([call for call in host.calls if call[0] == "fetch"], [])
        config = self.server / "config" / "ledger.toml"
        self.assertFalse(config.exists())
        code, _, api, host = self.cli_start()
        self.assertEqual((code, self.plugins()), (0, mod_jars(self.manifest)))
        self.assertEqual(config.read_bytes(), b"[database]\nautoPurgeDays = 30\n")
        database = self.server / "survival" / "ledger.sqlite"
        database.write_bytes(b"history")
        config.write_bytes(b"edited\n")
        code, _, api, host = self.cli_start("--mods=flan,sleep")
        self.assertEqual((code, self.plugins()), (0, sorted([*base, "sleep.jar", "flan-26.4-1.12.9-fabric.jar"])))
        self.assertEqual(config.read_bytes(), b"edited\n")
        self.assertEqual(database.read_bytes(), b"history")

    def test_the_cli_start_refuses_a_mod_or_a_world_the_manifest_does_not_list_before_anything_changes(self):
        (self.server / "mods" / "Old.jar").write_bytes(b"old")
        # FastAsyncWorldEdit is in the catalog, but the manifest lists it for the creative world only.
        for flag in ("--mods=sleep,fawe", "--mods=no-such-mod", "--mods=../sleep"):
            with self.subTest(flag=flag):
                code, answer, api, host = self.cli_start(flag)
                self.assertEqual((code, answer), (1, {"error": "the pinned server content lists no such mod for this world"}))
                self.assertEqual((host.calls, api.log), ([], []))
        code, answer, api, host = self.cli_start(world="family")
        self.assertEqual((code, answer), (1, {"error": "the pinned server content has no such world"}))
        self.assertEqual((host.calls, api.log), ([], []))
        self.assertTrue((self.server / "mods" / "Old.jar").exists())

    def allowlist_file(self, value, mode=0o600) -> Path:
        path = self.root / "allowlist.json"
        path.unlink(missing_ok=True)
        path.write_text(value if isinstance(value, str) else json.dumps(value))
        path.chmod(mode)
        return path

    def test_the_cli_start_writes_the_allowlist_it_carries_before_the_game_starts(self):
        # A Java account, and a Bedrock one as Floodgate writes it.
        family = [JAVA, {"uuid": BEDROCK["uuid"], "name": ".Sample_Player"}]
        allowlist = self.server / "whitelist.json"
        allowlist.write_text(json.dumps([RENAMED]))
        allowlist.chmod(0o660)
        api, loaded = FakeAPI(name="survival"), []
        request = api.request

        def seen(method, path, body=None, text=None):
            if path.endswith("/action/start_server"):
                loaded.append(json.loads(allowlist.read_text()))
            return request(method, path, body, text)

        api.request = seen
        code, answer, api, host = self.cli_start("--allowlist-file", str(self.allowlist_file(family)), api=api)
        self.assertEqual((code, answer["ready"]), (0, True))
        self.assertEqual(loaded, [family])
        # It stays the server account's own file, in the form the game writes.
        self.assertEqual(stat.S_IMODE(allowlist.stat().st_mode), 0o660)
        self.assertEqual(allowlist.read_text(), json.dumps(family, indent=2) + "\n")
        self.assertEqual([path.name for path in self.server.iterdir() if path.name.startswith(".")], [])
        # The same list again leaves the file as it is, and so does a start that carries none.
        written = allowlist.stat().st_ino
        for flags in (("--allowlist-file", str(self.allowlist_file(family))), ()):
            api.is_running = False
            code, _, api, host = self.cli_start(*flags, api=api)
            self.assertEqual((code, allowlist.stat().st_ino), (0, written))
        # A server that is already running keeps the list it loaded; a live change goes through `allowlist`.
        code, _, api, host = self.cli_start("--allowlist-file", str(self.allowlist_file([])), api=api)
        self.assertEqual((code, json.loads(allowlist.read_text())), (0, family))
        # An empty list is still the list of record, and a server folder without the file gets one.
        allowlist.unlink()
        api.is_running = False
        code, _, api, host = self.cli_start("--allowlist-file", str(self.allowlist_file([])), api=api)
        self.assertEqual((code, json.loads(allowlist.read_text())), (0, []))
        self.assertEqual(stat.S_IMODE(allowlist.stat().st_mode), 0o644)

    def test_the_cli_start_refuses_a_shared_or_malformed_allowlist_file_without_echoing_it(self):
        allowlist = self.server / "whitelist.json"
        allowlist.write_text(json.dumps([RENAMED]))
        elsewhere = self.root / "elsewhere.json"
        elsewhere.write_text(json.dumps([JAVA]))
        elsewhere.chmod(0o600)
        cases = {
            "readable by others": ([JAVA], 0o644),
            "not JSON": ("Sample_Java", 0o600),
            "one player, not a list": (JAVA, 0o600),
            "a UUID without dashes": ([{"uuid": JAVA["uuid"].replace("-", ""), "name": "Sample_Java"}], 0o600),
            "a UUID in capitals": ([{"uuid": JAVA["uuid"].upper(), "name": "Sample_Java"}], 0o600),
            "no name": ([{"uuid": JAVA["uuid"]}], 0o600),
            "an empty name": ([{"uuid": JAVA["uuid"], "name": ""}], 0o600),
            "a name of 33 characters": ([{"uuid": JAVA["uuid"], "name": "S" * 33}], 0o600),
            "a field the game does not write": ([{**JAVA, "level": 4}], 0o600),
            "a link": (elsewhere, 0o600),
        }
        for case, (value, mode) in cases.items():
            with self.subTest(case=case):
                if isinstance(value, Path):
                    path = self.root / "allowlist.json"
                    path.unlink(missing_ok=True)
                    path.symlink_to(value)
                else:
                    path = self.allowlist_file(value, mode)
                code, answer, api, host = self.cli_start("--allowlist-file", str(path))
                self.assertEqual((code, set(answer)), (1, {"error"}))
                self.assertNotIn("Sample_Java", answer["error"])
                self.assertEqual((host.calls, api.log), ([], []))
                self.assertEqual(json.loads(allowlist.read_text()), [RENAMED])

    def test_the_cli_start_writes_the_operators_it_carries_before_the_game_starts(self):
        ops = self.server / "ops.json"
        ops.write_text(json.dumps([{**RENAMED, "level": 4, "bypassesPlayerLimit": False}]))
        ops.chmod(0o660)
        world = [{**JAVA, "level": 4, "bypassesPlayerLimit": False}, {"uuid": BEDROCK["uuid"], "name": ".Sample_Player", "level": 4, "bypassesPlayerLimit": False}]
        api, loaded = FakeAPI(name="survival"), []
        request = api.request

        def seen(method, path, body=None, text=None):
            if path.endswith("/action/start_server"):
                loaded.append(json.loads(ops.read_text()))
            return request(method, path, body, text)

        api.request = seen
        path = self.root / "ops-file.json"
        path.write_text(json.dumps(world))
        path.chmod(0o600)
        code, answer, api, host = self.cli_start("--allowlist-file", str(self.allowlist_file([])), "--ops-file", str(path), api=api)
        self.assertEqual((code, answer["ready"]), (0, True))
        # Whoever was an operator before, the server starts with the world's list alone, as its own file.
        self.assertEqual(loaded, [world])
        self.assertEqual(stat.S_IMODE(ops.stat().st_mode), 0o660)
        self.assertEqual(ops.read_text(), json.dumps(world, indent=2) + "\n")
        # An empty list leaves the server no operator.
        path.write_text("[]")
        api.is_running = False
        code, _, api, host = self.cli_start("--ops-file", str(path), api=api)
        self.assertEqual((code, json.loads(ops.read_text())), (0, []))

    def test_the_cli_start_refuses_a_shared_or_malformed_ops_file_without_echoing_it(self):
        ops = self.server / "ops.json"
        ops.write_text("[]")
        entry = {**JAVA, "level": 4, "bypassesPlayerLimit": False}
        for case, (value, mode) in {
            "readable by others": ([entry], 0o644),
            "not JSON": ("Sample_Java", 0o600),
            "a whitelist entry": ([JAVA], 0o600),
            "a level of 5": ([{**entry, "level": 5}], 0o600),
            "a level that is no number": ([{**entry, "level": True}], 0o600),
            "a limit that is no flag": ([{**entry, "bypassesPlayerLimit": "no"}], 0o600),
            "a UUID in capitals": ([{**entry, "uuid": JAVA["uuid"].upper()}], 0o600),
        }.items():
            with self.subTest(case=case):
                path = self.root / "ops-file.json"
                path.unlink(missing_ok=True)
                path.write_text(value if isinstance(value, str) else json.dumps(value))
                path.chmod(mode)
                code, answer, api, host = self.cli_start("--ops-file", str(path))
                self.assertEqual((code, set(answer)), (1, {"error"}))
                self.assertNotIn("Sample_Java", answer["error"])
                self.assertEqual((host.calls, api.log), ([], []))
                self.assertEqual(ops.read_text(), "[]")

    def test_the_cli_renders_the_compose_file_the_installer_writes(self):
        output = io.BytesIO()
        with unittest.mock.patch.object(sys, "stdout", unittest.mock.Mock(buffer=output)):
            code = crafty.main(["render-compose", "--manifest", str(ROOT / "runtime" / "crafty" / "server.json"),
                                "--data-root", "/srv/minecraft"])
        self.assertEqual(code, 0)
        # Only the base decides it, so it is the file every world's start renders.
        manifest = crafty.load_manifest(ROOT / "runtime" / "crafty" / "server.json")
        for world in manifest["worlds"]:
            self.assertEqual(output.getvalue(), crafty.render_compose(crafty.world_content(manifest, world["id"]), Path("/srv/minecraft/crafty")))


class AllowlistTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.server_dir = self.root / "crafty" / "servers" / SERVER_ID
        self.server_dir.mkdir(parents=True)
        self.allowlist = self.server_dir / "whitelist.json"
        self.write([])
        self.log = self.server_dir / "logs" / "latest.log"
        self.log.parent.mkdir()
        # An earlier session's answers, which must never count for a later reload.
        self.log.write_text("[09:59:58] [Server thread/INFO]: Reloaded the whitelist\n"
                            "[09:59:59] [Server thread/INFO]: There are no whitelisted players\n")
        self.commands = {}
        self.answers = True  # whether the server answers reload and list in its log
        self.memory = None  # the list the server holds after its last reload; None for the file's
        self.api = FakeAPI(running=True)
        self.api.on_console = self.play
        self.host = FakeHost(self.api)
        self.adapter = crafty.Adapter(config(self.root), self.api, self.host)

    def tearDown(self):
        self.temporary.cleanup()

    def write(self, entries):
        self.allowlist.write_text(json.dumps(entries))

    def entries(self):
        return json.loads(self.allowlist.read_text())

    def server_applies(self, commands):
        """Each console line in commands changes whitelist.json the way the game would."""
        self.commands = commands

    def say(self, text):
        with self.log.open("a") as log:
            log.write(f"[10:00:00] [Server thread/INFO]: {text}\n")

    def play(self, line):
        """Play the server: apply the line's change, then answer a reload or a list in the log as the game does."""
        if line in self.commands:
            self.write(self.commands[line](self.entries()))
        if not self.answers:
            return
        if line == "whitelist reload":
            self.memory = self.loaded()
            self.say("Reloaded the whitelist")
        elif line == "whitelist list":
            names = [entry["name"] for entry in (self.loaded() if self.memory is None else self.memory)]
            self.say(f"There are {len(names)} whitelisted player(s): {', '.join(names)}" if names else "There are no whitelisted players")

    def loaded(self):
        """The list the game would load from whitelist.json: nothing from a file it cannot read."""
        try:
            return self.entries()
        except ValueError:
            return []

    def server_files(self):
        return sorted(path.name for path in self.server_dir.iterdir())

    def test_java_add_sends_one_console_line_and_confirms_the_uuid(self):
        self.server_applies({"whitelist add Sample_Java": lambda entries: entries + [JAVA]})
        result = self.adapter.allowlist("family", "add", "java", dict(JAVA))
        self.assertEqual(result, {"instance": "family", "edition": "java", "operation": "add", "allowlist": "updated"})
        self.assertEqual(self.api.console, [(SERVER_ID, "whitelist add Sample_Java")])

    def test_a_listed_player_is_unchanged_without_a_console_line(self):
        self.write([JAVA])
        result = self.adapter.allowlist("family", "add", "java", dict(JAVA))
        self.assertEqual(result["allowlist"], "unchanged")
        self.assertEqual(self.api.console, [])

    def test_java_remove_by_uuid_waits_for_the_entry_to_leave(self):
        self.write([JAVA, BEDROCK])
        self.server_applies({"whitelist remove Sample_Java": lambda entries: [e for e in entries if e != JAVA]})
        result = self.adapter.allowlist("family", "remove", "java", dict(JAVA))
        self.assertEqual(result["allowlist"], "updated")
        self.assertEqual(self.entries(), [BEDROCK])

    def test_bedrock_changes_go_through_floodgate_with_the_gamertag_quoted(self):
        self.server_applies({'fwhitelist add "Sample Player"': lambda entries: entries + [BEDROCK]})
        result = self.adapter.allowlist("family", "add", "bedrock", dict(BEDROCK))
        self.assertEqual(result, {"instance": "family", "edition": "bedrock", "operation": "add", "allowlist": "updated"})
        self.assertEqual(self.api.console, [(SERVER_ID, 'fwhitelist add "Sample Player"')])

    def test_a_change_the_server_never_makes_times_out_without_naming_the_player(self):
        with self.assertRaises(crafty.CraftyError) as caught:
            self.adapter.allowlist("family", "add", "java", dict(JAVA))
        self.assertIn("timed out", str(caught.exception))
        self.assertNotIn("Sample_Java", str(caught.exception))
        self.assertNotIn(JAVA["uuid"], str(caught.exception))
        self.assertEqual(self.host.clock, 60)

    def test_a_name_mojang_no_longer_knows_leaves_the_file_and_the_server_reloads_it(self):
        self.write([JAVA, RENAMED])
        self.allowlist.chmod(0o640)
        synced = []
        real_fsync = os.fsync

        def fsync(descriptor):
            synced.append(stat.S_ISDIR(os.fstat(descriptor).st_mode))
            real_fsync(descriptor)

        with unittest.mock.patch.object(crafty.os, "fsync", fsync):
            result = self.adapter.allowlist("family", "remove", "java", {"name": "old_name"})
        self.assertEqual(result, {"instance": "family", "edition": "java", "operation": "remove", "allowlist": "updated"})
        self.assertEqual(self.entries(), [JAVA])
        self.assertEqual(self.api.console, [(SERVER_ID, "whitelist reload"), (SERVER_ID, "whitelist list")])
        self.assertEqual(self.memory, [JAVA])
        self.assertEqual(self.allowlist.stat().st_mode & 0o777, 0o640)
        self.assertEqual(self.server_files(), ["logs", "whitelist.json"])
        self.assertEqual(synced, [False, True], "the file, then the folder holding the rename")

    def test_the_removal_never_writes_over_a_change_made_while_it_ran(self):
        self.write([JAVA, RENAMED])
        real_fsync = os.fsync

        def fsync(descriptor):
            real_fsync(descriptor)
            if not stat.S_ISDIR(os.fstat(descriptor).st_mode):
                self.write([JAVA, RENAMED, BEDROCK])  # an add from the Crafty console, mid-removal

        with unittest.mock.patch.object(crafty.os, "fsync", fsync), self.assertRaises(crafty.CraftyError):
            self.adapter.allowlist("family", "remove", "java", {"name": "Old_Name"})
        self.assertEqual(self.entries(), [JAVA, RENAMED, BEDROCK])
        self.assertEqual(self.api.console, [])
        self.assertEqual(self.server_files(), ["logs", "whitelist.json"])

    def test_the_removal_fails_when_the_server_writes_the_entry_back_before_its_reload(self):
        self.write([JAVA, RENAMED])
        self.server_applies({"whitelist reload": lambda entries: entries + [RENAMED]})
        with self.assertRaises(crafty.CraftyError) as caught:
            self.adapter.allowlist("family", "remove", "java", {"name": "Old_Name"})
        self.assertIn("still holds", str(caught.exception))
        self.assertNotIn("Old_Name", str(caught.exception))

    def test_the_rewrite_never_follows_a_link_swapped_in_for_its_temporary_file(self):
        self.write([JAVA, RENAMED])
        self.allowlist.chmod(0o2660)
        victim = self.root / "victim"
        victim.write_text("host file")
        victim.chmod(0o600)
        real_fsync = os.fsync

        def swap(descriptor):
            real_fsync(descriptor)
            for partial in [path for path in self.server_dir.iterdir() if path.name.startswith(".whitelist.")]:
                partial.rename(self.server_dir / "moved")
                partial.symlink_to(victim)

        # The rename puts the link in place of whitelist.json, which the check after the reload refuses to follow.
        with unittest.mock.patch.object(crafty.os, "fsync", swap), self.assertRaises(OSError):
            self.adapter.allowlist("family", "remove", "java", {"name": "Old_Name"})
        self.assertEqual(victim.stat().st_mode & 0o7777, 0o600)
        self.assertEqual(victim.read_text(), "host file")
        self.assertEqual((self.server_dir / "moved").stat().st_mode & 0o7777, 0o660)

    def test_a_name_the_allowlist_does_not_hold_is_reported_not_listed(self):
        self.write([JAVA])
        result = self.adapter.allowlist("family", "remove", "java", {"name": "Old_Name"})
        self.assertEqual(result["allowlist"], "not-listed")
        self.assertEqual(self.entries(), [JAVA])
        # An earlier removal may have changed the file without its reload reaching the server.
        self.assertEqual(self.api.console, [(SERVER_ID, "whitelist reload"), (SERVER_ID, "whitelist list")])

    def test_a_retry_finishes_a_removal_whose_reload_never_reached_the_server(self):
        self.write([JAVA])
        self.memory = [JAVA, RENAMED]
        self.assertEqual(self.adapter.allowlist("family", "remove", "java", {"name": "Old_Name"})["allowlist"], "not-listed")
        self.assertEqual(self.memory, [JAVA])

    def test_a_reload_the_server_never_answers_fails_without_naming_the_player(self):
        self.write([JAVA, RENAMED])
        self.answers = False
        with self.assertRaises(crafty.CraftyError) as caught:
            self.adapter.allowlist("family", "remove", "java", {"name": "Old_Name"})
        self.assertIn("did not confirm", str(caught.exception))
        self.assertNotIn("old_name", str(caught.exception).lower())
        self.assertEqual(self.host.clock, 60)
        self.assertEqual(self.api.console, [(SERVER_ID, "whitelist reload"), (SERVER_ID, "whitelist list")])

    def test_a_server_still_holding_the_name_after_its_reload_fails_the_removal(self):
        # As if the server loaded some other file: it answers, but its list keeps the entry.
        for start, player in (([JAVA, RENAMED], "updated"), ([JAVA], "not-listed")):
            with self.subTest(player=player):
                self.write(start)
                self.api.on_console = lambda line: self.say("Reloaded the whitelist" if line == "whitelist reload"
                                                            else "There are 2 whitelisted player(s): Sample_Java, Old_Name")
                with self.assertRaises(crafty.CraftyError) as caught:
                    self.adapter.allowlist("family", "remove", "java", {"name": "Old_Name"})
                self.assertIn("still holds", str(caught.exception))
                self.assertNotIn("old_name", str(caught.exception).lower())

    def test_only_whole_server_lines_after_the_reload_count(self):
        # Each case would confirm the removal if any of its imitated, early or partly written lines counted.
        reload = "[10:00:00] [Server thread/INFO]: Reloaded the whitelist\n"
        empty = "[10:00:00] [Server thread/INFO]: There are no whitelisted players\n"
        cases = {
            "a list from before the reload": empty + reload,
            "a reload imitated in chat or with /say": (
                "[10:00:00] [Async Chat Thread - #0/INFO]: <Sample_Java> ]: Reloaded the whitelist\n"
                "[10:00:00] [Async Chat Thread - #0/INFO]: [Not Secure] <Sample_Java> Reloaded the whitelist\n"
                "[10:00:00] [Server thread/INFO]: [Sample_Java] Reloaded the whitelist\n"
                "[10:00:00] [Server thread/INFO]: [.Sample_Player] Reloaded the whitelist\n"
                "[10:00:00] [Server thread/INFO]: Reloaded the whitelist and more\n" + empty),
            "a list imitated in chat or with /say": reload + (
                "[10:00:00] [Async Chat Thread - #0/INFO]: <Sample_Java> There are no whitelisted players\n"
                "[10:00:00] [Server thread/INFO]: [Sample_Java] There are no whitelisted players\n"),
            "a list not yet whole": reload + "[10:00:00] [Server thread/INFO]: There are 2 whitelisted player(s): Sample_Java",
        }
        self.answers = False
        for case, text in cases.items():
            with self.subTest(case=case):
                self.write([JAVA, RENAMED])
                self.log.write_text("")

                def answer(line, text=text):
                    if line == "whitelist list":
                        with self.log.open("a") as log:
                            log.write(text)
                self.api.on_console = answer
                with self.assertRaises(crafty.CraftyError) as caught:
                    self.adapter.allowlist("family", "remove", "java", {"name": "Old_Name"})
                self.assertIn("did not confirm", str(caught.exception))

    def test_an_answer_under_a_logger_name_still_counts(self):
        self.write([JAVA, RENAMED])
        self.answers = False

        def answer(line):
            if line == "whitelist list":
                self.say("[net.minecraft.server.MinecraftServer] Reloaded the whitelist")
                self.say("[net.minecraft.server.MinecraftServer] There are 1 whitelisted player(s): Sample_Java")
        self.api.on_console = answer
        self.assertEqual(self.adapter.allowlist("family", "remove", "java", {"name": "Old_Name"})["allowlist"], "updated")

    def test_the_removal_fails_when_the_file_holds_the_entry_again_after_the_reload(self):
        self.write([JAVA, RENAMED])

        def rewrite(line):
            self.play(line)
            if line == "whitelist list":  # the server's list lacks the name, but the file holds it again
                self.write([JAVA, RENAMED])
        self.api.on_console = rewrite
        with self.assertRaises(crafty.CraftyError) as caught:
            self.adapter.allowlist("family", "remove", "java", {"name": "Old_Name"})
        self.assertIn("changed during the removal", str(caught.exception))
        self.assertNotIn("old_name", str(caught.exception).lower())

    def test_a_log_lost_after_the_rewrite_says_to_inspect_before_retrying(self):
        self.write([JAVA, RENAMED])
        real_write = crafty._Console.write_allowlist

        def write_then_roll(console, entries, expected):
            real_write(console, entries, expected)
            self.log.rename(self.log.parent / "2026-10-12-1.log")  # as log4j renames before it creates the new log

        with unittest.mock.patch.object(crafty._Console, "write_allowlist", write_then_roll), \
                self.assertRaises(crafty.CraftyError) as caught:
            self.adapter.allowlist("family", "remove", "java", {"name": "Old_Name"})
        self.assertIn("inspect private server state", str(caught.exception))
        self.log.write_text("")
        self.assertEqual(self.adapter.allowlist("family", "remove", "java", {"name": "Old_Name"})["allowlist"], "not-listed")

    def test_the_reload_is_confirmed_across_a_log_rollover(self):
        self.write([JAVA, RENAMED])

        def roll(line):
            if line == "whitelist reload":
                self.log.rename(self.log.parent / "2026-10-12-1.log")
                self.log.write_text("")
            self.play(line)
        self.api.on_console = roll
        self.assertEqual(self.adapter.allowlist("family", "remove", "java", {"name": "Old_Name"})["allowlist"], "updated")

    def test_a_linked_or_missing_log_is_never_read(self):
        elsewhere = self.root / "elsewhere.log"
        elsewhere.write_text("[10:00:00] [Server thread/INFO]: Reloaded the whitelist\n"
                             "[10:00:00] [Server thread/INFO]: There are no whitelisted players\n")
        self.log.unlink()
        for linked in (True, False):
            with self.subTest(linked=linked):
                if linked:
                    self.log.symlink_to(elsewhere)
                else:
                    self.log.unlink()
                self.write([JAVA, RENAMED])
                self.api.console.clear()
                with self.assertRaises(crafty.CraftyError):
                    self.adapter.allowlist("family", "remove", "java", {"name": "Old_Name"})
                self.assertEqual(self.api.console, [], "nothing is sent without a log to confirm it")
                self.assertEqual(self.entries(), [JAVA, RENAMED])

    def test_only_a_java_removal_may_name_a_player_without_a_uuid(self):
        self.write([RENAMED])
        for operation, edition, player in (("add", "java", {"name": "Old_Name"}), ("remove", "bedrock", {"name": "Old_Name"}),
                                           ("remove", "java", {"name": "Old_Name", "extra": 1}), ("remove", "java", {"name": "no;way"})):
            with self.subTest(operation=operation, edition=edition, player=player), self.assertRaises(crafty.CraftyError):
                self.adapter.allowlist("family", operation, edition, player)
        self.assertEqual(self.entries(), [RENAMED])
        self.assertEqual(self.api.console, [])

    def test_a_name_listed_twice_is_refused(self):
        self.write([RENAMED, {"uuid": JAVA["uuid"], "name": "old_name"}])
        with self.assertRaises(crafty.CraftyError):
            self.adapter.allowlist("family", "remove", "java", {"name": "Old_Name"})
        self.assertEqual(self.api.console, [])

    def test_refuses_a_stopped_server_a_closed_port_or_a_draining_host(self):
        self.api.is_running = False
        with self.assertRaises(crafty.CraftyError):
            self.adapter.allowlist("family", "add", "java", dict(JAVA))
        self.api.is_running = True
        self.host.port_open = lambda port: False
        with self.assertRaises(crafty.CraftyError):
            self.adapter.allowlist("family", "add", "java", dict(JAVA))
        self.host.port_open = lambda port: True
        state = self.root / "crafty" / crafty.STATE_DIR
        state.mkdir(parents=True)
        (state / "host-drain.json").write_text(json.dumps({"boot_id": "boot-1"}))
        with self.assertRaises(crafty.CraftyError):
            self.adapter.allowlist("family", "add", "java", dict(JAVA))
        self.assertEqual(self.api.console, [])

    def test_a_linked_allowlist_file_is_never_read_or_replaced(self):
        target = self.root / "elsewhere.json"
        target.write_text(json.dumps([RENAMED]))
        self.allowlist.unlink()
        self.allowlist.symlink_to(target)
        for player, operation in ((dict(JAVA), "add"), ({"name": "Old_Name"}, "remove")):
            with self.subTest(operation=operation), self.assertRaises(crafty.CraftyError):
                self.adapter.allowlist("family", operation, "java", player)
        self.assertEqual(json.loads(target.read_text()), [RENAMED])
        self.assertEqual(self.api.console, [])

    def test_bad_identity_evidence_is_refused(self):
        self.write([{"uuid": "not-a-uuid", "name": "Old_Name"}])
        for player, operation in ((dict(JAVA), "add"), ({"name": "Old_Name"}, "remove")):
            with self.subTest(operation=operation), self.assertRaises(crafty.CraftyError):
                self.adapter.allowlist("family", operation, "java", player)
        self.assertEqual(self.api.console, [])

    def test_console_refuses_anything_but_one_line(self):
        for line in ("", "whitelist add A\nop A", "say a\rop A", "say \x00"):
            with self.subTest(line=line), self.assertRaises(crafty.CraftyError):
                self.adapter.console({"server_id": SERVER_ID}, line)
        self.assertEqual(self.api.console, [])


class OperatorTests(unittest.TestCase):
    """The operator action the launcher runs on a world's running server."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.ops = self.root / "crafty" / "servers" / SERVER_ID / "ops.json"
        self.ops.parent.mkdir(parents=True)
        self.ops.write_text("[]")
        self.api = FakeAPI(running=True)
        self.api.on_console = self.play
        self.host = FakeHost(self.api)
        self.adapter = crafty.Adapter(config(self.root), self.api, self.host)
        self.known = {"Sample_Java": JAVA, ".Sample_Player": BEDROCK}  # the names the server has seen

    def tearDown(self):
        self.temporary.cleanup()

    def play(self, line):
        """op and deop change ops.json as the game does, for a name the server has seen."""
        command, _, name = line.partition(" ")
        entries = json.loads(self.ops.read_text())
        player = self.known.get(name)
        if player is None:
            return
        entries = [entry for entry in entries if entry["uuid"] != player["uuid"]]
        if command == "op":
            entries.append({**player, "level": 4, "bypassesPlayerLimit": False})
        self.ops.write_text(json.dumps(entries))

    def test_op_and_deop_go_to_the_console_and_are_confirmed_in_ops_json(self):
        result = self.adapter.operator("family", "add", "java", dict(JAVA))
        self.assertEqual(result, {"instance": "family", "edition": "java", "operation": "add", "operators": "updated"})
        result = self.adapter.operator("family", "add", "bedrock", dict(BEDROCK))
        self.assertEqual(result["operators"], "updated")
        self.assertEqual(self.api.console, [(SERVER_ID, "op Sample_Java"), (SERVER_ID, "op .Sample_Player")])
        self.assertEqual(self.adapter.operator("family", "add", "java", dict(JAVA))["operators"], "unchanged")
        self.assertEqual(self.adapter.operator("family", "remove", "java", dict(JAVA))["operators"], "updated")
        self.assertEqual([entry["uuid"] for entry in json.loads(self.ops.read_text())], [BEDROCK["uuid"]])

    def test_a_player_the_server_has_not_seen_times_out_without_naming_them(self):
        self.known = {}
        with self.assertRaises(crafty.CraftyError) as caught:
            self.adapter.operator("family", "add", "bedrock", dict(BEDROCK))
        self.assertIn("becomes an operator at its next start", str(caught.exception))
        self.assertNotIn("Sample", str(caught.exception))
        self.assertEqual(self.host.clock, 60)

    def test_removing_an_operator_the_server_has_not_seen_times_out_and_says_so(self):
        # The start wrote the player into ops.json, but the server cannot resolve their Floodgate name until they join.
        self.ops.write_text(json.dumps([{**BEDROCK, "level": 4, "bypassesPlayerLimit": False}]))
        self.known = {}
        with self.assertRaises(crafty.CraftyError) as caught:
            self.adapter.operator("family", "remove", "bedrock", dict(BEDROCK))
        self.assertIn("stays an operator until its next start", str(caught.exception))
        self.assertNotIn("Sample", str(caught.exception))
        self.assertEqual(self.api.console, [(SERVER_ID, "deop .Sample_Player")])

    def test_a_stopped_server_or_a_linked_ops_file_is_refused(self):
        target = self.root / "elsewhere.json"
        target.write_text("[]")
        self.ops.unlink()
        self.ops.symlink_to(target)
        with self.assertRaises(crafty.CraftyError):
            self.adapter.operator("family", "add", "java", dict(JAVA))
        self.api.is_running = False
        with self.assertRaisesRegex(crafty.CraftyError, "running, ready server"):
            self.adapter.operator("family", "add", "java", dict(JAVA))
        self.assertEqual((self.api.console, target.read_text()), ([], "[]"))


class ConsoleTests(unittest.TestCase):
    """The console action an operator runs in a Session Manager shell on the host."""

    ANSWER = "[10:00:00] [Server thread/INFO]: There are 1 whitelisted player(s): Sample_Java"

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.log = self.root / "crafty" / "servers" / SERVER_ID / "logs" / "latest.log"
        self.log.parent.mkdir(parents=True)
        self.log.write_text('[09:59:59] [Server thread/INFO]: Done (3.2s)! For help, type "help"\n')
        self.api = FakeAPI(running=True)
        self.api.on_console = lambda line: self.say(self.ANSWER + "\n")
        self.host = FakeHost(self.api)
        self.adapter = crafty.Adapter(config(self.root), self.api, self.host)

    def tearDown(self):
        self.temporary.cleanup()

    def say(self, text):
        with self.log.open("a") as log:
            log.write(text)

    def test_the_line_goes_to_the_console_and_what_the_server_logged_next_comes_back(self):
        result = self.adapter.console_command("family", "whitelist list")
        self.assertEqual(result, {"instance": "family", "sent": "whitelist list", "log": [self.ANSWER]})
        self.assertEqual(self.api.console, [(SERVER_ID, "whitelist list")])
        self.assertEqual(self.host.clock, crafty.CONSOLE_WAIT)

    def test_the_log_read_back_is_bounded_and_whole_lines_only(self):
        self.api.on_console = lambda line: self.say("".join(f"[10:00:00] [Server thread/INFO]: line {n}\n" for n in range(300)) + "[10:00:01] partly")
        log = self.adapter.console_command("family", "list")["log"]
        self.assertEqual(len(log), crafty.CONSOLE_LOG_LINES)
        self.assertEqual(log[-1], "[10:00:00] [Server thread/INFO]: line 199")
        long = "[10:00:00] [Server thread/INFO]: " + "x" * 1000
        self.api.on_console = lambda line: self.say((long + "\n") * 100)  # about 100 KB at once
        log = self.adapter.console_command("family", "list")["log"]
        self.assertEqual(log, [long] * (crafty.CONSOLE_LOG_LIMIT // (len(long) + 1)))

    def test_the_lines_after_a_log_rollover_come_from_the_new_log(self):
        def roll(line):
            self.log.rename(self.log.parent / "2026-10-12-1.log")  # as log4j renames before it creates the new log
            self.log.write_text(self.ANSWER + "\n")

        self.api.on_console = roll
        self.assertEqual(self.adapter.console_command("family", "whitelist list")["log"], [self.ANSWER])

    def test_refuses_a_held_lock_a_draining_host_a_stopped_server_more_than_one_line_or_a_linked_log(self):
        def held(path):
            raise crafty.CraftyError("another lifecycle command is running; retry when it finishes")

        self.host.lock = held
        with self.assertRaisesRegex(crafty.CraftyError, "another lifecycle command"):
            self.adapter.console_command("family", "list")
        del self.host.lock
        self.api.is_running = False
        with self.assertRaisesRegex(crafty.CraftyError, "^start the server before sending console commands$"):
            self.adapter.console_command("family", "list")
        self.api.is_running = True
        for line in ("", "say a\nop A", "say a\rop A", "say \x00"):
            with self.subTest(line=line), self.assertRaisesRegex(crafty.CraftyError, "one line"):
                self.adapter.console_command("family", line)
        elsewhere = self.root / "elsewhere.log"
        elsewhere.write_text("")
        self.log.unlink()
        self.log.symlink_to(elsewhere)
        with self.assertRaisesRegex(crafty.CraftyError, "server log"):
            self.adapter.console_command("family", "list")
        crafty.write_durably(self.root / "crafty" / crafty.STATE_DIR / "host-drain.json", {"boot_id": "boot-1"})
        with self.assertRaisesRegex(crafty.CraftyError, "^host is draining; start the host again before sending console commands$"):
            self.adapter.console_command("family", "list")
        self.assertEqual(self.api.console, [])

    def test_the_cli_prints_one_json_object(self):
        path = self.root / "operator.json"
        path.write_text(json.dumps(config(self.root)))
        for running, code, answer in ((True, 0, {"instance": "family", "sent": "whitelist list", "log": [self.ANSWER]}),
                                      (False, 1, {"error": "start the server before sending console commands"})):
            self.api.is_running = running
            output = io.StringIO()
            with self.subTest(running=running), contextlib.redirect_stdout(output):
                result = crafty.main(["--config", str(path), "console", "family", "whitelist list"], api=self.api, host=self.host)
            self.assertEqual((result, json.loads(output.getvalue())), (code, answer))


# The first admin login a fresh Crafty writes, in these tests only: made up, and named so no scanner takes it for a real one.
FIRST_ADMIN_PHRASE = "made-up-first-phrase"


class FakeFreshCrafty(FakeAPI):
    """A freshly installed Crafty: its first admin login, and the API key endpoints a session may use."""

    SESSION, KEY = "session." + "s" * 40, "key." + "k" * 40

    def __init__(self):
        super().__init__()
        self.token = None  # the adapter sets the session, then the key
        self.answers = {"login": {"token": self.SESSION, "user_id": "1", "page": "/panel/dashboard"}, "key": {"id": 7}, "token": self.KEY}
        self.sent = []

    def request(self, method, path, body=None, text=None):
        self.sent.append((method, path, body, self.token))
        if path == "/api/v2/auth/login" and method == "POST":
            if body != {"username": "admin", "password": FIRST_ADMIN_PHRASE}:
                raise crafty.CraftyError("Crafty API POST request failed")  # Crafty answers 401
            return {"status": "ok", "data": self.answers["login"]}
        if self.token != (self.SESSION if path.startswith("/api/v2/users/") else self.KEY):
            raise crafty.CraftyError(f"Crafty API {method} request failed")
        if path == "/api/v2/users/1/key" and method == "PATCH":
            return {"status": "ok", "data": self.answers["key"]}
        if path == "/api/v2/users/1/key/7" and method == "GET":
            return {"status": "ok", "data": self.answers["token"]}
        return super().request(method, path, body, text)


class SetupAPIKeyTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.creds = self.root / "crafty" / "config" / "default-creds.txt"
        self.creds.parent.mkdir(parents=True)
        # As Crafty 4.11 writes it on a fresh install.
        self.login = json.dumps({"username": "admin", "password": FIRST_ADMIN_PHRASE, "info": "This is NOT where you change your password."}, indent=4)
        self.creds.write_text(self.login)
        self.creds.chmod(0o600)
        (self.root / "etc").mkdir()
        self.token_file, self.admin_file = self.root / "etc" / "crafty-api.token", self.root / "etc" / "crafty-admin.json"
        self.path = self.root / "operator.json"
        self.path.write_text(json.dumps(dict(config(self.root), token_file=str(self.token_file))))
        self.api = FakeFreshCrafty()

    def tearDown(self):
        self.temporary.cleanup()

    def setup_api_key(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = crafty.main(["--config", str(self.path), "setup-api-key"], api=self.api, host=FakeHost(self.api))
        return code, output.getvalue()

    def assertNothingSetUp(self, output):
        self.assertIn("error", json.loads(output))
        for secret in (FIRST_ADMIN_PHRASE, FakeFreshCrafty.SESSION, FakeFreshCrafty.KEY):
            self.assertNotIn(secret, output)
        self.assertFalse(os.path.lexists(self.token_file))
        self.assertFalse(os.path.lexists(self.admin_file))
        self.assertEqual(self.creds.read_text(), self.login)

    def test_the_key_is_stored_for_root_alone_and_the_first_login_leaves_crafty(self):
        output = io.StringIO()
        # Run as the host runs it: main makes the client, which has no token yet.
        with unittest.mock.patch.object(crafty, "CraftyAPI", return_value=self.api) as client, contextlib.redirect_stdout(output):
            code = crafty.main(["--config", str(self.path), "setup-api-key"], host=FakeHost(self.api))
        client.assert_called_once_with("https://127.0.0.1:8443", None)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.getvalue()),
                         {"key": "lifecycle", "token_file": str(self.token_file), "admin_file": str(self.admin_file)})
        for secret in (FIRST_ADMIN_PHRASE, FakeFreshCrafty.SESSION, FakeFreshCrafty.KEY):
            self.assertNotIn(secret, output.getvalue())
        self.assertEqual(self.token_file.read_text(), FakeFreshCrafty.KEY)
        self.assertEqual(self.admin_file.read_text(), self.login)
        for path in (self.token_file, self.admin_file):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertFalse(os.path.lexists(self.creds))
        self.assertEqual(self.api.sent, [
            ("POST", "/api/v2/auth/login", {"username": "admin", "password": FIRST_ADMIN_PHRASE}, None),
            ("PATCH", "/api/v2/users/1/key", {"name": "lifecycle", "full_access": True, "server_permissions_mask": "00000000",
                                              "crafty_permissions_mask": "000"}, FakeFreshCrafty.SESSION),
            ("GET", "/api/v2/users/1/key/7", None, FakeFreshCrafty.SESSION),
            ("GET", "/api/v2/servers", None, FakeFreshCrafty.KEY)])

    def test_an_existing_token_file_or_admin_file_is_never_replaced(self):
        cases = ((self.token_file, False, "the API key is already set up"),
                 (self.token_file, True, "the API key is already set up"),
                 (self.admin_file, False, f"{self.admin_file} holds an earlier Crafty login; move it away, then run setup-api-key again"))
        for path, link, error in cases:
            with self.subTest(path=path.name, link=link):
                if link:
                    path.symlink_to(self.root / "elsewhere")  # dangling, so exists() alone would miss it
                else:
                    path.write_text("earlier")
                # A key set up earlier has moved the first login away; an admin file alone blocks a fresh setup.
                moved = path == self.token_file
                if moved:
                    self.creds.unlink()
                code, output = self.setup_api_key()
                self.assertEqual((code, json.loads(output)), (1, {"error": error}))
                self.assertFalse(os.path.lexists(self.root / "elsewhere"))
                self.assertEqual(path.is_symlink(), link)
                if not link:
                    self.assertEqual(path.read_text(), "earlier")
                self.assertEqual(self.api.sent, [])
                if moved:
                    self.assertFalse(os.path.lexists(self.creds))
                    self.creds.write_text(self.login)
                self.assertEqual(self.creds.read_text(), self.login)
                path.unlink()

    def test_a_setup_cut_off_after_storing_the_token_finishes_the_move(self):
        checked = [("GET", "/api/v2/servers", None, FakeFreshCrafty.KEY)]
        # The token was stored, then the setup stopped before the login left Crafty's config folder, or after an
        # identical copy of it was stored but before default-creds.txt was gone for good.
        for copied in (False, True):
            with self.subTest(copied=copied):
                self.api = FakeFreshCrafty()
                self.token_file.write_text(FakeFreshCrafty.KEY + "\n")
                if copied:
                    self.admin_file.write_text(self.login)
                    self.admin_file.chmod(0o600)
                synced, fsync = [], os.fsync

                def recorded(descriptor):
                    info = os.fstat(descriptor)
                    synced.append(((info.st_dev, info.st_ino), os.path.lexists(self.creds)))
                    fsync(descriptor)

                with unittest.mock.patch.object(crafty.os, "fsync", recorded):
                    code, output = self.setup_api_key()
                self.assertEqual((code, json.loads(output)), (0, {"token_file": str(self.token_file), "admin_file": str(self.admin_file)}))
                # The copy, written now or by the cut-off run, is on disk before the login it copies is removed.
                info = self.admin_file.stat()
                self.assertIn(((info.st_dev, info.st_ino), True), synced)
                self.assertNotIn(FIRST_ADMIN_PHRASE, output)
                self.assertEqual(self.api.sent, checked)  # only the stored key's check, no new key
                self.assertEqual(self.token_file.read_text(), FakeFreshCrafty.KEY + "\n")
                self.assertEqual(self.admin_file.read_text(), self.login)
                self.assertEqual(stat.S_IMODE(self.admin_file.stat().st_mode), 0o600)
                self.assertFalse(os.path.lexists(self.creds))
                # Run once more, there is nothing left to do.
                code, output = self.setup_api_key()
                self.assertEqual((code, json.loads(output)), (1, {"error": "the API key is already set up"}))
                for path in (self.token_file, self.admin_file):
                    path.unlink()
                self.creds.write_text(self.login)

    def test_a_token_this_crafty_does_not_accept_leaves_its_first_login_in_place(self):
        # An empty token from a cut-off write, a link, or the token of the Crafty a lost data disk held.
        refusal = (f"Crafty does not accept the key in {self.token_file}; once Crafty has started, run setup-api-key again, "
                   "and if it still refuses, remove that file first")
        for case in ("empty", "a link", "another Crafty's"):
            with self.subTest(case=case):
                self.api = FakeFreshCrafty()
                if case == "a link":
                    elsewhere = self.root / "elsewhere"
                    elsewhere.write_text(FakeFreshCrafty.KEY)
                    self.token_file.symlink_to(elsewhere)
                else:
                    self.token_file.write_text("" if case == "empty" else "other." + "k" * 40)
                code, output = self.setup_api_key()
                self.assertEqual((code, json.loads(output)), (1, {"error": refusal}))
                self.assertEqual(self.creds.read_text(), self.login)
                self.assertFalse(os.path.lexists(self.admin_file))
                self.assertNotIn(FakeFreshCrafty.KEY, output)
                if case != "another Crafty's":
                    self.assertEqual(self.api.sent, [])  # no token that could not be Crafty's is ever sent
                self.token_file.unlink()
        # Once that file is gone, the setup runs from the start.
        code, _ = self.setup_api_key()
        self.assertEqual(code, 0)
        self.assertEqual(self.token_file.read_text(), FakeFreshCrafty.KEY)

    def test_finishing_the_move_never_replaces_another_admin_file_or_follows_a_link(self):
        self.token_file.write_text(FakeFreshCrafty.KEY)
        self.admin_file.write_text("earlier")
        code, output = self.setup_api_key()
        refusal = f"{self.admin_file} is not a plain copy of the login in default-creds.txt; move it away, then run setup-api-key again"
        self.assertEqual((code, json.loads(output)), (1, {"error": refusal}))
        self.assertEqual(self.admin_file.read_text(), "earlier")
        self.assertEqual(self.creds.read_text(), self.login)
        # A link counts as another file, even to a copy of this same login.
        self.admin_file.unlink()
        copy = self.root / "copy.json"
        copy.write_text(self.login)
        self.admin_file.symlink_to(copy)
        code, output = self.setup_api_key()
        self.assertEqual((code, json.loads(output)), (1, {"error": refusal}))
        self.assertTrue(self.admin_file.is_symlink())
        self.assertEqual(self.creds.read_text(), self.login)
        self.admin_file.unlink()
        elsewhere = self.root / "elsewhere.json"
        elsewhere.write_text(self.login)
        self.creds.unlink()
        self.creds.symlink_to(elsewhere)
        code, output = self.setup_api_key()
        self.assertEqual(code, 1)
        self.assertIn("default-creds.txt does not hold Crafty's first admin login", json.loads(output)["error"])
        self.assertNotIn(FIRST_ADMIN_PHRASE, output)
        self.assertFalse(os.path.lexists(self.admin_file))
        self.assertTrue(self.creds.is_symlink())

    def test_without_crafty_s_first_login_nothing_is_asked(self):
        elsewhere = self.root / "elsewhere.json"
        elsewhere.write_text(self.login)
        cases = {"missing": None, "not JSON": "admin " + FIRST_ADMIN_PHRASE, "no password": json.dumps({"username": "admin"}),
                 "a link": elsewhere}
        for case, content in cases.items():
            with self.subTest(case=case):
                self.creds.unlink(missing_ok=True)
                if isinstance(content, Path):
                    self.creds.symlink_to(content)
                elif content is not None:
                    self.creds.write_text(content)
                code, output = self.setup_api_key()
                self.assertEqual(code, 1)
                self.assertIn("default-creds.txt does not hold Crafty's first admin login", json.loads(output)["error"])
                self.assertNotIn(FIRST_ADMIN_PHRASE, output)
                self.assertEqual(self.api.sent, [])
                self.assertFalse(os.path.lexists(self.token_file))

    def test_answers_crafty_should_never_give_store_nothing(self):
        cases = {
            "a login without a token": ("login", {"user_id": "1"}),
            "a user ID that is a path": ("login", {"token": FakeFreshCrafty.SESSION, "user_id": "1/../2"}),
            "a session token on two lines": ("login", {"token": FakeFreshCrafty.SESSION + "\nX: 1", "user_id": "1"}),
            "no key ID": ("key", {}),
            "a key ID that is true": ("key", {"id": True}),
            "a key ID that is a path": ("key", {"id": "7/../8"}),
            "no token": ("token", None),
            "a token that is not text": ("token", {"token": FakeFreshCrafty.KEY}),
            "a token with a space": ("token", "key " + "k" * 40),
            "a token Crafty then refuses": ("token", "other." + "k" * 40),
        }
        for case, (step, answer) in cases.items():
            with self.subTest(case=case):
                self.api = FakeFreshCrafty()
                self.api.answers[step] = answer
                code, output = self.setup_api_key()
                self.assertEqual(code, 1)
                self.assertNothingSetUp(output)

    def test_a_refused_login_says_to_retry_once_crafty_has_started(self):
        self.login = json.dumps({"username": "admin", "password": "changed-since-install"})
        self.creds.write_text(self.login)
        code, output = self.setup_api_key()
        self.assertEqual((code, json.loads(output)), (1, {
            "error": "Crafty did not accept its first admin login; once Crafty has started, run setup-api-key again"}))
        self.assertNothingSetUp(output)
        self.assertEqual(len(self.api.sent), 1)


class FakeNewCrafty(FakeFreshCrafty):
    """Crafty as a new world host first starts it: its first admin login, no server, and an import that unpacks the
    staged archive into the server's folder."""

    def __init__(self, root: Path):
        super().__init__()
        self.name, self.root, self.no_servers, self.unpacks = "survival", root, True, True

    def request(self, method, path, body=None, text=None):
        answer = super().request(method, path, body, text)
        if (method, path) == ("POST", "/api/v2/servers") and self.unpacks:
            archive = body["minecraft_java_create_data"]["import_server_create_data"]["archive_name"]
            with zipfile.ZipFile(self.root / "crafty" / "import" / "upload" / archive) as bundle:
                bundle.extractall(self.root / "crafty" / "servers" / SERVER_ID)
        return answer


class ProvisionTests(unittest.TestCase):
    """The first start on a new or replaced world host sets Crafty and the server up before it starts the game."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        (self.root / "etc").mkdir()
        self.token_file = self.root / "etc" / "crafty-api.token"
        self.config = dict(config(self.root, "survival"), token_file=str(self.token_file))
        self.manifest = content_manifest()
        self.server = self.root / "crafty" / "servers" / SERVER_ID
        self.marker = self.root / "crafty" / "state" / "survival-provisioned"
        self.creds = self.root / "crafty" / "config" / "default-creds.txt"
        self.api = FakeNewCrafty(self.root)
        self.host = FakeHost(self.api)
        self.host.compose = self.root / "compose.yaml"
        # User data has finished, and Crafty writes its first login when the service first starts it.
        self.host.bootstrapped = self.root / "bootstrapped"
        self.host.bootstrapped.write_bytes(b"")
        self.host.on_start_service = self.crafty_starts
        for artifact in self.manifest["artifacts"]:
            self.host.artifacts[artifact["url"]] = jar(artifact)

    def tearDown(self):
        self.temporary.cleanup()

    def crafty_starts(self):
        if not self.token_file.exists() and not self.creds.exists():
            self.creds.parent.mkdir(parents=True, exist_ok=True)
            self.creds.write_text(json.dumps({"username": "admin", "password": FIRST_ADMIN_PHRASE}))

    def adapter(self):
        return crafty.Adapter(self.config, self.api, self.host, self.manifest)

    def archive(self, stamp: str, level: bytes, verified: bool = True) -> str:
        """Store an archive of the world as an earlier host's stop stored it, with a jar no start wants any more."""
        members = [member("survival", tarfile.DIRTYPE), member("survival/fabric-server-launch.jar", data=b"an older paper"),
                   member("survival/server.properties", data=b"local=archived\nmax-players=1\n"),
                   member("survival/plugins", tarfile.DIRTYPE), member("survival/mods/Old.jar", data=b"old"),
                   member("survival/survival", tarfile.DIRTYPE), member("survival/survival/level.dat", data=level)]
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as bundle:
            for info, data in members:
                bundle.addfile(info, None if data is None else io.BytesIO(data))
        key = f"instances/survival/crafty/{stamp}.tar.gz"
        self.host.stored[key] = buffer.getvalue()
        if verified:
            self.host.stored[key + ".sha256"] = f"{hashlib.sha256(buffer.getvalue()).hexdigest()}  {stamp}.tar.gz\n".encode()
        return key

    def test_the_first_start_sets_crafty_up_and_starts_a_fresh_world(self):
        # The start arrives while user data still runs, and Crafty takes a while to write its first login.
        self.host.bootstrapped.unlink()
        self.host.on_start_service = None
        waits = []

        def sleep(seconds):
            waits.append(seconds)
            FakeHost.sleep(self.host, seconds)
            if len(waits) == 2:
                self.host.bootstrapped.write_bytes(b"")
            if len(waits) == 4:
                self.crafty_starts()

        self.host.sleep = sleep
        path = self.root / "operator.json"
        path.write_text(json.dumps(self.config))
        pinned = self.root / "server.json"
        pinned.write_text(json.dumps(pinned_manifest()))
        output = io.StringIO()
        # Run as the host runs it: the new host has no API token yet, so main makes the client without one.
        with unittest.mock.patch.object(crafty, "CraftyAPI", return_value=self.api) as client, contextlib.redirect_stdout(output):
            code = crafty.main(["--config", str(path), "start", "survival"], host=self.host, manifest=pinned)
        client.assert_called_once_with("https://127.0.0.1:8443", None)
        answer = json.loads(output.getvalue())
        self.assertEqual((code, answer["instance"], answer["application"], answer["ready"]), (0, "survival", "running", True))
        self.assertNotIn("changed_properties", answer)
        # Nothing ran before user data finished; then the Compose file, the service, and the adapter's own API key.
        self.assertEqual(self.host.calls[:2], [("compose", "write"), ("service", "start")])
        self.assertEqual(self.host.compose.read_bytes(), crafty.render_compose(self.manifest, self.root / "crafty"))
        self.assertEqual(self.token_file.read_text(), FakeNewCrafty.KEY)
        self.assertFalse(self.creds.exists())
        # One server named for the world, created from the staged content, which is then cleared away.
        (body,) = self.api.created
        self.assertIs(body["crash_detection"], True)
        self.assertIs(self.api.crash_detection, True)
        self.assertEqual(self.api.log, ["settings", "patch", "settings", "start_server"])
        imported = body["minecraft_java_create_data"]["import_server_create_data"]
        self.assertEqual((body["name"], imported["archive_name"], imported["mem_max"], imported["server_properties_port"]),
                         ("survival", "survival.zip", 5, 25565))
        self.assertEqual([path.name for path in (self.root / "crafty" / "import").rglob("*")], ["upload"])
        properties = (self.server / "server.properties").read_text()
        self.assertIn("level-name=survival\n", properties)
        self.assertIn("white-list=true\n", properties)
        self.assertEqual(sorted(path.name for path in (self.server / "mods").glob("*.jar")), mod_jars(self.manifest))
        # S3 held nothing for the world, so nothing was restored, and the marker went last.
        self.assertFalse(any(call[:2] == ("s3", "cp-down") for call in self.host.calls))
        self.assertEqual(json.loads(self.marker.read_text()), {"restored": None})
        self.assertEqual(self.api.actions, ["start_server"])
        # The next start finds the host set up.
        self.api.is_running = False
        self.host.calls.clear()
        self.adapter().start("survival")
        self.assertNotIn(("service", "start"), self.host.calls)
        self.assertEqual(len(self.api.created), 1)

    def test_a_retry_after_import_repairs_only_the_setting_crafty_dropped(self):
        self.api.patch_overrides["crash_detection"] = False
        with self.assertRaisesRegex(crafty.CraftyError, "crash detection"):
            self.adapter().start("survival")
        self.assertEqual(self.api.command, ADVERTISED)
        self.assertEqual(self.api.log, ["settings", "patch", "settings"])
        self.api.patch_overrides.clear()
        self.api.log.clear()
        self.adapter().start("survival")
        self.assertEqual(len(self.api.created), 1)
        self.assertEqual(self.api.patches[-1], {"crash_detection": True})
        self.assertEqual(self.api.log, ["settings", "patch", "settings", "start_server"])

    def test_a_replaced_host_brings_back_the_newest_archive_with_its_checksum(self):
        self.archive("keep/20261012T180000Z", b"kept for a rollback")
        self.manifest["server_properties"]["max-players"] = 10
        self.archive("20261009T180000Z", b"an earlier session")
        newest = self.archive("20261010T180000Z", b"the last session")
        self.archive("20261011T180000Z", b"an upload that never got its checksum", verified=False)
        result = self.adapter().start("survival", [JAVA])
        self.assertTrue(result["ready"])
        self.assertEqual((self.server / "survival" / "level.dat").read_bytes(), b"the last session")
        self.assertEqual([call for call in self.host.calls if call[:2] == ("s3", "cp-down")], [("s3", "cp-down", newest)])
        self.assertEqual(json.loads(self.marker.read_text()), {"restored": newest})
        # The server created for the import held no play, so nothing of it is kept.
        self.assertEqual(list((self.root / "crafty" / "staging").iterdir()), [])
        # The start then applies the pinned content and the allowlist to the restored world as to any other.
        self.assertTrue((self.server / "server.properties").read_bytes().startswith(b"local=archived\nmax-players=10\n"))
        self.assertIn("max-players", result["changed_properties"])
        self.assertEqual((self.server / "fabric-server-launch.jar").read_bytes(), jar(self.manifest["artifacts"][0]))
        self.assertFalse((self.server / "mods" / "Old.jar").exists())
        self.assertEqual(json.loads((self.server / "whitelist.json").read_text()), [JAVA])
        self.assertEqual(len(self.api.created), 1)

    def test_a_replaced_host_brings_back_the_newest_archive_after_weekly_pruning(self):
        weekends = [self.archive("20261121T150000Z", b"a weekend"), self.archive("20261128T150000Z", b"a weekend")]
        older = self.archive("20261031T150000Z", b"long ago")
        busy = [self.archive(f"20261209T{hour:02d}0000Z", b"a busy day") for hour in range(6, 20)]
        newest = self.archive("20261209T200000Z", b"the last session")
        self.host.now = lambda: datetime.datetime(2026, 12, 9, 20, 0, tzinfo=datetime.timezone.utc)
        self.adapter().prune(self.config["backup"], "instances/survival/crafty/")
        self.assertNotIn(older, self.host.stored)
        self.assertTrue(all(key in self.host.stored for key in weekends + busy[1:]))
        self.assertTrue(self.adapter().start("survival")["ready"])
        self.assertEqual((self.server / "survival" / "level.dat").read_bytes(), b"the last session")
        self.assertEqual(json.loads(self.marker.read_text()), {"restored": newest})

    def test_only_kept_archives_block_a_fresh_world(self):
        self.archive("keep/20261012T180000Z", b"kept for a rollback")
        with self.assertRaisesRegex(crafty.CraftyError, "no archive with its SHA-256"):
            self.adapter().start("survival")
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.api.actions, [])

    def test_objects_without_a_verified_archive_fail_the_start(self):
        # A world existed here: starting a fresh one would bury it under new archives.
        self.archive("20261011T180000Z", b"an upload that never got its checksum", verified=False)
        for attempt in range(2):
            with self.assertRaisesRegex(crafty.CraftyError, "no archive with its SHA-256"):
                self.adapter().start("survival")
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.api.actions, [])
        self.assertEqual(len(self.api.created), 1)

    def test_a_host_whose_setup_never_finishes_fails_the_start(self):
        self.host.bootstrapped.unlink()
        with self.assertRaisesRegex(crafty.CraftyError, "^the host's setup did not finish$"):
            self.adapter().start("survival")
        self.assertEqual(self.host.clock, 600)
        self.assertEqual(self.host.calls, [])
        self.assertEqual(self.api.sent, [])

    def test_a_second_start_carries_on_where_the_first_ran_out_of_time(self):
        newest = self.archive("20261010T180000Z", b"the last session")
        download = self.host.download
        self.host.download = lambda *arguments: (_ for _ in ()).throw(crafty.CraftyError("AWS download did not finish"))
        with self.assertRaisesRegex(crafty.CraftyError, "AWS download did not finish"):
            self.adapter().start("survival")
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.api.actions, [])
        # Stopped as it is, the host archives nothing: the empty server must not become the world's newest archive.
        stored = dict(self.host.stored)
        self.assertEqual(self.adapter().host_drain()["instances"]["survival"],
                         {"instance": "survival", "application": "stopped", "backup": "not-required"})
        self.assertEqual(self.host.stored, stored)
        # Started again, it keeps the key and the server it has and goes on to the restore.
        self.host.boot, self.host.download = "boot-2", download
        self.host.calls.clear()
        self.assertTrue(self.adapter().start("survival")["ready"])
        self.assertEqual(len(self.api.created), 1)
        self.assertEqual(sum(sent[:2] == ("POST", "/api/v2/auth/login") for sent in self.api.sent), 1)
        self.assertNotIn(("compose", "write"), self.host.calls)
        self.assertEqual((self.server / "survival" / "level.dat").read_bytes(), b"the last session")
        self.assertEqual(json.loads(self.marker.read_text()), {"restored": newest})

    def test_a_second_start_waits_for_an_import_crafty_has_not_finished(self):
        self.api.unpacks = False
        with self.assertRaisesRegex(crafty.CraftyError, "has not finished unpacking"):
            self.adapter().start("survival")
        self.assertFalse(self.marker.exists())
        # Crafty finishes meanwhile; the archive it read from stayed in place until then.
        archive = self.root / "crafty" / "import" / "upload" / "survival.zip"
        with zipfile.ZipFile(archive) as bundle:
            bundle.extractall(self.server)
        self.assertTrue(self.adapter().start("survival")["ready"])
        self.assertEqual(len(self.api.created), 1)
        self.assertFalse(archive.exists())

    def test_the_cli_drains_a_new_host_that_has_no_api_token(self):
        path = self.root / "operator.json"
        path.write_text(json.dumps(self.config))
        for action in ("host-drain", "host-status"):
            output = io.StringIO()
            with self.subTest(action=action), contextlib.redirect_stdout(output):
                code = crafty.main(["--config", str(path), action], host=self.host)
                answer = json.loads(output.getvalue())
                self.assertEqual((code, answer["draining"]), (0, True))
                self.assertEqual({key: answer["instances"]["survival"][key] for key in ("instance", "application", "backup")},
                                 {"instance": "survival", "application": "stopped", "backup": "not-required"})


class CraftyAPITests(unittest.TestCase):
    def api(self, answer):
        api = crafty.CraftyAPI("https://127.0.0.1:8443/", "token")
        sent = []

        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        class Opener:
            def open(self, request, timeout):
                sent.append(request)
                return Response(answer)

        api.opener = Opener()
        return api, sent

    def test_console_lines_travel_as_the_raw_request_body(self):
        api, sent = self.api(b'{"status": "ok"}')
        api.request("POST", f"/api/v2/servers/{SERVER_ID}/stdin", text="whitelist add Sample_Java")
        self.assertEqual(sent[0].full_url, f"https://127.0.0.1:8443/api/v2/servers/{SERVER_ID}/stdin")
        self.assertEqual(sent[0].data, b"whitelist add Sample_Java")
        self.assertEqual(sent[0].get_header("Content-type"), "text/plain; charset=utf-8")
        self.assertEqual(sent[0].get_header("Authorization"), "Bearer token")

    def test_a_request_without_a_token_carries_no_authorization(self):
        api, sent = self.api(b'{"status": "ok", "data": {}}')
        api.token = None
        api.request("POST", "/api/v2/auth/login", {"username": "admin", "password": FIRST_ADMIN_PHRASE})
        self.assertFalse(sent[0].has_header("Authorization"))
        self.assertEqual(json.loads(sent[0].data), {"username": "admin", "password": FIRST_ADMIN_PHRASE})

    def test_a_stopped_server_refuses_the_console_line(self):
        api, _ = self.api(b'{"status": "error", "error": "SERVER_NOT_RUNNING"}')
        with self.assertRaises(crafty.CraftyError):
            api.request("POST", f"/api/v2/servers/{SERVER_ID}/stdin", text="whitelist reload")


class HostTests(unittest.TestCase):
    @unittest.skipUnless(Path("/proc/self/ns/mnt").exists(), "needs Linux /proc")
    def test_works_in_finds_a_process_in_its_folder_wherever_the_folder_moved(self):
        with tempfile.TemporaryDirectory() as scratch:
            folder, moved, other = Path(scratch) / "server", Path(scratch) / "moved", Path(scratch) / "other"
            folder.mkdir()
            other.mkdir()
            elsewhere = Path(scratch) / "namespace"
            elsewhere.write_bytes(b"")
            game = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], cwd=folder)
            try:
                host = crafty.Host()
                # A process in the adapter's own namespace, such as an operator's shell, is not the game.
                self.assertFalse(host.works_in(folder))
                # Seen from another namespace, as Crafty's container is from the host, it is.
                host.own_namespace = str(elsewhere)
                self.assertTrue(host.works_in(folder))
                folder.rename(moved)
                self.assertTrue(host.works_in(moved))
                self.assertFalse(host.works_in(other))
            finally:
                game.kill()
                game.wait()
            self.assertFalse(host.works_in(moved))

    def test_lifecycle_lock_refuses_a_second_command(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state" / "lifecycle.lock"
            host = crafty.Host()
            with host.lock(path):
                with self.assertRaises(crafty.CraftyError):
                    with host.lock(path):
                        pass
            with host.lock(path):
                pass

    def test_upload_streams_to_the_aws_cli(self):
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / "aws"
            received = Path(directory) / "received"
            fake.write_text(f"#!/bin/sh\necho \"$@\" > {received}.args\ncat > {received}\n")
            fake.chmod(0o755)
            with unittest.mock.patch.dict(os.environ, {"PATH": f"{directory}:{os.environ['PATH']}"}):
                crafty.Host().upload("us-west-2", "bucket", "a/b.tar.gz", 5, lambda sink: sink.write(b"hello"))
            self.assertEqual(received.read_bytes(), b"hello")
            self.assertIn("s3 cp - s3://bucket/a/b.tar.gz", Path(f"{received}.args").read_text())


    def test_download_streams_from_the_aws_cli(self):
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / "aws"
            fake.write_text(f"#!/bin/sh\necho \"$@\" > {directory}/args\nprintf hello\n")
            fake.chmod(0o755)
            received = []
            with unittest.mock.patch.dict(os.environ, {"PATH": f"{directory}:{os.environ['PATH']}"}):
                crafty.Host().download("us-west-2", "bucket", "a/b.tar.gz", lambda source: received.append(source.read()))
            self.assertEqual(received, [b"hello"])
            self.assertIn("s3 cp s3://bucket/a/b.tar.gz -", (Path(directory) / "args").read_text())

    def test_a_download_that_never_finishes_is_killed_and_reported(self):
        # Stalled with its stream open, after some bytes or after all of them: the read never ends on its own.
        for stall in ("printf partial; exec sleep 60", "printf hello; exec 1>&-; exec sleep 60"):
            with self.subTest(stall=stall), tempfile.TemporaryDirectory() as directory:
                fake = Path(directory) / "aws"
                fake.write_text(f"#!/bin/sh\n{stall}\n")
                fake.chmod(0o755)
                host = crafty.Host()
                host.download_seconds = 0.5
                started = time.monotonic()
                with unittest.mock.patch.dict(os.environ, {"PATH": f"{directory}:{os.environ['PATH']}"}):
                    with self.assertRaisesRegex(crafty.CraftyError, "^AWS download did not finish$"):
                        host.download("us-west-2", "bucket", "a/b.tar.gz", lambda source: source.read())
                self.assertLess(time.monotonic() - started, 10)

    def test_a_download_aws_gives_up_on_is_reported_as_aws_s_failure(self):
        # A short stream fails the archive's read too, but the archive is not at fault.
        def unpack(source):
            with tarfile.open(fileobj=source, mode="r|gz") as archive:
                archive.getmembers()

        for fails in ("exit 1", "printf partial; exit 1"):
            with self.subTest(fails=fails), tempfile.TemporaryDirectory() as directory:
                fake = Path(directory) / "aws"
                fake.write_text(f"#!/bin/sh\n{fails}\n")
                fake.chmod(0o755)
                with unittest.mock.patch.dict(os.environ, {"PATH": f"{directory}:{os.environ['PATH']}"}):
                    with self.assertRaisesRegex(crafty.CraftyError, "^AWS download failed$"):
                        crafty.Host().download("us-west-2", "bucket", "a/b.tar.gz", unpack)

    def test_a_read_that_fails_on_its_own_keeps_its_reason(self):
        # A bad archive or a full disk, whether aws has finished or is still sending, even when it would fail on the
        # closed stream.
        for raised in (tarfile.ReadError("bad"), OSError(errno.ENOSPC, "full")):
            for sends in ("printf hello", "trap '' PIPE; while printf 0123456789abcdef; do :; done; exit 1"):
                with self.subTest(raised=type(raised).__name__, sends=sends), tempfile.TemporaryDirectory() as directory:
                    fake = Path(directory) / "aws"
                    fake.write_text(f"#!/bin/sh\n{sends}\n")
                    fake.chmod(0o755)

                    def read(source):
                        source.read(5)
                        raise raised

                    with unittest.mock.patch.dict(os.environ, {"PATH": f"{directory}:{os.environ['PATH']}"}):
                        with self.assertRaises(type(raised)) as caught:
                            crafty.Host().download("us-west-2", "bucket", "a/b.tar.gz", read)
                    self.assertIs(caught.exception, raised)


FAMILY_GOALS = ROOT / "tests" / "fixtures" / "family-goals"


def family_goals(name: str):
    return json.loads((FAMILY_GOALS / name).read_text())


def stats_document(**categories) -> bytes:
    return json.dumps({"stats": categories, "DataVersion": 4000}).encode()


class ReadingTests(unittest.TestCase):
    """A confirmed stop stores one private reading of the world's player counters beside its archive (ADR 0012)."""

    UUID_A = "a1e00000-0000-4000-8000-000000000001"
    UUID_B = "b0b00000-0000-4000-8000-000000000003"
    STAMP = "20261010T180000Z"
    KEY = f"instances/survival/readings/{STAMP}.json"

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.server = self.root / "crafty" / "servers" / SERVER_ID
        (self.server / "survival").mkdir(parents=True)
        (self.server / "server.properties").write_bytes(b"level-name=survival\n")
        provisioned(self.root, "survival")
        self.api = FakeAPI(running=True, name="survival")
        self.host = FakeHost(self.api)
        self.adapter = crafty.Adapter(config(self.root, "survival"), self.api, self.host)

    def put(self, layout: str, uuid: str, data: bytes | None = None, level: str = "survival") -> Path:
        folder = self.server / level / layout
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{uuid}.json"
        path.write_bytes(data if data is not None else stats_document())
        return path

    def stop(self) -> tuple[dict, str]:
        self.api.is_running = True
        with contextlib.redirect_stderr(io.StringIO()) as warnings:
            result = self.adapter.stop("survival")
        return result, warnings.getvalue()

    def reading(self) -> dict:
        return json.loads(self.host.stored[self.KEY])

    def assertNoReading(self, warnings: str, reason: str) -> None:
        self.assertEqual(warnings, f"warning: no goal reading stored for this stop: {reason}\n")
        self.assertNotIn(self.KEY, self.host.stored)

    def test_the_synthetic_family_reads_the_same_in_both_layouts_and_matches_the_fixture(self):
        scenario = family_goals("stops.json")
        for stop in scenario["stops"]:
            with self.subTest(stamp=stop["stamp"]), tempfile.TemporaryDirectory() as scratch:
                server = Path(scratch)
                (server / "survival").mkdir()
                (server / "server.properties").write_bytes(b"level-name=survival\n")
                for file in stop["files"]:
                    folder = server / "survival" / file["layout"]
                    folder.mkdir(parents=True, exist_ok=True)
                    uuid = scenario["identities"][file["identity"]]["uuid"]
                    (folder / f"{uuid}.json").write_text(json.dumps({"stats": file["stats"], "DataVersion": 4000}))
                with crafty._ServerFolder(server) as folder:
                    players = crafty._Reading(folder, "survival", time.monotonic).players()
                expected = family_goals(f"reading-{'before' if stop is scenario['stops'][0] else 'after'}.json")
                self.assertEqual(players, expected["players"])

    def test_a_stop_stores_the_reading_at_the_stamp_of_its_archive_and_nothing_else_in_it(self):
        self.put("players/stats", self.UUID_A, stats_document(**{
            "minecraft:mined": {"minecraft:diamond_ore": 2, "minecraft:deepslate_diamond_ore": 1, "minecraft:stone": 90},
            "minecraft:custom": {"minecraft:mob_kills": 4, "minecraft:play_time": 77},
            "minecraft:crafted": {"minecraft:stick": 3, "minecraft:torch": 4},
            "minecraft:killed": {"minecraft:ender_dragon": 1, "minecraft:zombie": 5}}))
        result, warnings = self.stop()
        self.assertEqual((result["backup"], warnings), ("complete", ""))
        digest = crafty.reading_digest("survival", self.UUID_A)
        self.assertEqual(digest, hashlib.sha256(f"minecraft-reading:v1:survival:{self.UUID_A}".encode()).hexdigest())
        body = self.host.stored[self.KEY]
        self.assertEqual(json.loads(body), {"schema": 1, "world": "survival", "taken_at": "2026-10-10T18:00:00Z", "players": {
            digest: {"diamond_ore": 3, "logs": 0, "mob_kills": 4, "crafted": 7, "ender_dragon": 1}}})
        self.assertEqual(body, json.dumps(json.loads(body), sort_keys=True, separators=(",", ":")).encode() + b"\n")
        for private in (self.UUID_A, "AlexTest", "play_time", "zombie", str(self.root)):
            self.assertNotIn(private.encode(), body)
        state = json.loads((self.root / "crafty" / "state" / "survival.json").read_text())
        self.assertEqual((state["backup"], state["key"]), ("complete", f"instances/survival/crafty/{self.STAMP}.tar.gz"))
        self.assertFalse(any((self.root / "crafty" / "staging").iterdir()))

    def test_the_counters_are_the_five_families_and_a_missing_one_is_zero(self):
        logs = {f"minecraft:{block}": 1 for block in (
            "oak_log", "spruce_log", "birch_log", "jungle_log", "acacia_log", "dark_oak_log", "mangrove_log", "cherry_log",
            "pale_oak_log", "stripped_oak_log", "stripped_spruce_log", "stripped_birch_log", "stripped_jungle_log",
            "stripped_acacia_log", "stripped_dark_oak_log", "stripped_mangrove_log", "stripped_cherry_log", "stripped_pale_oak_log")}
        not_logs = {f"minecraft:{block}": 100 for block in (
            "oak_wood", "stripped_oak_wood", "oak_planks", "crimson_stem", "warped_stem", "bamboo_block", "ancient_debris", "gold_ore")}
        self.put("players/stats", self.UUID_A, stats_document(**{"minecraft:mined": {**logs, **not_logs}}))
        self.put("players/stats", self.UUID_B, stats_document())
        self.assertEqual(self.stop()[1], "")
        players = self.reading()["players"]
        self.assertEqual(players[crafty.reading_digest("survival", self.UUID_A)],
                         {"diamond_ore": 0, "logs": 18, "mob_kills": 0, "crafted": 0, "ender_dragon": 0})
        self.assertEqual(players[crafty.reading_digest("survival", self.UUID_B)],
                         {"diamond_ore": 0, "logs": 0, "mob_kills": 0, "crafted": 0, "ender_dragon": 0})
        self.assertEqual(len(players), 2)

    def test_the_current_layout_wins_over_the_legacy_one_and_a_player_counts_once(self):
        self.put("players/stats", self.UUID_A, stats_document(**{"minecraft:mined": {"minecraft:diamond_ore": 8}}))
        self.put("stats", self.UUID_A, stats_document(**{"minecraft:mined": {"minecraft:diamond_ore": 3}}))
        self.put("stats", self.UUID_B, stats_document(**{"minecraft:mined": {"minecraft:diamond_ore": 6}}))
        self.assertEqual(self.stop()[1], "")
        players = self.reading()["players"]
        self.assertEqual({digest: counters["diamond_ore"] for digest, counters in players.items()},
                         {crafty.reading_digest("survival", self.UUID_A): 8, crafty.reading_digest("survival", self.UUID_B): 6})

    def test_a_faulty_superseded_legacy_file_is_not_read_but_one_nobody_replaced_is_unavailable(self):
        self.put("players/stats", self.UUID_A, stats_document(**{"minecraft:mined": {"minecraft:diamond_ore": 8}}))
        self.put("stats", self.UUID_A, b"not json at all")
        self.assertEqual(self.stop()[1], "")
        self.assertEqual(len(self.reading()["players"]), 1)

    def test_a_world_with_no_statistics_folder_reads_as_nobody_having_played(self):
        self.assertEqual(self.stop()[1], "")
        self.assertEqual(self.reading()["players"], {})

    def test_faulty_input_is_unavailable_and_never_becomes_a_zero_or_a_partial_reading(self):
        big = crafty.SAFE_INTEGER + 1
        faults = {
            "invalid JSON": b"{not json",
            "no statistics": json.dumps({"DataVersion": 4000}).encode(),
            "not an object": b"[1, 2]",
            "a category that is not an object": stats_document(**{"minecraft:mined": [1]}),
            "a count that is text": stats_document(**{"minecraft:mined": {"minecraft:diamond_ore": "5"}}),
            "a fractional count": stats_document(**{"minecraft:mined": {"minecraft:diamond_ore": 1.5}}),
            "a negative count": stats_document(**{"minecraft:custom": {"minecraft:mob_kills": -1}}),
            "a boolean count": stats_document(**{"minecraft:killed": {"minecraft:ender_dragon": True}}),
            "a count past what the site can hold": stats_document(**{"minecraft:crafted": {"minecraft:stick": big}}),
            "a total past what the site can hold": stats_document(**{"minecraft:mined": {"minecraft:diamond_ore": big - 1, "minecraft:deepslate_diamond_ore": 2}}),
            "a not-a-number": b'{"stats": {"minecraft:custom": {"minecraft:mob_kills": NaN}}}',
            "nesting that exhausts the parser": b"[" * 100000 + b"]" * 100000,
        }
        for name, data in faults.items():
            with self.subTest(name), contextlib.redirect_stderr(io.StringIO()):
                self.put("players/stats", self.UUID_B, stats_document(**{"minecraft:mined": {"minecraft:diamond_ore": 9}}))
                self.put("players/stats", self.UUID_A, data)
                self.host.stored.clear()
                result, warnings = self.stop()
                self.assertEqual(result, {"instance": "survival", "application": "stopped", "backup": "complete"})
                self.assertTrue(warnings.startswith("warning: no goal reading stored for this stop: a "), warnings)
                self.assertEqual(warnings.count("\n"), 1)
                self.assertNotIn(self.KEY, self.host.stored)
                self.assertIn(f"instances/survival/crafty/{self.STAMP}.tar.gz.sha256", self.host.stored)
                (self.root / "crafty" / "state" / "survival.json").unlink()

    def test_what_is_not_a_regular_file_in_a_statistics_folder_is_unavailable(self):
        outside = self.root / "outside.json"
        outside.write_bytes(stats_document(**{"minecraft:mined": {"minecraft:diamond_ore": 99}}))
        cases = {
            "a link to a file": lambda folder: (folder / f"{self.UUID_A}.json").symlink_to(outside),
            "a folder in its place": lambda folder: (folder / f"{self.UUID_A}.json").mkdir(),
            "two files for one player": lambda folder: (folder / f"{self.UUID_A.upper()}.json").write_bytes(stats_document()),
        }
        for name, plant in cases.items():
            with self.subTest(name):
                shutil.rmtree(self.server / "survival" / "players", ignore_errors=True)
                folder = self.server / "survival" / "players" / "stats"
                folder.mkdir(parents=True)
                (folder / f"{self.UUID_A}.json").unlink(missing_ok=True)
                if name == "two files for one player":
                    (folder / f"{self.UUID_A}.json").write_bytes(stats_document())
                plant(folder)
                if len(list(folder.iterdir())) < 1 + (name == "two files for one player"):
                    continue  # a case-insensitive disk keeps one file for both names
                self.host.stored.clear()
                (self.root / "crafty" / "state" / "survival.json").unlink(missing_ok=True)
                _, warnings = self.stop()
                self.assertTrue(warnings.startswith("warning: no goal reading stored for this stop: a "), warnings)
                self.assertNotIn(self.KEY, self.host.stored)

    def test_a_statistics_folder_or_world_folder_swapped_for_a_link_is_unavailable(self):
        elsewhere = self.root / "elsewhere"
        (elsewhere / "stats").mkdir(parents=True)
        (elsewhere / "stats" / f"{self.UUID_A}.json").write_bytes(stats_document(**{"minecraft:mined": {"minecraft:diamond_ore": 99}}))
        (self.server / "survival" / "players").symlink_to(elsewhere)
        _, warnings = self.stop()
        self.assertNoReading(warnings, "a statistics folder is not a plain folder")
        (self.server / "survival" / "players").unlink()
        shutil.rmtree(self.server / "survival")
        (self.server / "survival").symlink_to(elsewhere)
        self.host.stored.clear()
        (self.root / "crafty" / "state" / "survival.json").unlink()
        _, warnings = self.stop()
        self.assertNoReading(warnings, "the world folder is not a plain folder")

    def test_the_world_folder_is_the_levels_actual_name_never_a_guess(self):
        (self.server / "server.properties").write_bytes(b"motd=Hi\nlevel-name=Family.World_2\nlevel-name=family-world\n")
        self.put("players/stats", self.UUID_A, stats_document(**{"minecraft:mined": {"minecraft:diamond_ore": 8}}), level="family-world")
        self.put("players/stats", self.UUID_B, stats_document(**{"minecraft:mined": {"minecraft:diamond_ore": 1}}), level="survival")
        (self.server / "family-world").mkdir(exist_ok=True)
        self.assertEqual(self.stop()[1], "")
        self.assertEqual(list(self.reading()["players"]), [crafty.reading_digest("survival", self.UUID_A)])

    def test_a_level_name_that_is_not_a_plain_folder_name_or_a_missing_level_is_unavailable(self):
        for properties, reason in ((b"level-name=../outside\n", "the level name is not a plain folder name"),
                                   (b"level-name=\n", "the level name is not a plain folder name"),
                                   (b"level-name=with space\n", "the level name is not a plain folder name"),
                                   (b"level-name=gone\n", "the world folder is missing"),
                                   (b"motd=no level name, so the game's default\n", "the world folder is missing"),
                                   (b"", "the world folder is missing")):
            with self.subTest(properties=properties):
                (self.server / "server.properties").write_bytes(properties)
                self.host.stored.clear()
                (self.root / "crafty" / "state" / "survival.json").unlink(missing_ok=True)
                self.assertNoReading(self.stop()[1], reason)

    def test_the_default_level_is_world_when_the_properties_name_none(self):
        (self.server / "server.properties").write_bytes(b"motd=Hi\n")
        self.put("players/stats", self.UUID_A, stats_document(**{"minecraft:mined": {"minecraft:diamond_ore": 2}}), level="world")
        self.assertEqual(self.stop()[1], "")
        self.assertEqual(len(self.reading()["players"]), 1)

    def test_the_reading_is_bounded_in_files_size_players_and_time(self):
        self.put("players/stats", self.UUID_A)
        cases = [
            ("READING_BODY_LIMIT", 10, "the goal reading is too large"),
            ("READING_FILE_LIMIT", 10, "the statistics files are too large"),
            ("READING_BYTES", 10, "the statistics files are too large"),
            ("READING_PLAYERS", 0, "the world has too many players' statistics"),
            ("READING_ENTRIES", 0, "a statistics folder holds too many entries"),
        ]
        for name, value, reason in cases:
            with self.subTest(name), unittest.mock.patch.object(crafty, name, value):
                self.host.stored.clear()
                (self.root / "crafty" / "state" / "survival.json").unlink(missing_ok=True)
                self.assertNoReading(self.stop()[1], reason)

    def test_a_reading_that_takes_too_long_gives_up(self):
        for index in range(3):
            self.put("players/stats", f"a1e00000-0000-4000-8000-00000000010{index}")
        ticks = iter(range(0, 1000, 15))
        self.host.monotonic = lambda: next(ticks)
        self.assertNoReading(self.stop()[1], "reading the statistics took too long")

    def test_the_largest_world_reads_in_a_few_seconds(self):
        document = stats_document(**{"minecraft:mined": {f"minecraft:block_{n}": n for n in range(400)},
                                     "minecraft:crafted": {f"minecraft:item_{n}": n for n in range(400)},
                                     "minecraft:custom": {"minecraft:mob_kills": 3}})
        for index in range(crafty.READING_PLAYERS):
            self.put("players/stats", f"a1e00000-0000-4000-8000-{index:012d}", document)
        started = time.perf_counter()
        result, warnings = self.stop()
        elapsed = time.perf_counter() - started
        self.assertEqual((result["backup"], warnings), ("complete", ""))
        self.assertEqual(len(self.reading()["players"]), crafty.READING_PLAYERS)
        self.assertLess(len(self.host.stored[self.KEY]), 200 * 1024)
        self.assertLess(elapsed, 5)

    def test_a_failed_upload_leaves_the_stop_complete_and_names_no_one(self):
        self.put("players/stats", self.UUID_A)
        for failure in (crafty.CraftyError("AWS put-object failed for AlexTest"), OSError("/secret/AlexTest"), RuntimeError("AlexTest")):
            with self.subTest(failure=type(failure).__name__):
                self.host.stored.clear()
                (self.root / "crafty" / "state" / "survival.json").unlink(missing_ok=True)
                self.host.reading_failure = failure
                result, warnings = self.stop()
                self.assertEqual(result, {"instance": "survival", "application": "stopped", "backup": "complete"})
                self.assertRegex(warnings, r"^warning: no goal reading stored for this stop: (the host could not store it|unexpected failure)\n$")
                self.assertNotIn("AlexTest", warnings)
                self.assertNotIn(self.UUID_A, warnings)
                self.assertEqual(self.adapter.status("survival")["backup"], "complete")
                self.assertIn(f"instances/survival/crafty/{self.STAMP}.tar.gz.sha256", self.host.stored)

    def test_a_repeated_drain_stores_no_second_reading_and_counts_nothing_twice(self):
        self.put("players/stats", self.UUID_A, stats_document(**{"minecraft:mined": {"minecraft:diamond_ore": 8}}))
        self.api.is_running = True
        self.adapter.host_drain()
        first = self.host.stored[self.KEY]
        self.host.calls.clear()
        # EC2 shutdown repeats the drain of a stopped, unchanged world.
        self.adapter.host_drain()
        self.assertEqual(self.host.stored[self.KEY], first)
        self.assertEqual([call for call in self.host.calls if call[:2] == ("s3", "put-reading")], [])
        self.assertEqual([key for key in self.host.stored if "/readings/" in key], [self.KEY])

    def test_the_next_stop_stores_its_own_reading_and_leaves_the_earlier_one_alone(self):
        self.put("players/stats", self.UUID_A, stats_document(**{"minecraft:mined": {"minecraft:diamond_ore": 8}}))
        self.stop()
        first = self.host.stored[self.KEY]
        self.put("players/stats", self.UUID_A, stats_document(**{"minecraft:mined": {"minecraft:diamond_ore": 9}}))
        self.host.now = lambda: datetime.datetime(2026, 10, 11, 9, 30, 0, tzinfo=datetime.timezone.utc)
        self.stop()
        self.assertEqual(self.host.stored[self.KEY], first)
        later = json.loads(self.host.stored["instances/survival/readings/20261011T093000Z.json"])
        self.assertEqual((later["taken_at"], [counters["diamond_ore"] for counters in later["players"].values()]),
                         ("2026-10-11T09:30:00Z", [9]))

    def test_a_reading_is_never_replaced(self):
        self.host.stored[self.KEY] = b"earlier"
        self.put("players/stats", self.UUID_A)
        _, warnings = self.stop()
        self.assertEqual(self.host.stored[self.KEY], b"earlier")
        self.assertRegex(warnings, "the host could not store it")

    def test_the_ordinary_archive_selection_recovery_and_retention_ignore_the_readings(self):
        self.put("players/stats", self.UUID_A)
        self.stop()
        prefix = "instances/survival/crafty/"
        present, keys = self.adapter.stored(config(self.root, "survival")["backup"], prefix)
        self.assertEqual(keys, [f"{prefix}{self.STAMP}.tar.gz"])
        self.assertTrue(all(key.startswith(prefix) for key in present))
        self.assertNotIn("readings", " ".join(present))

    def test_pruning_keeps_confirmation_even_for_a_stop_whose_reading_failed(self):
        self.put("players/stats", self.UUID_A)
        stamps = [f"20261221T{hour:02d}0000Z" for hour in range(crafty.KEEP_ARCHIVES + 3)]
        for index, stamp in enumerate(stamps):
            self.host.now = lambda: utc(stamp)
            self.host.reading_failure = crafty.CraftyError("unavailable") if index == 1 else None
            _, warning = self.stop()
            self.assertEqual(bool(warning), index == 1)
        prefix = "instances/survival/"
        for stamp in stamps[:3]:
            self.assertNotIn(prefix + "crafty/" + stamp + ".tar.gz", self.host.stored)
            self.assertEqual(self.host.stored.get(prefix + "readings/confirmed/" + stamp), b"")
        self.assertIn(prefix + "readings/" + stamps[0] + ".json", self.host.stored)
        self.assertNotIn(prefix + "readings/" + stamps[1] + ".json", self.host.stored)

    def test_a_failed_confirmation_defers_pruning_without_invalidating_the_new_backup(self):
        prefix = "instances/survival/crafty/"
        for hour in range(crafty.KEEP_ARCHIVES):
            key = f"{prefix}20261221T{hour:02d}0000Z.tar.gz"
            self.host.stored[key] = b"archive"
            self.host.stored[key + ".sha256"] = b"checksum"
        self.host.now = lambda: utc("20261221T180000Z")
        put = self.host.store_reading

        def fail_marker(region, bucket, key, body):
            if body is None:
                raise crafty.CraftyError("could not record stop")
            put(region, bucket, key, body)

        self.host.store_reading = fail_marker
        answer, warnings = self.stop()
        self.assertEqual(answer["backup"], "complete")
        self.assertIn("could not prune", warnings)
        self.assertIn(prefix + "20261221T000000Z.tar.gz.sha256", self.host.stored)
        self.assertIn(prefix + "20261221T180000Z.tar.gz.sha256", self.host.stored)
        self.host.store_reading = put
        self.adapter.prune(self.adapter.config["backup"], prefix)
        self.assertNotIn(prefix + "20261221T000000Z.tar.gz", self.host.stored)
        self.assertIn("instances/survival/readings/confirmed/20261221T000000Z", self.host.stored)

    def test_a_stop_without_a_provisioned_host_reads_nothing(self):
        (self.root / "crafty" / "state" / "survival-provisioned").unlink()
        self.assertEqual(self.adapter.stop("survival")["backup"], "not-required")
        self.assertEqual([key for key in self.host.stored if "/readings/" in key], [])


class StoreReadingTests(unittest.TestCase):
    def test_the_reading_is_created_once_with_a_short_limit_of_its_own(self):
        with unittest.mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, b"", b"")) as run:
            crafty.Host().store_reading("us-west-2", "bucket", "instances/survival/readings/20261010T180000Z.json", Path("/tmp/reading"))
        command, options = run.call_args.args[0], run.call_args.kwargs
        self.assertEqual(options["timeout"], crafty.READING_UPLOAD_SECONDS)
        self.assertEqual(command[command.index("s3api"):], [
            "s3api", "put-object", "--bucket", "bucket", "--key", "instances/survival/readings/20261010T180000Z.json",
            "--body", "/tmp/reading", "--content-type", "application/json", "--if-none-match", "*"])
        self.assertIn("--cli-read-timeout", command)

    def test_a_refusal_or_a_timeout_is_a_failure_with_fixed_words(self):
        with unittest.mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 1, b"", b"secret")):
            with self.assertRaisesRegex(crafty.CraftyError, "^AWS put-object failed$"):
                crafty.Host().store_reading("us-west-2", "bucket", "key", Path("/tmp/reading"))
        with unittest.mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired("aws", 15)):
            with self.assertRaisesRegex(crafty.CraftyError, "^AWS put-object could not finish$"):
                crafty.Host().store_reading("us-west-2", "bucket", "key", Path("/tmp/reading"))


class ConfigTests(unittest.TestCase):
    def write(self, value):
        handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        json.dump(value, handle)
        handle.close()
        self.addCleanup(Path(handle.name).unlink)
        return Path(handle.name)

    def test_valid_configuration_loads(self):
        self.assertEqual(crafty.load_config(self.write(config(Path("/srv/minecraft"))))["runtime"], "crafty")

    def test_only_loopback_api_is_accepted(self):
        for url in ("https://10.0.0.5:8443", "http://127.0.0.1:8443", "https://localhost:8443"):
            value = config(Path("/srv/minecraft"))
            value["crafty_url"] = url
            with self.subTest(url=url), self.assertRaises(crafty.CraftyError):
                crafty.load_config(self.write(value))

    def test_cli_reports_errors_as_json(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = crafty.main(["--config", "/nonexistent/operator.json", "host-status"])
        self.assertEqual(code, 1)
        self.assertIn("error", json.loads(output.getvalue()))

    def player_file(self, directory, value, mode=0o600):
        path = Path(directory) / "player.json"
        path.write_text(json.dumps(value))
        path.chmod(mode)
        return path

    def test_cli_runs_the_launchers_allowlist_command(self):
        # The exact command line lambda/launcher/allowlist.go sends, answered with the four fields it checks.
        with tempfile.TemporaryDirectory() as directory:
            path = self.write(config(Path(directory)))
            server_dir = Path(directory) / "crafty" / "servers" / SERVER_ID
            server_dir.mkdir(parents=True)
            (server_dir / "whitelist.json").write_text("[]")
            api = FakeAPI(running=True)
            api.on_console = lambda line: (server_dir / "whitelist.json").write_text(json.dumps([JAVA]))
            player = self.player_file(directory, JAVA)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = crafty.main(["--config", str(path), "allowlist", "family", "add", "--edition", "java",
                                    "--player-file", str(player)], api=api, host=FakeHost(api))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.getvalue()),
                         {"instance": "family", "edition": "java", "operation": "add", "allowlist": "updated"})

    def test_cli_runs_the_launchers_operator_command(self):
        # The exact command line lambda/launcher/operators.go sends, answered with the four fields it checks.
        with tempfile.TemporaryDirectory() as directory:
            path = self.write(config(Path(directory)))
            server_dir = Path(directory) / "crafty" / "servers" / SERVER_ID
            server_dir.mkdir(parents=True)
            (server_dir / "ops.json").write_text("[]")
            api = FakeAPI(running=True)
            api.on_console = lambda line: (server_dir / "ops.json").write_text(json.dumps([{**JAVA, "level": 4, "bypassesPlayerLimit": False}]))
            player = self.player_file(directory, JAVA)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = crafty.main(["--config", str(path), "operator", "family", "add", "--edition", "java",
                                    "--player-file", str(player)], api=api, host=FakeHost(api))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.getvalue()),
                         {"instance": "family", "edition": "java", "operation": "add", "operators": "updated"})
        self.assertEqual(api.console, [(SERVER_ID, "op Sample_Java")])

    def test_cli_refuses_a_shared_or_malformed_player_file_without_echoing_it(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.write(config(Path(directory)))
            for value, mode in ((JAVA, 0o644), ("[1, 2]", 0o600), ({"uuid": "bad", "name": "Sample_Java"}, 0o600)):
                api = FakeAPI(running=True)
                player = self.player_file(directory, value, mode)
                output = io.StringIO()
                with self.subTest(value=value, mode=mode), contextlib.redirect_stdout(output):
                    code = crafty.main(["--config", str(path), "allowlist", "family", "remove", "--edition", "java",
                                        "--player-file", str(player)], api=api, host=FakeHost(api))
                self.assertEqual(code, 1)
                self.assertIn("error", json.loads(output.getvalue()))
                self.assertNotIn("Sample_Java", output.getvalue())
                self.assertEqual(api.console, [])

    def test_cli_runs_host_status_through_the_adapter(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.write(config(Path(directory)))
            api = FakeAPI()
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = crafty.main(["--config", str(path), "host-status"], api=api, host=FakeHost(api))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.getvalue())["instances"]["family"]["application"], "stopped")


MANIFEST = ROOT / "runtime" / "crafty" / "server.json"
# All an import asks of a world's content: the jar Crafty launches.
LAUNCHES = {"jar": "fabric-server-launch.jar"}


class ManifestTests(unittest.TestCase):
    def test_repository_manifest_is_valid_and_pinned(self):
        manifest = crafty.load_manifest(MANIFEST)
        fabric, neoforge = manifest["loaders"]["fabric"], manifest["loaders"]["neoforge"]
        self.assertEqual([artifact["name"] for artifact in fabric["artifacts"]], ["fabric", "fabric-api", "geyser-fabric", "floodgate-fabric"])
        self.assertEqual([artifact["name"] for artifact in neoforge["artifacts"]],
                         ["neoforge-starter", "neoforge", "geyser-neoforge", "floodgate-neoforge"])
        # The starter runs the first file beside it whose name ends in installer.jar.
        self.assertEqual((fabric["jar"], neoforge["jar"], neoforge["artifacts"][1]["path"]),
                         ("fabric-server-launch.jar", "server.jar", "neoforge-installer.jar"))
        self.assertEqual(manifest["minecraft_version"], "26.4.1")
        self.assertTrue(manifest["base"]["server_properties"]["white-list"])
        self.assertTrue(manifest["base"]["server_properties"]["online-mode"])
        # Craig approved both Bedrock transports with built-in signaling on 2026-10-03 (#30), activated by #26.
        for loader in (fabric, neoforge):
            self.assertEqual(crafty.bedrock_transport(loader), "both")
            self.assertEqual(loader["managed_files"][0]["sha256"], "261b82a68cbdb7054e2071ef290027ca360cb5193d381c017796d97d54e4d5df")
            # Bedrock clients list the family server's own limit when Geyser cannot read it from the server.
            self.assertEqual(loader["managed_files"][0]["content"]["motd"]["max-players"], manifest["base"]["server_properties"]["max-players"])
        self.assertEqual([world["loader"] for world in manifest["worlds"]], ["fabric", "fabric", "neoforge"])
        # One host per world (ADR 0009): the first is the default, and each starts with every mod it lists but these.
        self.assertEqual([world["id"] for world in manifest["worlds"]], ["survival", "creative", "adventure"])
        self.assertEqual({world["id"]: sorted(name for name, default in world["mods"].items() if not default) for world in manifest["worlds"]},
                         {"survival": ["chunky", "worldedit"],
                          "creative": ["chunky", "fallingtree", "healing-campfire", "starter-kit"],
                          "adventure": ["chunky-neoforge"]})
        libraries = {need for mod in manifest["mods"].values() for need in mod.get("needs", [])}
        self.assertEqual(libraries, {"collective", "fabric-language-kotlin", "polymer"})
        for world in manifest["worlds"]:
            self.assertEqual(set(world["mods"]), {name for name, mod in manifest["mods"].items() if world["loader"] in mod["loaders"]} - libraries,
                             world["id"])
        # A loader skips a jar made for the other one, and the world starts without that mod.
        pins = [(mod["url"], mod["loaders"]) for mod in manifest["mods"].values()]
        pins += [(artifact["url"], [name]) for name, loader in manifest["loaders"].items() for artifact in loader["artifacts"]]
        for url, loaders in pins:
            for other in {"fabric", "neoforge"} - set(loaders):
                self.assertNotIn(other, url.lower())
        # Multiverse left with the worlds' own hosts.
        self.assertFalse([path for path in (mod["path"] for mod in manifest["mods"].values()) if "multiverse" in path.lower()])

    def test_a_world_s_content_is_the_base_with_its_own_properties_and_the_mods_that_are_on(self):
        manifest = crafty.load_manifest(MANIFEST)
        base, fabric, neoforge = manifest["base"], manifest["loaders"]["fabric"], manifest["loaders"]["neoforge"]
        loader = [artifact["name"] for artifact in fabric["artifacts"]]
        creative = crafty.world_content(manifest, "creative")
        self.assertEqual([artifact["name"] for artifact in creative["artifacts"]],
                         [*loader, "collective", "essential-commands", "fabric-language-kotlin", "flan", "graves", "ledger",
                          "lithium", "polymer", "replanting-crops", "safe-campfire", "sleep", "spark", "worldedit",
                          "zombie-proof-doors"])
        managed = {item["path"]: content.verified_managed_file_bytes(item) for item in creative["managed_files"]}
        self.assertEqual(set(managed), {GEYSER_CONFIG, "config/flan/flan_config.json", "config/ledger.toml",
                                        "config/serilum/nohostilesaroundcampfire.json", "config/universal-graves/config.json",
                                        "config/worldedit/worldedit.properties"})
        self.assertEqual(managed["config/ledger.toml"], b"[database]\nautoPurgeDays = 30\n")
        # From version 8.3 the mod ignores campfires that came with a village or another structure unless this is true.
        self.assertEqual(managed["config/serilum/nohostilesaroundcampfire.json"], b'{"campfiresInStructuresBlockSpawns":true}\n')
        # Without -1, Universal Graves lets anyone open a grave after 15 minutes.
        self.assertEqual(managed["config/universal-graves/config.json"], b'{"config_version":4,"protection":{"non_owner_protection_time":-1}}\n')
        # WorldEdit changes blocks without asking Flan, so false leaves it to the world's operators.
        self.assertEqual(managed["config/worldedit/worldedit.properties"], b"use-in-creative=false\n")
        self.assertEqual(creative["jar"], "fabric-server-launch.jar")
        self.assertEqual(creative["server_properties"], {**base["server_properties"], "level-name": "creative", "gamemode": "creative",
                                                         "force-gamemode": True, "motd": "Creative", "view-distance": 9})
        self.assertEqual(creative["crafty"], manifest["crafty"])
        # The mods named replace the defaults, and none leaves the base alone.
        only_flan = crafty.world_content(manifest, "creative", ["flan"])
        self.assertEqual([artifact["name"] for artifact in only_flan["artifacts"]], [*loader, "flan"])
        self.assertEqual([item["path"] for item in only_flan["managed_files"]], [GEYSER_CONFIG, "config/flan/flan_config.json"])
        # A library a mod needs goes on with it, once, and leaves with the last mod that needs it.
        self.assertEqual([artifact["name"] for artifact in crafty.world_content(manifest, "survival", ["healing-campfire", "starter-kit"])["artifacts"]],
                         [*loader, "collective", "healing-campfire", "starter-kit"])
        only_graves = crafty.world_content(manifest, "survival", ["graves"])
        self.assertEqual([artifact["name"] for artifact in only_graves["artifacts"]], [*loader, "graves", "polymer"])
        self.assertEqual([item["path"] for item in only_graves["managed_files"]], [GEYSER_CONFIG, "config/universal-graves/config.json"])
        # The adventure world runs NeoForge: its own loader's jars and Geyser configuration.
        bare = crafty.world_content(manifest, "adventure", [])
        self.assertEqual((bare["jar"], bare["artifacts"], bare["managed_files"]), ("server.jar", neoforge["artifacts"], neoforge["managed_files"]))
        self.assertEqual(bare["managed_files"][0]["path"], "config/Geyser-NeoForge/config.yml")
        self.assertEqual(bare["server_properties"]["gamemode"], "survival")
        # Only a mod the manifest lists for the world can be on there, and only a world it holds.
        for world, mods in (("adventure", ["ledger"]), ("adventure", ["graves"]), ("adventure", ["sleep", "essential-commands"]), ("family", None)):
            with self.subTest(world=world, mods=mods), self.assertRaises(crafty.CraftyError):
                crafty.world_content(manifest, world, mods)
        self.assertEqual(manifest, json.loads(MANIFEST.read_text()))  # the manifest itself is left as loaded

    def test_a_world_with_graves_and_claims_leaves_graves_out_of_the_claims(self):
        # Flan reads a list its file leaves out as empty, and without its own exception a claim locks a player out of
        # the grave they left in it.
        manifest = crafty.load_manifest(MANIFEST)
        worlds = [world["id"] for world in manifest["worlds"] if "graves" in world["mods"]]
        self.assertEqual(worlds, ["survival", "creative"])
        for world in worlds:
            files = crafty.world_content(manifest, world, ["flan", "graves"])["managed_files"]
            (claims,) = (json.loads(content.verified_managed_file_bytes(item)) for item in files if item["path"] == "config/flan/flan_config.json")
            for blocks in ("breakBlockBlacklist", "interactBlockBlacklist"):
                with self.subTest(world=world, blocks=blocks):
                    self.assertIn("universal_graves:grave", claims.get(blocks, []))

    def test_a_claim_cannot_grant_flight_or_effects(self):
        # Flan ships with these three forced off, and drops the limits its file leaves out.
        manifest = crafty.load_manifest(MANIFEST)
        for world in manifest["worlds"]:
            (flan,) = {"flan", "flan-neoforge"} & set(world["mods"])
            files = crafty.world_content(manifest, world["id"], [flan])["managed_files"]
            (claims,) = (json.loads(content.verified_managed_file_bytes(item)) for item in files if item["path"] == "config/flan/flan_config.json")
            for permission in ("flan:edit_potions", "flan:may_flight", "flan:no_hunger"):
                with self.subTest(world=world["id"], permission=permission):
                    self.assertIs(claims.get("globalDefaultPerms", {}).get("*", {}).get(permission), False)

    def refused(self, change, message):
        manifest = json.loads(MANIFEST.read_text())
        change(manifest)
        with tempfile.NamedTemporaryFile("w", suffix=".json") as handle:
            json.dump(manifest, handle)
            handle.flush()
            with self.assertRaisesRegex(crafty.CraftyError, message):
                crafty.load_manifest(Path(handle.name))

    def test_managed_file_outside_the_server_folder_is_refused(self):
        self.refused(lambda manifest: manifest["loaders"]["fabric"]["managed_files"][0].update(path="../../etc/cron.d/x"), "plain relative paths")
        self.refused(lambda manifest: manifest["mods"]["worldedit"]["managed_files"][0].update(path="/etc/cron.d/x"), "plain relative paths")

    def test_a_mod_needs_only_plain_libraries_that_run_on_its_loaders(self):
        message = "need only catalog mods"
        self.refused(lambda manifest: manifest["mods"]["sleep"].update(needs=["missing"]), message)
        self.refused(lambda manifest: manifest["mods"]["sleep"].update(needs="collective"), message)
        # Polymer is Fabric's alone, and Sleep runs on NeoForge too.
        self.refused(lambda manifest: manifest["mods"]["sleep"].update(needs=["polymer"]), message)
        self.refused(lambda manifest: manifest["mods"]["collective"].update(needs=["sleep"]), message)

    def test_a_mod_s_managed_file_must_match_its_checksum(self):
        self.refused(lambda manifest: manifest["mods"]["flan"]["managed_files"][0]["content"].update(extra={"default": True}),
                     "checksum mismatch")

    def test_an_artifact_name_that_is_not_a_plain_word_is_refused(self):
        self.refused(lambda manifest: manifest["loaders"]["fabric"]["artifacts"].append(
            dict(manifest["loaders"]["fabric"]["artifacts"][2], name="../../servers/x", path="mods/Extra.jar")), "plain unique name")

    def test_unpinned_image_is_refused(self):
        self.refused(lambda manifest: manifest["crafty"].update(image="registry.gitlab.com/crafty-controller/crafty-4:latest"),
                     "pin the Crafty image by digest")

    def test_an_earlier_schema_is_refused(self):
        self.refused(lambda manifest: manifest.update(schema_version=2), "schema 3")
        self.refused(lambda manifest: manifest.update(base=None, **manifest["base"]), "base content")
        self.refused(lambda manifest: manifest.pop("loaders"), "the loaders")

    def test_a_loader_must_hold_the_jar_it_launches_geyser_and_floodgate(self):
        for loader in ("fabric", "neoforge"):
            with self.subTest(loader=loader):
                self.refused(lambda manifest: manifest["loaders"][loader]["artifacts"].pop(2), "Geyser and Floodgate")
                self.refused(lambda manifest: manifest["loaders"][loader].update(jar="other.jar"), "the jar it launches")
                self.refused(lambda manifest: manifest["loaders"][loader].update(jar="mods/fabric-api.jar"), "the jar it launches")

    def test_every_loader_selects_the_same_bedrock_transport(self):
        def raknet(manifest):
            geyser = manifest["loaders"]["neoforge"]["managed_files"][0]
            geyser["content"] = content._approved_geyser(11)
            repin(geyser)
        self.refused(raknet, "the same Bedrock transport")

    def test_toml_sorts_tables_and_keys_and_checks_the_rendered_bytes(self):
        expected = b"[database]\nautoPurgeDays = 30\n[log_2]\nblocks = true\nlog-items = false\n"
        managed = {"format": "toml-v1", "sha256": hashlib.sha256(expected).hexdigest(),
                   "content": {"log_2": {"log-items": False, "blocks": True}, "database": {"autoPurgeDays": 30}}}
        self.assertEqual(content.verified_managed_file_bytes(managed), expected)
        managed["content"]["database"]["autoPurgeDays"] = -1
        with self.assertRaisesRegex(ValueError, "checksum mismatch"):
            content.verified_managed_file_bytes(managed)

    def test_toml_requires_nonempty_tables_with_simple_names_and_integer_or_boolean_values(self):
        for tables in ({}, [], {"log": {}}, {"log": [1]}, {"a.b": {"n": 1}}, {"log": {"bad key": 1}},
                       {"log": {"n": "1"}}, {"log": {"n": 1.5}}, {"log": {"n": None}}, {"log": {"n": {"x": 1}}},
                       {"": {"n": 1}}, {"log": {"": 1}}, {"log\n": {"n": 1}}, {"log": {"n\n": 1}},
                       {"log": {"n": 1 << 63}}, {"log": {"n": (-1 << 63) - 1}}):
            with self.subTest(tables=tables), self.assertRaisesRegex(ValueError, "cannot be written"):
                content.verified_managed_file_bytes({"format": "toml-v1", "content": tables})

    def test_a_properties_file_holds_simple_pairs(self):
        managed = {"format": "properties-v1", "content": {"use-in-creative": True, "max-radius": 64, "name": "a b"}}
        self.assertEqual(crafty._managed_file_bytes(managed), b"max-radius=64\nname=a b\nuse-in-creative=true\n")
        for content in ({"Key": 1}, {"key": "a\nb=c"}, {"key": "a=b"}):
            with self.subTest(content=content), self.assertRaises(ValueError):
                crafty._managed_file_bytes({"format": "properties-v1", "content": content})

    def test_a_mod_is_a_pinned_jar_in_mods_from_an_allowed_host(self):
        mod = lambda change: lambda manifest: manifest["mods"]["sleep"].update(change)  # noqa: E731
        self.refused(mod({"path": "sleep.jar"}), "a jar in mods/")
        self.refused(mod({"path": "mods/sleep/sleep.jar"}), "jar path")
        self.refused(mod({"path": "mods/Floodgate-Fabric.jar"}), "unique")
        self.refused(mod({"url": "https://mods.example.net/sleep.jar"}), "exact HTTPS URL")
        self.refused(mod({"url": "https://github.com/Gecolay/GSit/releases/latest/download/GSit.jar"}), "exact HTTPS URL")
        self.refused(mod({"sha256": "unchecked"}), "SHA-256")
        self.refused(lambda manifest: manifest["mods"].update({"One Sleep": manifest["mods"].pop("sleep")}), "plain unique name")
        self.refused(lambda manifest: manifest["mods"].update({"0sleep": manifest["mods"].pop("sleep")}), "an id of the kind a world has")
        self.refused(lambda manifest: manifest["mods"].update({"geyser-fabric": manifest["mods"].pop("sleep")}), "unique")
        # A mod names the loaders it runs on, and a world lists only mods for its own loader.
        self.refused(mod({"loaders": []}), "the loaders it runs on")
        self.refused(mod({"loaders": ["paper"]}), "the loaders it runs on")
        self.refused(lambda manifest: manifest["worlds"][2]["mods"].update(flan=True), "run on its loader")
        self.refused(lambda manifest: manifest["worlds"][2]["mods"].update(ledger=False), "run on its loader")
        self.refused(lambda manifest: manifest["worlds"][2].update(loader="paper"), "every world needs")

    def test_a_world_has_a_unique_id_its_own_properties_and_mods_from_the_catalog(self):
        world = lambda change: lambda manifest: manifest["worlds"][1].update(change)  # noqa: E731
        for change in ({"id": "survival"}, {"id": "Creative"}, {"id": "../creative"}, {"name": ""}, {"mods": {"multiverse": True}},
                       {"mods": {"worldedit": "on"}}, {"mods": ["worldedit"]}, {"server_properties": None}):
            with self.subTest(change=change):
                self.refused(world(change), "every world needs")
        # What every world shares stays the base's: the port Crafty publishes and who may join.
        for key in ("server-port", "online-mode", "white-list", "enforce-whitelist", "enable-rcon", "enable-query"):
            with self.subTest(key=key):
                self.refused(lambda manifest: manifest["worlds"][1]["server_properties"].update({key: False}), "every world needs")
        self.refused(lambda manifest: manifest.update(worlds=[]), "at least one world")

    def test_stage_import_writes_verified_files_and_refuses_reuse(self):
        manifest = crafty.world_content(crafty.load_manifest(MANIFEST), "survival")
        fetched = []

        def fetch(url, sha256, target):
            fetched.append(url)
            target.write_bytes(b"jar")

        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "family"
            crafty.stage_import(manifest, destination, fetch=fetch)
            self.assertEqual(len(fetched), len(manifest["artifacts"]))
            # Crafty 4.11 compares the first line exactly, so a trailing newline blocks every start.
            self.assertEqual((destination / "eula.txt").read_text(), "eula=true")
            properties = (destination / "server.properties").read_text()
            self.assertIn("white-list=true\n", properties)
            self.assertIn("level-name=survival\n", properties)
            self.assertTrue((destination / "config" / "Geyser-Fabric" / "config.yml").is_file())
            with self.assertRaises(crafty.CraftyError):
                crafty.stage_import(manifest, destination, fetch=fetch)

    def test_the_cli_stages_the_world_it_is_given_with_its_default_mods(self):
        arguments = ["stage-import", "--manifest", str(MANIFEST), "--destination", "/nonexistent/creative"]
        with unittest.mock.patch.object(crafty, "stage_import", return_value=Path("/nonexistent/creative")) as staged, \
                contextlib.redirect_stdout(io.StringIO()):
            code = crafty.main([*arguments, "--world", "creative"])
        self.assertEqual(code, 0)
        self.assertEqual(staged.call_args.args[0], crafty.world_content(crafty.load_manifest(MANIFEST), "creative"))
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            crafty.main(arguments)

    def test_failed_stage_import_leaves_nothing_behind(self):
        manifest = crafty.world_content(crafty.load_manifest(MANIFEST), "survival")

        def fetch(url, sha256, target):
            raise crafty.CraftyError("download failed")

        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "family"
            with self.assertRaises(crafty.CraftyError):
                crafty.stage_import(manifest, destination, fetch=fetch)
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_stage_import_archive_holds_the_server_files_at_its_root(self):
        manifest = crafty.world_content(crafty.load_manifest(MANIFEST), "survival")
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "family"
            archive = Path(directory) / "upload" / "family.zip"
            crafty.stage_import(manifest, destination, fetch=lambda url, sha256, target: target.write_bytes(b"jar"),
                                archive=archive)
            with zipfile.ZipFile(archive) as bundle:
                names = set(bundle.namelist())
            self.assertLessEqual({"fabric-server-launch.jar", "eula.txt", "server.properties", "config/Geyser-Fabric/config.yml"}, names)

    def test_stage_import_refuses_a_planted_archive_link(self):
        manifest = crafty.world_content(crafty.load_manifest(MANIFEST), "survival")
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "family.zip"
            archive.symlink_to(Path(directory) / "elsewhere")  # dangling, so exists() alone would miss it
            with self.assertRaises(crafty.CraftyError):
                crafty.stage_import(manifest, Path(directory) / "family", archive=archive,
                                    fetch=lambda url, sha256, target: target.write_bytes(b"jar"))
            self.assertFalse((Path(directory) / "elsewhere").exists())

    def test_stage_import_refuses_a_linked_archive_folder(self):
        manifest = crafty.world_content(crafty.load_manifest(MANIFEST), "survival")
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "elsewhere").mkdir()
            (Path(directory) / "upload").symlink_to(Path(directory) / "elsewhere")
            with self.assertRaises(crafty.CraftyError):
                crafty.stage_import(manifest, Path(directory) / "family", archive=Path(directory) / "upload" / "family.zip",
                                    fetch=lambda url, sha256, target: target.write_bytes(b"jar"))
            self.assertEqual(list((Path(directory) / "elsewhere").iterdir()), [])

    def test_import_server_creates_one_server_from_the_archive(self):
        with tempfile.TemporaryDirectory() as directory:
            api = FakeAPI()
            api.no_servers = True
            host = FakeHost(api)
            adapter = crafty.Adapter(config(Path(directory)), api, host, LAUNCHES)
            folder = Path(directory) / "crafty" / "servers" / SERVER_ID
            waits, sleep = [], host.sleep

            def unpack_later(seconds):  # Crafty unpacks in the background after the request returns
                waits.append(seconds)
                sleep(seconds)
                if len(waits) == 2:
                    folder.mkdir(parents=True)
                    (folder / "fabric-server-launch.jar").write_bytes(b"jar")

            host.sleep = unpack_later
            self.assertEqual(adapter.import_server("family", "family.zip", 5), {"instance": "family", "server_id": SERVER_ID})
            self.assertEqual(len(waits), 2)
            (body,) = api.created
            self.assertEqual(body["name"], "family")
            imported = body["minecraft_java_create_data"]["import_server_create_data"]
            self.assertEqual((imported["archive_name"], imported["jarfile"], imported["mem_max"], imported["server_properties_port"]),
                             ("family.zip", "fabric-server-launch.jar", 5, 25565))

    def test_import_server_fails_when_crafty_never_unpacks_the_archive(self):
        with tempfile.TemporaryDirectory() as directory:
            api = FakeAPI()
            api.no_servers = True
            adapter = crafty.Adapter(config(Path(directory)), api, FakeHost(api), LAUNCHES)
            with self.assertRaises(crafty.CraftyError):
                adapter.import_server("family", "family.zip", 5)

    def test_import_server_rerun_resumes_waiting_for_an_unfinished_import(self):
        with tempfile.TemporaryDirectory() as directory:
            api = FakeAPI()  # the server record exists, but its files are not unpacked yet
            host = FakeHost(api)
            adapter = crafty.Adapter(config(Path(directory)), api, host, LAUNCHES)
            folder = Path(directory) / "crafty" / "servers" / SERVER_ID
            sleep = host.sleep

            def unpack_later(seconds):
                sleep(seconds)
                folder.mkdir(parents=True, exist_ok=True)
                (folder / "fabric-server-launch.jar").write_bytes(b"jar")

            host.sleep = unpack_later
            self.assertEqual(adapter.import_server("family", "family.zip", 5), {"instance": "family", "server_id": SERVER_ID})
            self.assertEqual(api.created, [])

    def test_import_server_refuses_an_existing_server_or_a_path(self):
        with tempfile.TemporaryDirectory() as directory:
            api = FakeAPI()
            adapter = crafty.Adapter(config(Path(directory)), api, FakeHost(api), LAUNCHES)
            folder = Path(directory) / "crafty" / "servers" / SERVER_ID
            folder.mkdir(parents=True)
            (folder / "fabric-server-launch.jar").write_bytes(b"jar")
            with self.assertRaises(crafty.CraftyError):
                adapter.import_server("family", "family.zip", 5)
            api.no_servers = True
            with self.assertRaises(crafty.CraftyError):
                adapter.import_server("family", "../family.zip", 5)
            self.assertEqual(api.created, [])


class HostPortTests(unittest.TestCase):
    def answer(self, reply: bytes) -> bool:
        with socket.create_server(("127.0.0.1", 0)) as listener:
            def serve():
                connection, _ = listener.accept()
                with connection:
                    connection.recv(16)
                    connection.sendall(reply)
            thread = threading.Thread(target=serve)
            thread.start()
            try:
                return crafty.Host().port_open(listener.getsockname()[1])
            finally:
                thread.join()

    def test_a_server_that_answers_the_ping_is_open(self):
        self.assertTrue(self.answer(b"\xff\x00"))

    def test_a_proxy_that_accepts_and_closes_is_not_open(self):
        self.assertFalse(self.answer(b""))


if __name__ == "__main__":
    unittest.main()
