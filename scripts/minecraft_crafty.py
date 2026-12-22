#!/usr/bin/env python3
"""Host adapter between the operator lifecycle commands and Crafty Controller.

Installed as /usr/local/sbin/minecraft-instance, so the launcher and the idle-stop Lambda keep sending the
same `start`, `host-drain`, `host-status` and `allowlist` requests. Crafty remains the only process manager:
this adapter only asks Crafty's local API to start or stop the server or to run one console command, then
makes a cold archive of the stopped server directory and stores it in S3. Before each start it brings the
stopped server to the pinned content in server.json beside it
(docs/adr/0008-the-adapter-applies-the-pinned-server-content.md): the base every world shares, then the host's
own world and the mods that are on for it. The first start on a new or replaced host sets Crafty and the
server up first and brings back the world's newest archive.
In a Session Manager shell on the host, the operator also sends console lines with `console` and, on a
freshly installed Crafty, creates the adapter's API key with `setup-api-key`.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import errno
import fcntl
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from minecraft_content import (  # noqa: E402
    _managed_file_bytes, loader_bedrock_transport, manifest_bedrock_transport, verified_managed_file_bytes,
)

# The pinned server content the launcher installs beside the adapter, and the Compose file each start renders from it.
MANIFEST = Path(__file__).resolve().parent / "server.json"
COMPOSE = Path("/opt/minecraft-crafty/compose.yaml")
# What a world host's user data writes last, once Docker, the folders and minecraft-crafty.service are in place.
BOOTSTRAPPED = Path("/var/lib/minecraft/bootstrapped")
# NetherNet's WebRTC candidates carry the host's public address, which changes with every EC2 start.
ADVERTISE = re.compile(r" -DgeyserAdvertiseAddresses=\S*")
# What Paper keeps under a world's overworld and the game itself keeps in the world's data folder.
PAPER_WORLD_FILES = ("game_rules.dat", "scheduled_events.dat", "wandering_trader.dat", "weather.dat", "world_gen_settings.dat")
LAUNCHED = re.compile(r" -jar \S+")
INSTANCE_ID = re.compile(r"[a-z][a-z0-9-]{0,31}")
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
SHA256 = re.compile(r"[0-9a-f]{64}")
JAR_PATH = re.compile(r"(?:mods/)?[A-Za-z0-9._-]+\.jar")
JAVA_NAME = re.compile(r"[A-Za-z0-9_]{3,16}")
# A Crafty session or API token: it goes into an Authorization header, so one printable word.
TOKEN = re.compile(r"[\x21-\x7e]{16,4096}")
CONTAINER_SERVERS = "/crafty/servers/"
ARTIFACT_HOSTS = {"meta.fabricmc.net", "maven.neoforged.net", "download.geysermc.org", "github.com", "cdn.modrinth.com"}
# What every world takes from the base: the port Crafty publishes, and who may join and how the server is reached.
SHARED_PROPERTIES = {"server-port", "online-mode", "white-list", "enforce-whitelist", "enable-rcon", "enable-query"}
# The most memory a server Crafty creates may use, of an m7g.large host's 8 GiB.
MAX_MEMORY_GB = 5
STATE_DIR = "state"
ARCHIVE_FILE = r"[0-9]{8}T[0-9]{6}Z\.tar\.gz"
KEEP_ARCHIVES = 14
KEEP_WEEKS = 4
CRASH_CHECK_SECONDS = 30
POLL_SECONDS = 5
STORAGE_FIELDS = ("size_bytes", "available_bytes", "used_percent")
READING_PLAYERS = 512
READING_BODY_LIMIT = 200 * 1024
READING_ENTRIES = 4096
READING_FILE_LIMIT = 1024 * 1024
READING_BYTES = 16 * 1024 * 1024
READING_READ_SECONDS = 3
READING_UPLOAD_SECONDS = 4
SAFE_INTEGER = 2**53 - 1
# Creative's hand placements (ADR 0013).
PLACEMENT_WORLD = "creative"
PLACEMENT_FILE = "family-placements.json"
PLACEMENT_FILE_LIMIT = 128 * 1024
PLACEMENT_DATABASE_LIMIT = 512 * 1024 * 1024
PLACEMENT_SECONDS = 20
PLACEMENT_ID_LIMIT = 2**31 - 1
PLACEMENT_TABLES = {"ActionIdentifiers", "ObjectIdentifiers", "actions", "players", "sources", "sqlite_sequence", "worlds"}
# Not construction.
PLACEMENT_EXCLUDED = ("minecraft:air", "minecraft:cave_air", "minecraft:void_air", "minecraft:water", "minecraft:lava",
                      "minecraft:fire", "minecraft:soul_fire")
STATS_FILE = re.compile(r"([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.json", re.IGNORECASE)
DIAMOND_ORES = ("minecraft:diamond_ore", "minecraft:deepslate_diamond_ore")
# Vanilla logs and their stripped logs, not wood, hyphae or stems.
LOGS = tuple(f"minecraft:{stripped}{tree}_log" for stripped in ("", "stripped_")
             for tree in ("oak", "spruce", "birch", "jungle", "acacia", "dark_oak", "mangrove", "cherry", "pale_oak"))
PLAYER_FILE_LIMIT = 4096
ALLOWLIST_LIMIT = 1024 * 1024
PROPERTIES_LIMIT = 1024 * 1024
LOG_LIMIT = 1024 * 1024
# What the console action waits for and answers: the server log's next few seconds, at most this many bytes and lines.
CONSOLE_WAIT = 3
CONSOLE_LOG_LIMIT = 64 * 1024
CONSOLE_LOG_LINES = 200
# The game's console answers to `whitelist reload` and `whitelist list`, whole lines as logs/latest.log records
# them. Fabric writes the game's own line ("[12:00:00] [Server thread/INFO]: Reloaded the whitelist"); NeoForge
# puts the logger's name in a third bracket before the colon ("[11Nov2026 12:00:00.000] [Server thread/INFO]
# [net.minecraft.server.MinecraftServer/]: Reloaded the whitelist"). A logger's name after the colon is accepted
# too, but only a dotted Java name. Chat ("<Name> text") and /say ("[Name] text") put their sender after the
# colon and before the text, and no player name holds a dot after a letter, so a player cannot write either line.
LOG_LINE = r"\[[^\]]*\] \[[^\]]*\](?: \[[A-Za-z0-9_.$/]*\])?: (?:\[(?:[a-z][a-z0-9_]*\.)+[A-Za-z0-9_$]+\] )?"
RELOADED = re.compile(LOG_LINE + r"Reloaded the whitelist")
LISTED = re.compile(LOG_LINE + r"There are (?:no whitelisted players|\d+ whitelisted player\(s\): (.*))")


class CraftyError(Exception):
    """A request that must not be reported as success."""


class ReadingError(Exception):
    """Why a stop has no goal reading. The text is fixed and names no player, so it may be printed."""


def load_config(path: Path) -> dict:
    try:
        config = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise CraftyError("cannot read the Crafty operator configuration") from exc
    if not isinstance(config, dict) or config.get("schema_version") != 1 or config.get("runtime") != "crafty":
        raise CraftyError("operator configuration is not a schema 1 Crafty configuration")
    url = urllib.parse.urlsplit(config.get("crafty_url", ""))
    # The API is only ever reached on loopback, where Crafty's self-signed certificate is expected.
    if url.scheme != "https" or url.hostname != "127.0.0.1" or url.path not in ("", "/") or url.query:
        raise CraftyError("crafty_url must be the loopback HTTPS address")
    for key in ("token_file", "data_root"):
        if not isinstance(config.get(key), str) or not config[key].startswith("/"):
            raise CraftyError(f"{key} must be an absolute path")
    instances = config.get("instances")
    if (not isinstance(instances, dict) or not instances
            or any(not INSTANCE_ID.fullmatch(name) or not isinstance(value, dict)
                   or not isinstance(value.get("server_name"), str) or not value["server_name"]
                   or type(value.get("java_port")) is not int for name, value in instances.items())):
        raise CraftyError("instances must map instance IDs to a Crafty server name and Java port")
    backup = config.get("backup")
    if (not isinstance(backup, dict) or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", str(backup.get("bucket", "")))
            or not re.fullmatch(r"[a-z]{2}(?:-[a-z]+)+-[0-9]+", str(backup.get("region", "")))):
        raise CraftyError("backup requires an S3 bucket and region")
    timeouts = config.get("timeouts", {})
    if not isinstance(timeouts, dict) or any(type(value) is not int or not 10 <= value <= 3600 for value in timeouts.values()):
        raise CraftyError("timeouts must be whole seconds between 10 and 3600")
    return config


class CraftyAPI:
    def __init__(self, base_url: str, token: str | None):
        self.base_url = base_url.rstrip("/")
        # None until setup-api-key has logged in; a request without a token carries no Authorization header.
        self.token = token
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context))

    def request(self, method: str, path: str, body: dict | None = None, *, text: str | None = None) -> dict:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        data = b"" if method == "POST" else None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        elif text is not None:
            # Crafty's console endpoint takes the command line itself as the body.
            data = text.encode()
            headers["Content-Type"] = "text/plain; charset=utf-8"
        request = urllib.request.Request(self.base_url + path, method=method, data=data, headers=headers)
        try:
            with self.opener.open(request, timeout=30) as response:
                body = json.loads(response.read())
        except (OSError, ValueError, urllib.error.URLError) as exc:
            raise CraftyError(f"Crafty API {method} request failed") from exc
        if not isinstance(body, dict) or body.get("status") != "ok":
            raise CraftyError(f"Crafty API {method} request was refused")
        return body


class Host:
    """Everything that touches the machine, so tests can replace it."""

    monotonic = staticmethod(time.monotonic)
    sleep = staticmethod(time.sleep)

    def now(self) -> datetime.datetime:
        return datetime.datetime.now(datetime.timezone.utc)

    def port_open(self, port: int) -> bool:
        """Whether a Minecraft server answers on the port. Docker's port proxy accepts connections
        for a stopped server and then closes them, so a bare connect proves nothing."""
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=3) as connection:
                connection.sendall(b"\xfe\x01")  # legacy server-list ping; any server replies with a kick packet
                return connection.recv(1) != b""
        except OSError:
            return False

    def boot_id(self) -> str:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()

    def flush(self) -> None:
        """Write every file and folder change on the host's disks through to them."""
        os.sync()

    # The adapter's own mount namespace. A process in it, such as an operator's shell left in the server folder, is
    # not Crafty's game, which runs in Crafty's container.
    own_namespace = "/proc/self/ns/mnt"

    def works_in(self, folder: Path) -> bool:
        """Whether a process in another mount namespace, as Crafty's game in its container, has folder as its working
        directory, wherever the folder has moved since. Root sees the processes in Crafty's container too."""
        wanted, own = os.stat(folder, follow_symlinks=False), os.stat(self.own_namespace)
        with os.scandir("/proc") as entries:
            for entry in entries:
                if not entry.name.isdigit():
                    continue
                try:
                    namespace = os.stat(f"/proc/{entry.name}/ns/mnt")
                    if (namespace.st_dev, namespace.st_ino) == (own.st_dev, own.st_ino):
                        continue
                    cwd = os.stat(f"/proc/{entry.name}/cwd")
                except OSError:
                    continue  # exited meanwhile, a kernel thread, or one this user may not read
                if (cwd.st_dev, cwd.st_ino) == (wanted.st_dev, wanted.st_ino):
                    return True
        return False

    def storage(self, root: str) -> dict:
        stats = os.statvfs(root)
        size, free, available = stats.f_blocks * stats.f_frsize, stats.f_bfree * stats.f_frsize, stats.f_bavail * stats.f_frsize
        used = size - free
        percent = 0 if used + available == 0 else -(-used * 100 // (used + available))
        return {"size_bytes": size, "available_bytes": available, "used_percent": min(100, percent)}

    def aws(self, region: str, *arguments: str) -> dict:
        command = ["aws", "--region", region, "--output", "json", "--no-cli-pager", *arguments]
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=600, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CraftyError(f"AWS {arguments[1]} could not run") from exc
        if result.returncode:
            raise CraftyError(f"AWS {arguments[1]} failed")
        return json.loads(result.stdout) if result.stdout.strip() else {}

    def upload(self, region: str, bucket: str, key: str, expected_size: int, write) -> None:
        """Stream an object to S3. `aws s3 cp -` uses multipart upload, so archives may exceed 5 GB."""
        command = ["aws", "--region", region, "--no-cli-pager", "s3", "cp", "-", f"s3://{bucket}/{key}",
                   "--only-show-errors", "--expected-size", str(expected_size)]
        try:
            process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as exc:
            raise CraftyError("AWS upload could not run") from exc
        try:
            write(process.stdin)
            process.stdin.close()
            code = process.wait(timeout=1800)
        except BaseException:
            process.kill()
            process.wait()
            raise
        if code:
            raise CraftyError("AWS upload failed")

    def store_reading(self, region: str, bucket: str, key: str, body: Path | None) -> None:
        """Write an immutable reading or an empty, repeatable confirmation when its archive is pruned."""
        command = ["aws", "--region", region, "--output", "json", "--no-cli-pager", "--cli-connect-timeout", "2",
                   "--cli-read-timeout", str(READING_UPLOAD_SECONDS), "s3api", "put-object", "--bucket", bucket, "--key", key]
        if body is not None:
            command.extend(["--body", str(body), "--content-type", "application/json", "--if-none-match", "*"])
        try:
            result = subprocess.run(command, capture_output=True, timeout=READING_UPLOAD_SECONDS, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CraftyError("AWS put-object could not finish") from exc
        if result.returncode:
            raise CraftyError("AWS put-object failed")

    # How long a download may take, read included. With Crafty's 5 minutes to come up, a restore still answers
    # inside the launcher's 30-minute command limit with its own reason.
    download_seconds = 1200

    def download(self, region: str, bucket: str, key: str, read) -> None:
        """Stream an object from S3 into `read`, so a restore needs no second copy on the data disk."""
        command = ["aws", "--region", region, "--no-cli-pager", "s3", "cp", f"s3://{bucket}/{key}", "-", "--only-show-errors"]
        try:
            process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError as exc:
            raise CraftyError("AWS download could not run") from exc
        expired = threading.Event()

        def expire() -> None:
            # A download that stalls with its stream open would block the read forever; ending it ends the read.
            expired.set()
            process.kill()

        timer = threading.Timer(self.download_seconds, expire)
        timer.daemon = True
        timer.start()
        try:
            read(process.stdout)
            process.stdout.close()
            code = process.wait()
        except BaseException as exc:
            process.kill()  # before its stream closes, so aws cannot fail on a broken pipe and look like the cause
            code = process.wait()
            process.stdout.close()
            if expired.is_set():
                raise CraftyError("AWS download did not finish") from None  # still one JSON answer, never a traceback
            if code > 0 and isinstance(exc, Exception):
                # aws failed on its own and cut the stream short, so the archive is not why the read failed. The
                # kill alone leaves a negative code.
                raise CraftyError("AWS download failed") from None
            raise
        finally:
            timer.cancel()
        if expired.is_set():
            raise CraftyError("AWS download did not finish")
        if code:
            raise CraftyError("AWS download failed")

    compose = COMPOSE
    bootstrapped = BOOTSTRAPPED

    def read_compose(self) -> bytes | None:
        try:
            return self.compose.read_bytes()
        except FileNotFoundError:
            return None

    def write_compose(self, content: bytes) -> None:
        write_durably(self.compose, content, mode=0o644)

    def compose_up(self) -> None:
        """Have Docker bring Crafty's container in line with the Compose file and wait until it is up."""
        self._run(["docker", "compose", "-f", str(self.compose), "up", "--detach", "--wait"], "docker compose did not bring Crafty up")

    def start_service(self) -> None:
        """Start minecraft-crafty.service, which brings Crafty up from the Compose file and drains before the host
        shuts down. On a new host nothing has started it yet; started already, this changes nothing."""
        self._run(["systemctl", "start", "minecraft-crafty.service"], "minecraft-crafty.service did not start")

    def _run(self, command: list, failure: str) -> None:
        # The command's own output goes to standard error, so standard output stays the adapter's JSON answer.
        try:
            result = subprocess.run(command, stdout=sys.stderr, timeout=600, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CraftyError(failure) from exc
        if result.returncode:
            raise CraftyError(failure)

    def public_ipv4(self) -> str:
        """The host's current public IPv4 from IMDSv2: never through a proxy, and a redirect is refused."""
        endpoint = "http://169.254.169.254/latest"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _RefuseRedirects())
        try:
            request = urllib.request.Request(endpoint + "/api/token", method="PUT",
                                             headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"})
            with opener.open(request, timeout=5) as reply:
                token = reply.read(4097).decode("ascii")
            if not re.fullmatch(r"[\x21-\x7e]{1,4096}", token):
                raise ValueError("invalid metadata token")
            request = urllib.request.Request(endpoint + "/meta-data/public-ipv4", headers={"X-aws-ec2-metadata-token": token})
            with opener.open(request, timeout=5) as reply:
                address = ipaddress.IPv4Address(reply.read(65).decode("ascii").strip())
            if not address.is_global or address.is_multicast:
                raise ValueError("invalid public IPv4")
            return str(address)
        except (OSError, http.client.HTTPException, UnicodeError, ValueError) as exc:
            raise CraftyError("cannot read the host's public IPv4 for NetherNet; retry once host networking is ready") from exc

    def fetch(self, url: str, sha256: str, target: Path) -> None:
        try:
            download(url, sha256, target)
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise CraftyError(f"cannot download {target.name}; retry the start") from exc

    @contextlib.contextmanager
    def lock(self, path: Path):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "w") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise CraftyError("another lifecycle command is running; retry when it finishes") from exc
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *arguments, **keywords):
        return None


class _Counted:
    """Write-through sink that measures and hashes the archive as it streams to S3."""

    def __init__(self, sink):
        self.sink, self.size, self.digest = sink, 0, hashlib.sha256()

    def write(self, data: bytes) -> int:
        self.sink.write(data)
        self.size += len(data)
        self.digest.update(data)
        return len(data)


class _CountedReader:
    """Read-through source that hashes an archive as it streams from S3."""

    def __init__(self, source):
        self.source, self.digest = source, hashlib.sha256()

    def read(self, size: int = -1) -> bytes:
        data = self.source.read(size)
        self.digest.update(data)
        return data


def archive_name(instance: str, key: str) -> str:
    prefix = f"instances/{instance}/crafty/"
    match = re.fullmatch(re.escape(prefix) + rf"((?:keep/)?{ARCHIVE_FILE})", key) if isinstance(key, str) else None
    if not match:
        raise CraftyError("expected the key of one of this instance's archives")
    return match[1]


def fingerprint(source: Path) -> list:
    """Entry count, total size and newest change of a stopped server folder. Any session Crafty
    runs rewrites logs and world files, and the change time cannot be set back with utime."""
    count, size, newest = 0, 0, 0
    for folder, names, files in os.walk(source):
        for name in (".", *names, *files):
            entry = os.lstat(os.path.join(folder, name))
            count, size = count + 1, size + entry.st_size
            newest = max(newest, entry.st_mtime_ns, entry.st_ctime_ns)
    return [count, size, newest]


def restored_member(member: tarfile.TarInfo, path: str) -> tarfile.TarInfo:
    """tarfile's "tar" filter keeps a member's owner and mode, but it lets device files, FIFOs and links that point
    out of the folder through. The "data" filter refuses those, so a member must pass both; a refusal is a TarError."""
    tarfile.data_filter(member, path)
    return tarfile.tar_filter(member, path)


def read_regular(path: Path, limit: int) -> bytes | None:
    """The bytes of path when it is a regular file, never a link, of at most limit bytes; otherwise None."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            if stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                data = stream.read(limit + 1)
                return data if len(data) <= limit else None
    except OSError:
        pass
    return None


def first_login(creds: Path) -> bytes:
    """The first admin login a fresh Crafty wrote to creds, as written: a regular file, never a link, holding a
    username and a password."""
    data = read_regular(creds, PLAYER_FILE_LIMIT)
    try:
        login = json.loads(data) if data is not None else None
    except ValueError:
        login = None
    if not isinstance(login, dict) or not all(isinstance(login.get(name), str) and login[name] for name in ("username", "password")):
        raise CraftyError(f"{creds} does not hold Crafty's first admin login; run setup-api-key only on a freshly installed Crafty")
    return data


class Adapter:
    def __init__(self, config: dict, api, host=None, manifest: dict | None = None):
        self.config = config
        self.api = api
        self.host = host or Host()
        self.root = Path(config["data_root"])
        self.timeouts = {"start": 300, "stop": 300, **config.get("timeouts", {})}
        # The pinned content of this host's world (world_content), which a start applies first; without it a start
        # leaves the content as it is.
        self.manifest = manifest

    # Crafty lookups -------------------------------------------------------------------------

    def created(self, instance: str) -> bool:
        """Whether Crafty has a server of the instance's name, imported or still importing."""
        name = self.config["instances"][instance]["server_name"]
        servers = self.api.request("GET", "/api/v2/servers").get("data")
        return any(isinstance(server, dict) and server.get("server_name") == name for server in servers or [])

    def server(self, instance: str) -> dict:
        name = self.config["instances"][instance]["server_name"]
        servers = self.api.request("GET", "/api/v2/servers").get("data")
        matches = [server for server in servers or [] if isinstance(server, dict) and server.get("server_name") == name]
        if len(matches) != 1 or not UUID.fullmatch(str(matches[0].get("server_id", ""))):
            raise CraftyError(f"Crafty must have exactly one server named {name}")
        return matches[0]

    def server_dir(self, server: dict) -> Path:
        path = server.get("path")
        servers = self.root / "crafty" / "servers"
        name = path[len(CONTAINER_SERVERS):] if isinstance(path, str) and path.startswith(CONTAINER_SERVERS) else ""
        # Exactly one plain folder name under the servers folder, never an absolute or nested path.
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name.rstrip("/")):
            raise CraftyError("Crafty reported an unexpected server path")
        return servers / name.rstrip("/")

    def running(self, server: dict) -> bool:
        data = self.api.request("GET", f"/api/v2/servers/{server['server_id']}/stats").get("data")
        if not isinstance(data, dict) or not isinstance(data.get("running"), bool):
            raise CraftyError("Crafty returned invalid server stats")
        return data["running"]

    def action(self, server: dict, action: str) -> None:
        self.api.request("POST", f"/api/v2/servers/{server['server_id']}/action/{action}")

    def import_server(self, instance: str, archive_name: str, max_memory_gb: int) -> dict:
        """Create the Crafty server from an archive in Crafty's import/upload folder (Crafty 4.11 imports only archives)."""
        settings = self.config["instances"][instance]
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\.zip", archive_name):
            raise CraftyError("archive name must be a plain .zip file name in Crafty's import/upload folder")
        if type(max_memory_gb) is not int or not 1 <= max_memory_gb <= 64:
            raise CraftyError("maximum memory must be a whole number of GB from 1 through 64")
        if self.created(instance):
            # A rerun after a slow import resumes the wait; a finished server is never imported twice.
            server = self.server(instance)
            if (self.server_dir(server) / self.manifest["jar"]).is_file() and not self._importing(server):
                raise CraftyError(f"Crafty already has a server named {settings['server_name']}")
            return self._await_import(instance, server)
        # Crafty 4.11.0 leaves crash detection off on import, so even the first start must check it.
        created = self.api.request("POST", "/api/v2/servers", {
            "name": settings["server_name"], "roles": [], "monitoring_type": "minecraft_java",
            "minecraft_java_monitoring_data": {"host": "127.0.0.1", "port": settings["java_port"]},
            "create_type": "minecraft_java", "crash_detection": True,
            "minecraft_java_create_data": {"create_type": "import_server", "import_server_create_data": {
                "archive_name": archive_name, "archive_internal_path": "", "jarfile": self.manifest["jar"],
                "mem_min": 1, "mem_max": max_memory_gb, "server_properties_port": settings["java_port"]}},
        }).get("data")
        server_id = created.get("new_server_id") if isinstance(created, dict) else None
        if not UUID.fullmatch(str(server_id)):
            raise CraftyError("Crafty did not report the new server")
        return self._await_import(instance, self.server(instance))

    def _importing(self, server: dict) -> bool:
        stats = self.api.request("GET", f"/api/v2/servers/{server['server_id']}/stats").get("data")
        return not isinstance(stats, dict) or bool(stats.get("importing"))

    def _await_import(self, instance: str, server: dict) -> dict:
        # Crafty unpacks the archive in a background thread after the request returns. The archive
        # must stay in place until then, so wait until Crafty clears its importing flag and the jar is there.
        jar = self.server_dir(server) / self.manifest["jar"]
        self.wait(lambda: not self._importing(server) and jar.is_file(), self.timeouts["start"],
                  "Crafty has not finished unpacking the archive; start the world again to keep waiting, "
                  "or delete the server in Crafty if its import log shows a failure")
        return {"instance": instance, "server_id": server["server_id"]}

    def setup_api_key(self) -> dict:
        """Create the lifecycle API key on a freshly installed Crafty with the first admin login it wrote, store the
        key's token for this adapter, and move that login out of Crafty's config folder. Neither is ever printed.
        Run again after it was cut off once the token was stored, it finishes moving the login."""
        token_file = Path(self.config["token_file"])
        admin_file = token_file.parent / "crafty-admin.json"
        creds = self.root / "crafty" / "config" / "default-creds.txt"
        if os.path.lexists(token_file):
            if not os.path.lexists(creds):
                raise CraftyError("the API key is already set up")
            # The token is stored but the login still sits where Crafty's container reads it. Only a token this
            # Crafty accepts proves the setup got that far: an empty one, a link, or one a lost data disk's Crafty
            # issued leaves this Crafty's only login where it is.
            stored = read_regular(token_file, 4096)
            token = stored.decode("ascii", "replace").strip() if stored is not None else ""
            self.api.token = token
            if not (TOKEN.fullmatch(token) and self.api_ready()):
                raise CraftyError(f"Crafty does not accept the key in {token_file}; once Crafty has started, run "
                                  "setup-api-key again, and if it still refuses, remove that file first")
            self.move_first_login(creds, admin_file, first_login(creds))
            return {"token_file": str(token_file), "admin_file": str(admin_file)}
        if os.path.lexists(admin_file):
            raise CraftyError(f"{admin_file} holds an earlier Crafty login; move it away, then run setup-api-key again")
        data = first_login(creds)
        login = json.loads(data)
        try:
            session = self.api.request("POST", "/api/v2/auth/login", {name: login[name] for name in ("username", "password")})
        except CraftyError:
            raise CraftyError("Crafty did not accept its first admin login; once Crafty has started, run setup-api-key again") from None
        session = session.get("data")
        user, started = (session.get("user_id"), session.get("token")) if isinstance(session, dict) else (None, None)
        if not (isinstance(user, str) and re.fullmatch(r"[0-9]{1,18}", user)
                and isinstance(started, str) and TOKEN.fullmatch(started)):
            raise CraftyError("Crafty's login answer holds no session")
        self.api.token = started
        # Crafty's handler needs all four fields; full access makes the masks moot.
        created = self.api.request("PATCH", f"/api/v2/users/{user}/key", {
            "name": "lifecycle", "full_access": True, "server_permissions_mask": "00000000", "crafty_permissions_mask": "000"}).get("data")
        key = created.get("id") if isinstance(created, dict) else None
        if type(key) not in (int, str) or not re.fullmatch(r"[0-9]{1,18}", str(key)):
            raise CraftyError("Crafty did not report the new API key")
        token = self.api.request("GET", f"/api/v2/users/{user}/key/{key}").get("data")
        if not isinstance(token, str) or not TOKEN.fullmatch(token):
            raise CraftyError("Crafty did not return the new API key's token")
        self.api.token = token
        if not self.api_ready():
            raise CraftyError("Crafty did not accept the new API key")
        try:
            write_private(token_file, token.encode())
        except FileExistsError:
            raise CraftyError("the API key is already set up") from None
        self.move_first_login(creds, admin_file, data)
        return {"key": "lifecycle", "token_file": str(token_file), "admin_file": str(admin_file)}

    @staticmethod
    def move_first_login(creds: Path, admin_file: Path, data: bytes) -> None:
        """Root keeps the admin password for a hands-on emergency, outside the folder Crafty's container shares."""
        try:
            write_private(admin_file, data)
        except FileExistsError:
            # A run cut off after storing this same login has only the removal below left to do, once that copy is on
            # disk: a run killed before its fsync can leave it written only in memory.
            if read_regular(admin_file, PLAYER_FILE_LIMIT) != data:
                raise CraftyError(f"{admin_file} is not a plain copy of the login in {creds.name}; move it away, then run "
                                  "setup-api-key again") from None
            descriptor = os.open(admin_file, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            sync_folder(admin_file.parent)
        creds.unlink()
        sync_folder(creds.parent)

    # Recorded backup state ------------------------------------------------------------------

    def state_path(self, instance: str) -> Path:
        return self.root / "crafty" / STATE_DIR / f"{instance}.json"

    def backup_state(self, instance: str) -> str:
        try:
            state = json.loads(self.state_path(instance).read_text())
        except FileNotFoundError:
            return "not-required"  # no adapter start, stop or restore has recorded anything on this disk
        except (OSError, ValueError):
            return "failed"
        value = state.get("backup") if isinstance(state, dict) else None
        return value if value in ("pending", "complete", "failed") else "failed"

    def record(self, instance: str, **fields) -> None:
        write_durably(self.state_path(instance), fields)

    def provisioned(self, instance: str) -> Path:
        """The marker a start writes last when it has set this host's server up (provision). Until it is there no
        game has run here, so the host holds nothing to archive."""
        return self.root / "crafty" / STATE_DIR / f"{instance}-provisioned"

    # Drain barrier: once a drain starts, no session may start again until the host reboots,
    # so a caller that drained can stop EC2 without racing a new start.

    def draining(self, *, if_unreadable: bool = True) -> bool:
        try:
            state = json.loads((self.root / "crafty" / STATE_DIR / "host-drain.json").read_text())
        except FileNotFoundError:
            return False
        except (OSError, ValueError):
            return if_unreadable
        return state.get("boot_id") == self.host.boot_id() if isinstance(state, dict) else if_unreadable

    def lifecycle(self):
        return self.host.lock(self.root / "crafty" / STATE_DIR / "lifecycle.lock")

    # Lifecycle ------------------------------------------------------------------------------

    def wait(self, predicate, seconds: int, failure: str) -> None:
        deadline = self.host.monotonic() + seconds
        while not predicate():
            if self.host.monotonic() >= deadline:
                raise CraftyError(failure)
            self.host.sleep(POLL_SECONDS)

    def status(self, instance: str) -> dict:
        if not self.provisioned(instance).exists():
            # A host no start has finished setting up answers without Crafty, which may not be up or hold a server yet.
            return {"instance": instance, "application": "stopped", "backup": "not-required", "ready": False}
        server = self.server(instance)
        port = self.config["instances"][instance]["java_port"]
        running = self.running(server)
        return {"instance": instance, "application": "running" if running else "stopped",
                "backup": "pending" if running else self.backup_state(instance),
                "ready": running and self.host.port_open(port)}

    def api_ready(self) -> bool:
        try:
            self.api.request("GET", "/api/v2/servers")
            return True
        except CraftyError:
            return False

    def listed(self, instance: str) -> bool:
        try:
            self.running(self.server(instance))
            return True
        except CraftyError:
            return False

    def start(self, instance: str, allowlist: list | None = None, operators: list | None = None) -> dict:
        with self.lifecycle():
            if self.draining():
                raise CraftyError("host is draining; finish stopping the host before starting another session")
            if self.manifest is not None and not self.provisioned(instance).exists():
                self.provision(instance)
            return self._start(instance, allowlist, operators)

    def provision(self, instance: str) -> None:
        """Set Crafty and the server up on a new or replaced host, by the steps docs/operations/crafty.md once gave
        for doing it by hand, and bring back the world's newest archive when S3 holds one. Every step first checks
        whether an earlier start did it, so a start that ran out of time is carried on by the next. The marker
        goes last: until then no game starts here and a drain archives nothing."""
        # The first start may arrive while the host's user data is still installing Docker and the service.
        self.wait(self.host.bootstrapped.exists, 600, "the host's setup did not finish")
        compose = render_compose(self.manifest, self.root / "crafty")
        if self.host.read_compose() != compose:
            self.host.write_compose(compose)
        self.host.start_service()
        token_file, creds = Path(self.config["token_file"]), self.root / "crafty" / "config" / "default-creds.txt"

        def keyed() -> bool:
            try:
                self.setup_api_key()
            except CraftyError:
                # Crafty is still starting and has not written or does not yet accept its first login, or an
                # earlier start made the key already.
                return os.path.lexists(token_file) and not os.path.lexists(creds)
            return True

        self.wait(keyed, self.timeouts["start"], "Crafty's API key could not be set up; check minecraft-crafty.service")
        self.wait(self.api_ready, self.timeouts["start"], "Crafty's API did not come up; check minecraft-crafty.service")
        staged = self.root / "crafty" / "import" / instance
        archive = staged.parent / "upload" / f"{instance}.zip"

        def clear() -> None:
            shutil.rmtree(staged, ignore_errors=True)
            archive.unlink(missing_ok=True)

        if self.created(instance):
            self._await_import(instance, self.server(instance))
        else:
            clear()  # what a start cut off before Crafty took them left
            stage_import(self.manifest, staged, fetch=self.host.fetch, archive=archive)
            self.import_server(instance, archive.name, MAX_MEMORY_GB)
        clear()
        present, keys = self.stored(self.config["backup"], f"instances/{instance}/crafty/")
        verified = [key for key in keys if f"{key}.sha256" in present]
        if not verified and present:
            raise CraftyError("S3 holds objects for this world but no archive with its SHA-256; a fresh world is not started over them")
        if verified:
            # The folder set aside is the server just created, or what an earlier start restored from S3: nobody
            # has played in it, because no game starts before the marker.
            replaced = self._restore(instance, verified[-1])["replaced"]
            if replaced:
                shutil.rmtree(replaced, ignore_errors=True)
        write_durably(self.provisioned(instance), {"restored": verified[-1] if verified else None})

    def _start(self, instance: str, allowlist: list | None = None, operators: list | None = None) -> dict:
        # Right after an EC2 start, Crafty's container may still be booting.
        self.wait(self.api_ready, self.timeouts["start"], "Crafty's API did not come up; check minecraft-crafty.service")
        server = self.server(instance)
        port = self.config["instances"][instance]["java_port"]
        kept = None
        changed_properties = []
        if not self.running(server):
            server, kept = self.prepare_server(instance, server)
            if self.manifest is not None:
                changed_properties = self.apply_properties(instance, server)
            if allowlist is not None:
                self.apply_allowlist(server, allowlist)
            if operators is not None:
                self.apply_operators(server, operators)
            # Mark the session first, so a crash before the next drain can never look backed up.
            self.record(instance, backup="pending", boot_id=self.host.boot_id())
            self.action(server, "start_server")
        self.wait(lambda: self.running(server) and self.host.port_open(port), self.timeouts["start"],
                  "the server did not become ready; inspect its Crafty console")
        result = {**self.status(instance), "storage": self.host.storage(str(self.root))}
        if kept:
            result["kept_archive"] = kept
        if changed_properties:
            result["changed_properties"] = changed_properties
        return result

    def stop(self, instance: str) -> dict:
        with self.lifecycle():
            return self._stop(instance)

    def stopped(self, instance: str, server: dict) -> bool:
        # Crafty's stats can lag a restart. The game works in its folder before it answers on the Java port.
        folder = self.server_dir(server)
        port = self.config["instances"][instance]["java_port"]
        return not (self.running(server) or self.host.port_open(port) or (folder.exists() and self.host.works_in(folder)))

    def _stop(self, instance: str, *, repeat_drain: bool = False) -> dict:
        if not self.provisioned(instance).exists():
            # Nothing to archive, and a server created but not yet restored must never become the newest archive.
            return {"instance": instance, "application": "stopped", "backup": "not-required"}
        server = self.server(instance)
        was_running = self.running(server)
        if was_running:
            self.action(server, "stop_server")
        self.wait(lambda: self.stopped(instance, server), self.timeouts["stop"],
                  "the server did not stop; inspect its Crafty console")
        # Crafty removes the watcher on a normal stop only while detection is enabled. If the game crashed
        # first, the pending watcher checks the setting again before it restarts the game.
        self.apply_server_settings(server, crash_detection=False)
        # EC2 shutdown repeats the operator's drain. Only an unchanged folder rules out play from Crafty's UI.
        reuse = repeat_drain and not was_running and self.unchanged_backup(instance) is not None
        if not self.stopped(instance, server):
            raise CraftyError("the server restarted during the stop; repeat the stop")
        result = {"instance": instance, "application": "stopped", "backup": "complete"}
        if reuse:
            return result
        try:
            source = self.server_dir(server)
            # Before the fingerprint, so the archive holds the checkpoint.
            placements = self.keep_placements(instance, server)
            before = fingerprint(source) if source.is_dir() and not source.is_symlink() else None
            # Crafty's own UI can start the server while the archive uploads. That archive may be
            # inconsistent and the session must not be cut off, so the stop fails and is repeated.
            # The check runs before the upload gets its checksum, so it never becomes a recovery point.
            stored = self.archive(instance, server,
                                  settled=lambda: fingerprint(source) == before and self.stopped(instance, server))
        except Exception:
            self.record(instance, backup="failed", boot_id=self.host.boot_id())
            raise
        self.record(instance, backup="complete", **stored, boot_id=self.host.boot_id(), fingerprint=before)
        self.record_reading(instance, server, stored["key"], placements)
        return result

    def unchanged_backup(self, instance: str) -> dict | None:
        """The completed stop or restore whose archive still matches the stopped folder."""
        try:
            state = json.loads(self.state_path(instance).read_text())
            if not isinstance(state, dict) or state.get("backup") != "complete":
                return None
            return state if state.get("fingerprint") == fingerprint(self.server_dir(self.server(instance))) else None
        except (OSError, ValueError, CraftyError):
            return None

    def restore(self, instance: str, key: str) -> dict:
        """Replace the stopped server folder with a verified archive from S3. The folder it replaces is kept
        under crafty/staging: until the next restore when its world is in S3, otherwise until the operator
        deletes it."""
        with self.lifecycle():
            # A host that has not finished its first start has no server to restore into, and that start would
            # then restore the newest archive over this one.
            if not self.provisioned(instance).exists():
                raise CraftyError("start the world once before restoring an archive into it")
            return self._restore(instance, key)

    def _restore(self, instance: str, key: str) -> dict:
        name = archive_name(instance, key)
        if self.draining():
            raise CraftyError("host is draining; finish stopping the host before restoring")
        # The launcher restores right after an EC2 start, while Crafty's container may still be booting.
        self.wait(self.api_ready, self.timeouts["start"], "Crafty's API did not come up; check minecraft-crafty.service")
        server = self.server(instance)
        if not self.stopped(instance, server):
            raise CraftyError("stop the server before restoring it")
        self.apply_server_settings(server, crash_detection=False)
        if not self.stopped(instance, server):
            raise CraftyError("the server was started during the restore; stop it and restore again")
        target, backup = self.server_dir(server), self.config["backup"]
        staging = self.root / "crafty" / "staging"
        staging.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Each is another copy of a world on the data disk: work folders of restores cut off before their
        # cleanup (mkdtemp's eight-character names), and the folders earlier restores replaced whose worlds
        # were in S3. Only plain folders go. An unarchived-* folder, and a replaced-* folder an adapter before
        # this one left without checking its world, stay until the operator deletes them.
        leftover = re.compile(rf"archived-{re.escape(instance)}-[0-9]{{8}}T[0-9]{{6}}Z|restore-[a-z0-9_]{{8}}")
        with os.scandir(staging) as entries:
            stale = [entry.path for entry in entries if leftover.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False)]
        for path in stale:
            shutil.rmtree(path, ignore_errors=True)
        work = Path(tempfile.mkdtemp(dir=staging, prefix="restore-"))
        try:
            expected = self.archive_checksum(backup, key, work / "checksum", legacy=not name.startswith("keep/"))
            counted = {}

            def read(source) -> None:
                counted["source"] = _CountedReader(source)
                # The archive is this adapter's own, so its owners and modes are kept (restored_member).
                with tarfile.open(fileobj=counted["source"], mode="r|gz") as bundle:
                    bundle.extractall(work / "files", filter=restored_member, numeric_owner=True)
                while counted["source"].read(1024 * 1024):
                    pass

            try:
                self.host.download(backup["region"], backup["bucket"], key, read)
            except (tarfile.TarError, EOFError) as exc:
                raise CraftyError("the archive could not be unpacked") from exc
            except OSError as exc:
                if exc.errno != errno.ENOSPC:
                    raise
                raise CraftyError("the data disk filled up while unpacking the archive; grow the disk, then restore again") from exc
            digest = counted["source"].digest.hexdigest()
            restored = work / "files" / instance
            if digest != expected or not restored.is_dir() or restored.is_symlink():
                raise CraftyError("the archive does not match its recorded SHA-256")
            # The world in place is in S3 only when the last archive stored it unchanged, checked now, after the
            # download, since Crafty's UI may have run it meanwhile. Only then may a later restore remove the
            # folder this one replaces. Missing state proves nothing: a session run from Crafty's own UI before
            # the adapter's first start leaves none.
            archived = self.unchanged_backup(instance) is not None
            # Crafty's own UI could have started the server while the archive unpacked, or while the check above
            # read the world, so this is the last look before the swap. Crafty reports a start only once it has
            # sampled the game's CPU for half a second, so the host is asked too: a game works in its folder.
            if not self.stopped(instance, server):
                raise CraftyError("the server was started during the restore; stop it and restore again")
            replaced = None
            if target.exists():
                kept = "archived" if archived else "unarchived"
                replaced = staging / f"{kept}-{instance}-{self.host.now().strftime('%Y%m%dT%H%M%SZ')}"
                target.rename(replaced)
            try:
                restored.rename(target)
            except BaseException:
                if replaced is not None:
                    replaced.rename(target)  # never leave the server without a folder
                raise
            # Crafty has no lock this adapter can hold, so a start from its UI in the instant between that look
            # and the swap is caught here instead: its game works in the folder just moved aside, which may then
            # hold the only copy of its play. No later restore may remove that folder, and the restore fails for
            # the operator. A look that cannot be answered counts as such a start. The message fits the
            # launcher's 200 bytes with the longest instance name.
            if replaced is not None:
                try:
                    started = self.host.works_in(replaced) or not self.stopped(instance, server)
                except (CraftyError, OSError):
                    started = True
                if started:
                    if kept == "archived":
                        replaced = replaced.rename(replaced.with_name("un" + replaced.name))
                    raise CraftyError(f"the server started as the restore swapped folders; kept staging/{replaced.name}; "
                                      "stop it, check which world it played, restore again")
            # The unpacked files and both renames reach the disk before the record says the archive is in place,
            # so a power loss never leaves a record of a restore whose world the next boot does not have.
            self.host.flush()
            self.record(instance, backup="complete", key=key, sha256=digest, boot_id=self.host.boot_id(),
                        fingerprint=fingerprint(target))
        finally:
            shutil.rmtree(work, ignore_errors=True)
        return {"instance": instance, "restored": key, "replaced": str(replaced) if replaced else None}

    def archive_checksum(self, backup: dict, key: str, scratch: Path, *, legacy: bool = False) -> str:
        """The archive's recorded SHA-256: the `.sha256` object beside it, or the object metadata
        that ordinary archives stored before 2026-10-11 carry."""
        try:
            self.host.aws(backup["region"], "s3api", "get-object", "--bucket", backup["bucket"], "--key", f"{key}.sha256", str(scratch))
            value = scratch.read_text().split()[0]
        except UnicodeError as exc:
            raise CraftyError("the archive has no recorded SHA-256") from exc
        except (CraftyError, OSError, IndexError) as exc:
            if not legacy:
                raise CraftyError("the archive has no recorded SHA-256") from exc
            head = self.host.aws(backup["region"], "s3api", "head-object", "--bucket", backup["bucket"], "--key", key)
            value = head.get("Metadata", {}).get("sha256", "")
        if not SHA256.fullmatch(value):
            raise CraftyError("the archive has no recorded SHA-256")
        return value

    def archive(self, instance: str, server: dict, settled=None) -> dict:
        """Cold archive of the stopped server directory, streamed to S3 and verified there.

        Streaming needs no second copy of the world on the data disk, and the multipart upload
        has no 5 GB limit. The SHA-256 is stored beside the archive as `<key>.sha256`.
        """
        source = self.server_dir(server)
        if not source.is_dir() or source.is_symlink():
            raise CraftyError("the Crafty server directory is missing")
        backup = self.config["backup"]
        stamp = self.host.now().strftime("%Y%m%dT%H%M%SZ")
        prefix = f"instances/{instance}/crafty/"
        key = f"{prefix}{stamp}.tar.gz"
        existing = self.host.aws(backup["region"], "s3api", "list-objects-v2", "--bucket", backup["bucket"], "--prefix", key)
        if existing.get("Contents"):
            raise CraftyError("an archive with this timestamp already exists; retry the stop")
        expected = sum(entry.stat(follow_symlinks=False).st_size for entry in source.rglob("*"))
        counted = {}

        def write(sink) -> None:
            counted["sink"] = _Counted(sink)
            with tarfile.open(fileobj=counted["sink"], mode="w|gz") as bundle:
                bundle.add(source, arcname=instance)

        self.host.upload(backup["region"], backup["bucket"], key, max(expected, 1), write)
        size, digest = counted["sink"].size, counted["sink"].digest.hexdigest()
        staging = self.root / "crafty" / "staging"
        staging.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", dir=staging, suffix=".sha256", delete=False) as output:
            output.write(f"{digest}  {stamp}.tar.gz\n")
            checksum = Path(output.name)
        try:
            head = self.host.aws(backup["region"], "s3api", "head-object", "--bucket", backup["bucket"], "--key", key)
            if head.get("ContentLength") != size:
                raise CraftyError("S3 did not confirm the stored archive")
            if settled is not None and not settled():
                raise CraftyError("the server changed while it was being archived; repeat the stop")
            self.host.aws(backup["region"], "s3api", "put-object", "--bucket", backup["bucket"], "--key", f"{key}.sha256",
                          "--body", str(checksum), "--if-none-match", "*")
        except BaseException:
            # Without its checksum the upload can never be restored; do not leave it to look like a recovery point.
            with contextlib.suppress(CraftyError):
                self.host.aws(backup["region"], "s3api", "delete-object", "--bucket", backup["bucket"], "--key", key)
            raise
        finally:
            checksum.unlink(missing_ok=True)
        try:
            self.prune(backup, prefix)
        except CraftyError as exc:
            # The new archive is stored and verified; old-archive cleanup retries on the next stop.
            print(f"warning: could not prune old archives: {exc}", file=sys.stderr)
        return {"key": key, "sha256": digest}

    def keep_placements(self, instance: str, server: dict) -> dict | None:
        """Creative's cumulative hand placements from the level's checkpoint, or None with one fixed warning (ADR 0013)."""
        if instance != PLACEMENT_WORLD:
            return None
        try:
            ledger = load_manifest(MANIFEST)["mods"]["ledger"]
            staging = self.root / "crafty" / "staging"
            staging.mkdir(mode=0o700, parents=True, exist_ok=True)
            with _ServerFolder(self.server_dir(server)) as folder:
                return _Placements(folder, instance, self.host.monotonic, staging, ledger["path"], ledger["sha256"]).update()
        except ReadingError as exc:
            reason = str(exc)
        except (CraftyError, KeyError, OSError):
            reason = "the host could not keep them"
        except Exception:
            reason = "unexpected failure"
        print(f"warning: no placement checkpoint kept for this stop: {reason}", file=sys.stderr)
        return None

    def record_reading(self, instance: str, server: dict, archive_key: str, placements: dict | None = None) -> None:
        """Publish optional goal counters only after the backup succeeds (ADR 0012)."""
        backup = self.config["backup"]
        stamp = archive_key.rsplit("/", 1)[-1].removesuffix(".tar.gz")
        try:
            with _ServerFolder(self.server_dir(server)) as folder:
                players = _Reading(folder, instance, self.host.monotonic).players()
            taken_at = datetime.datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").strftime("%Y-%m-%dT%H:%M:%SZ")
            reading = {"schema": 1, "world": instance, "taken_at": taken_at, "players": players}
            if placements is not None:
                reading |= {"schema": 2, "placements": placements}
            body = json.dumps(reading, sort_keys=True, separators=(",", ":")).encode() + b"\n"
            if len(body) > READING_BODY_LIMIT:
                raise ReadingError("the goal reading is too large")
            staging = self.root / "crafty" / "staging"
            staging.mkdir(mode=0o700, parents=True, exist_ok=True)
            key = f"instances/{instance}/readings/{stamp}.json"
            with tempfile.NamedTemporaryFile("wb", dir=staging, suffix=".reading") as output:
                output.write(body)
                output.flush()
                self.host.store_reading(backup["region"], backup["bucket"], key, Path(output.name))
        except ReadingError as exc:
            reason = str(exc)
        except (CraftyError, OSError):
            reason = "the host could not store it"
        except Exception:
            reason = "unexpected failure"
        else:
            return
        print(f"warning: no goal reading stored for this stop: {reason}", file=sys.stderr)

    def stored(self, backup: dict, prefix: str) -> tuple[dict, list]:
        listing = self.host.aws(backup["region"], "s3api", "list-objects-v2", "--bucket", backup["bucket"], "--prefix", prefix)
        present = {item.get("Key", ""): item.get("Size", 0) for item in listing.get("Contents", [])}
        return present, sorted(key for key in present if re.fullmatch(re.escape(prefix) + ARCHIVE_FILE, key))

    def prune(self, backup: dict, prefix: str) -> None:
        present, keys = self.stored(backup, prefix)
        recovery_points = [key for key in keys if f"{key}.sha256" in present]
        if len(recovery_points) <= KEEP_ARCHIVES:
            return
        oldest_recent = recovery_points[-KEEP_ARCHIVES]
        weekly = weekly_archives(recovery_points, self.host.now())
        for key in keys:
            if key >= oldest_recent or key in weekly:
                continue
            if f"{key}.sha256" in present:
                # A goal can end at a stop whose archive ages out, even when that stop's reading failed.
                stamp = key.removeprefix(prefix).removesuffix(".tar.gz")
                marker = f"{prefix.removesuffix('crafty/')}readings/confirmed/{stamp}"
                self.host.store_reading(backup["region"], backup["bucket"], marker, None)
            self.host.aws(backup["region"], "s3api", "delete-object", "--bucket", backup["bucket"], "--key", key)
            self.host.aws(backup["region"], "s3api", "delete-object", "--bucket", backup["bucket"], "--key", f"{key}.sha256")

    def host_status(self) -> dict:
        return {"draining": self.draining(), "instances": {name: self.status(name) for name in self.config["instances"]},
                "storage": self.host.storage(str(self.root))}

    def host_drain(self) -> dict:
        with self.lifecycle():
            repeat = self.draining(if_unreadable=False)
            if not repeat:
                write_durably(self.root / "crafty" / STATE_DIR / "host-drain.json", {"boot_id": self.host.boot_id()})
            results = {name: self._stop(name, repeat_drain=repeat) for name in sorted(self.config["instances"])}
        return {"draining": True, "instances": results}

    # Pinned server content (docs/adr/0008-the-adapter-applies-the-pinned-server-content.md) ----

    def keep_archive(self, instance: str, state: dict, work: Path) -> str:
        backup = self.config["backup"]
        region, bucket = backup["region"], backup["bucket"]
        key = state.get("key")
        name = archive_name(instance, key)
        prefix = f"instances/{instance}/crafty/"
        sizes, _ = self.stored(backup, prefix)
        size = sizes.get(key)
        if not size or not sizes.get(f"{key}.sha256"):
            raise CraftyError("the recorded archive or its SHA-256 is missing")
        digest = self.archive_checksum(backup, key, work / "checksum")
        if digest != state.get("sha256"):
            raise CraftyError("the recorded archive SHA-256 changed")
        if name.startswith("keep/"):
            return key

        kept = f"{prefix}keep/{name}"
        if f"{kept}.sha256" in sizes:
            if self.archive_checksum(backup, kept, work / "kept-checksum") != digest:
                raise CraftyError("a different archive is already kept for this timestamp")
            if kept in sizes:
                if sizes[kept] != size:
                    raise CraftyError("the kept archive has the wrong size")
                return kept

        def copy(suffix: str) -> None:
            # S3-to-S3 cp supports multipart archives. The host has no permission to read object tags.
            self.host.aws(region, "s3", "cp", f"s3://{bucket}/{key}{suffix}", f"s3://{bucket}/{kept}{suffix}",
                          "--copy-props", "none", "--only-show-errors")

        def publish_checksum() -> None:
            copy(".sha256")
            if self.archive_checksum(backup, kept, work / "kept-checksum") != digest:
                raise CraftyError("S3 did not confirm the kept archive checksum")

        copy("")
        head = self.host.aws(region, "s3api", "head-object", "--bucket", bucket, "--key", kept)
        if head.get("ContentLength") != size:
            raise CraftyError("S3 did not confirm the kept archive")
        publish_checksum()
        return kept

    def prepare_server(self, instance: str, server: dict) -> tuple[dict, str | None]:
        address = None
        kept = None
        if self.manifest is not None:
            # A NetherNet start needs the host's address; without it nothing changes and the start fails.
            address = self.host.public_ipv4() if bedrock_transport(self.manifest) == "both" else None
            kept = self.apply_files(instance, server)
            if self.apply_compose():
                # Docker recreated Crafty's container to publish the new ports; its API answers before it lists the server.
                self.wait(lambda: self.listed(instance), self.timeouts["start"], "Crafty did not come back after its ports changed")
                server = self.server(instance)
                if self.running(server):
                    raise CraftyError("the server started while Crafty restarted; stop it, then start it again")
        self.apply_server_settings(server, crash_detection=True, address=address,
                                   jar=self.manifest["jar"] if self.manifest is not None else None)
        if self.running(server):
            raise CraftyError("the server started while its content was being applied; stop it, then start it again")
        return server, kept

    def apply_files(self, instance: str, server: dict) -> str | None:
        """Replace each jar and managed file that differs from its pin, and remove every other jar directly in
        mods/: a mod that is off, or a jar a restored archive or an earlier manifest left, since a rebuilt host
        keeps no record of earlier pins. A mod's own data and configuration stay, and so does the file a mod that
        is now off managed. Downloads finish before the server folder changes. Return the kept key on a loader change."""
        kept = None
        artifacts = self.manifest["artifacts"]
        wanted = {artifact["path"] for artifact in artifacts}
        with _ServerFolder(self.server_dir(server)) as folder:
            # The loader's own jars sit beside mods/, and go first, so a later failure never leaves a new loader for
            # the next start to find unarchived.
            changed = sorted((artifact for artifact in artifacts if folder.digest(artifact["path"]) != artifact["sha256"]),
                             key=lambda artifact: "/" in artifact["path"])
            loader = [artifact for artifact in changed if "/" not in artifact["path"]]
            managed = [item for item in self.manifest.get("managed_files", []) if folder.digest(item["path"]) != item["sha256"]]
            stale = [path for path in folder.mod_jars() if path not in wanted]
            if changed or managed or stale:
                # A new loader may upgrade the world on its first start, so the last archive must hold the world as it is.
                backup = self.unchanged_backup(instance) if loader else None
                if loader and backup is None:
                    raise CraftyError("a new loader needs an archive of the world as it is; stop the server once, then start it")
                staging = self.root / "crafty" / "staging"
                staging.mkdir(mode=0o700, parents=True, exist_ok=True)
                work = Path(tempfile.mkdtemp(dir=staging, prefix="content-"))
                try:
                    staged = {artifact["path"]: work / f"{index}.jar" for index, artifact in enumerate(changed)}
                    for artifact in changed:
                        self.host.fetch(artifact["url"], artifact["sha256"], staged[artifact["path"]])
                    # Downloads take a while; never change the jars under a server someone started meanwhile.
                    if self.running(server):
                        raise CraftyError("the server started while its content was downloading; stop it, then start it again")
                    if backup is not None:
                        kept = self.keep_archive(instance, backup, work)
                        if self.unchanged_backup(instance) != backup or not self.stopped(instance, server):
                            raise CraftyError("the server changed while keeping its archive; stop it, then start it again")
                    if any(artifact["path"].endswith("installer.jar") for artifact in loader):
                        # NeoForge's starter runs the installer beside it only when it finds no run script. The
                        # script goes before the new installer arrives, so a start cut off here still installs it.
                        folder.remove("run.sh")
                    for artifact in changed:
                        with open(staged[artifact["path"]], "rb") as jar:
                            folder.write(artifact["path"], iter(lambda: jar.read(1024 * 1024), b""), artifact["sha256"])
                    for item in managed:
                        folder.write(item["path"], [_managed_file_bytes(item)], item["sha256"])
                    for path in stale:
                        folder.remove(path)
                finally:
                    shutil.rmtree(work, ignore_errors=True)
            # Paper keeps these of a world's files with its overworld. Fabric and NeoForge read them from the
            # world's own data folder, where the game keeps them, and would otherwise start the world with a new
            # seed, default game rules and clear weather (Paper's guide to migrating from Paper).
            level = self.manifest["server_properties"].get("level-name")
            if isinstance(level, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", level):
                for name in PAPER_WORLD_FILES:
                    folder.move(f"{level}/dimensions/minecraft/overworld/data/minecraft/{name}", f"{level}/data/minecraft/{name}")

        return kept

    def apply_properties(self, instance: str, server: dict) -> list[str]:
        with _ServerFolder(self.server_dir(server)) as folder:
            data, changed = merge_properties(folder.read_properties(), self.manifest["server_properties"])
            if not self.stopped(instance, server):
                raise CraftyError("the server started while its content was being applied; stop it, then start it again")
            if not changed:
                return []
            if len(data) > PROPERTIES_LIMIT:
                raise CraftyError("server.properties would be too large")
            folder.write("server.properties", [data], hashlib.sha256(data).hexdigest())
            return changed

    def apply_allowlist(self, server: dict, entries: list) -> None:
        """Write the family allowlist the launcher carried over the stopped server's whitelist.json, as the managed
        files are written, so the game loads it at this start. An allowlist already in place stays as it is."""
        self._apply_list(server, "whitelist.json", entries)

    def apply_operators(self, server: dict, entries: list) -> None:
        """Write the world's operators the launcher carried over the stopped server's ops.json the same way, so
        the server has no operator but those: an operator joins whether or not the allowlist lists them."""
        self._apply_list(server, "ops.json", entries)

    def _apply_list(self, server: dict, name: str, entries: list) -> None:
        data = (json.dumps(entries, indent=2) + "\n").encode()
        digest = hashlib.sha256(data).hexdigest()
        with _ServerFolder(self.server_dir(server)) as folder:
            if folder.digest(name) != digest:
                folder.write(name, [data], digest)

    def apply_compose(self) -> bool:
        """Write the Compose file the manifest calls for and have Docker apply it, answering whether Docker ran.
        If Docker cannot bring Crafty up with a new file, the previous file goes back."""
        wanted = render_compose(self.manifest, self.root / "crafty")
        record = self.root / "crafty" / STATE_DIR / "compose-applied.yaml"
        try:
            applied = record.read_bytes()
        except OSError:
            applied = None
        current = self.host.read_compose()
        # The file alone is no proof: a start cut off before Docker finished, or a rerun installer, leaves it unapplied.
        if current == wanted and applied == wanted:
            return False
        # What to put back if Docker fails: the copy of the file it last applied, else the file in place.
        previous = applied if applied is not None else current
        if current != wanted:
            self.host.write_compose(wanted)
        try:
            self.host.compose_up()
        except CraftyError:
            if previous is None or previous == wanted:
                raise CraftyError("docker compose did not bring Crafty up; check minecraft-crafty.service") from None
            self.host.write_compose(previous)
            with contextlib.suppress(CraftyError):
                self.host.compose_up()
            raise CraftyError("Crafty did not come up with the new ports; the previous Compose file is back") from None
        write_durably(record, wanted)
        return True

    def apply_server_settings(self, server: dict, *, crash_detection: bool, address: str | None = None,
                              jar: str | None = None) -> None:
        path = f"/api/v2/servers/{server['server_id']}"
        settings = self.api.request("GET", path).get("data")
        if not isinstance(settings, dict):
            raise CraftyError("Crafty did not report the server's settings")
        changes = {}
        if settings.get("crash_detection") is not crash_detection:
            changes["crash_detection"] = crash_detection
        wanted_command = None
        if jar is not None:
            current = settings.get("execution_command")
            if not isinstance(current, str):
                raise CraftyError("Crafty did not report the server's launch command")
            wanted_command = launch_command(current, address, jar)
            if wanted_command != current:
                changes["execution_command"] = wanted_command
        if not changes:
            return
        try:
            self.api.request("PATCH", path, changes)
        finally:
            # Crafty 4.11 retires the watcher on its next check. A start on this boot reuses its job ID.
            # The PATCH can take effect even if the reply is lost.
            if not crash_detection and not self.draining():
                self.host.sleep(CRASH_CHECK_SECONDS + POLL_SECONDS)
        stored = self.api.request("GET", path).get("data")
        if not isinstance(stored, dict) or stored.get("crash_detection") is not crash_detection:
            raise CraftyError(f"Crafty did not keep crash detection {'enabled' if crash_detection else 'disabled'}")
        if wanted_command is not None and stored.get("execution_command") != wanted_command:
            raise CraftyError("Crafty did not keep the server's new launch command")

    # Allowlist ------------------------------------------------------------------------------

    def console(self, server: dict, line: str) -> None:
        """Send one command line to the running server's console. Crafty answers whether it was delivered, not
        what the server made of it, so callers confirm the effect in the server's own files."""
        if not line or any(character in line for character in "\r\n\x00"):
            raise CraftyError("a console command must be one line")
        self.api.request("POST", f"/api/v2/servers/{server['server_id']}/stdin", text=line)

    def console_command(self, instance: str, line: str) -> dict:
        """Send one line to the running server's console from a shell on the host, and answer the lines the server
        logged in the next few seconds. Not a launcher action: an operator runs it in a Session Manager shell."""
        with self.lifecycle():
            if self.draining():
                raise CraftyError("host is draining; start the host again before sending console commands")
            server = self.server(instance)
            if not self.running(server):
                raise CraftyError("start the server before sending console commands")
            console = _Console(self, server)
            mark = console.log_end()
            self.console(server, line)
            self.host.sleep(CONSOLE_WAIT)
            return {"instance": instance, "sent": line, "log": console.lines_after(mark)}

    def allowlist(self, instance: str, operation: str, edition: str, player: dict) -> dict:
        """Add or remove one verified player on the running server (docs/operations/allowlist.md)."""
        from minecraft_access import AccessError, change_allowlist  # only this action needs it

        with self.lifecycle():
            if self.draining():
                raise CraftyError("allowlist changes require a running instance outside host drain")
            server = self.server(instance)
            if not (self.running(server) and self.host.port_open(self.config["instances"][instance]["java_port"])):
                raise CraftyError("allowlist changes require a running, ready server")
            console = _Console(self, server)
            try:
                if "uuid" not in player:
                    return self._remove_listed(console, instance, operation, edition, player)
                return change_allowlist(console, instance, operation, edition, player)
            except AccessError as exc:
                raise CraftyError(str(exc)) from None

    def operator(self, instance: str, operation: str, edition: str, player: dict) -> dict:
        """Make one verified player an operator of the running server, or no longer one (docs/operations/allowlist.md)."""
        from minecraft_access import AccessError, change_operators  # only this action needs it

        with self.lifecycle():
            if self.draining():
                raise CraftyError("operator changes require a running instance outside host drain")
            server = self.server(instance)
            if not (self.running(server) and self.host.port_open(self.config["instances"][instance]["java_port"])):
                raise CraftyError("operator changes require a running, ready server")
            try:
                return change_operators(_Console(self, server), instance, operation, edition, player)
            except AccessError as exc:
                raise CraftyError(str(exc)) from None

    def _remove_listed(self, console: "_Console", instance: str, operation: str, edition: str, player: dict) -> dict:
        """Remove the Java entry the allowlist holds under a name Mojang no longer knows, as after a rename.

        Without a current account the server cannot resolve the name for `whitelist remove`, so the entry
        leaves the file directly and the server reloads it."""
        from minecraft_access import read_uuids

        name = player.get("name")
        if (operation != "remove" or edition != "java" or set(player) != {"name"}
                or not isinstance(name, str) or not JAVA_NAME.fullmatch(name)):
            raise CraftyError("only a Java removal may name a player without a UUID")
        result = {"instance": instance, "edition": edition, "operation": operation}
        read_uuids(console, instance)  # the same evidence checks as a change by UUID
        console.log_end()  # the reload is confirmed in the server's log, so a log it cannot read changes nothing
        entries = console.read_allowlist(instance)
        listed = [entry for entry in entries if isinstance(entry.get("name"), str) and entry["name"].lower() == name.lower()]
        if not listed:
            # A removal whose reload never reached the server leaves the entry in its memory only: reload anyway,
            # so a retry finishes it.
            console.reload_without(name)
            return {**result, "allowlist": "not-listed"}
        if len(listed) != 1:
            raise CraftyError("the allowlist holds that name more than once")
        console.write_allowlist([entry for entry in entries if entry is not listed[0]], entries)
        console.reload_without(name)
        # The server writes its whole list on every change, so one made before the reload would bring the entry back.
        if any(isinstance(entry.get("name"), str) and entry["name"].lower() == name.lower()
               for entry in console.read_allowlist(instance)):
            raise CraftyError("the server allowlist changed during the removal; inspect private server state before retrying")
        return {**result, "allowlist": "updated"}


class _Console:
    """The machine minecraft_access.change_allowlist drives: the server's console through Crafty, and the
    whitelist.json in the server folder as the evidence of each change."""

    def __init__(self, adapter: Adapter, server: dict):
        self.adapter = adapter
        self.server = server
        self.monotonic = adapter.host.monotonic
        self.sleep = adapter.host.sleep
        self.path = adapter.server_dir(server) / "whitelist.json"
        self.ops = adapter.server_dir(server) / "ops.json"
        self.log = adapter.server_dir(server) / "logs" / "latest.log"

    def rcon(self, instance: str, text: str) -> None:
        self.adapter.console(self.server, text)

    def reload_without(self, name: str) -> None:
        """Have the server load whitelist.json again, and confirm from its console log that it did and that the
        list it now holds lacks name. Crafty's answer says only that the lines reached the server, and the file
        cannot show the reload, because the adapter wrote it."""
        lost = "the server log could not be read to confirm the allowlist reload; inspect private server state before retrying"
        try:
            mark = self.log_end()
        except CraftyError:
            raise CraftyError(lost) from None  # the file may already have changed
        self.rcon("", "whitelist reload")
        self.rcon("", "whitelist list")
        deadline = self.monotonic() + 60
        while True:
            try:
                names = self._listed_after(mark)
            except CraftyError:
                raise CraftyError(lost) from None
            if names is not None:
                if name.lower() in names:
                    raise CraftyError("the server still holds the entry after reloading its allowlist; inspect private server state before retrying")
                return
            remaining = deadline - self.monotonic()
            if remaining <= 0:
                raise CraftyError("the server did not confirm the allowlist reload; inspect private server state before retrying")
            self.sleep(min(1, remaining))

    def _open_log(self):
        """The server's console log, opened for reading with its metadata, or None while it does not exist."""
        try:
            descriptor = os.open(self.log, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        except OSError:
            raise CraftyError("cannot read the server log") from None
        stream = os.fdopen(descriptor, "rb")
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            stream.close()
            raise CraftyError("the server log is not a regular file")
        return stream, metadata

    def log_end(self) -> tuple:
        """Where the server's console log ends now: its device, inode and size."""
        opened = self._open_log()
        if opened is None:
            raise CraftyError("cannot read the server log")
        stream, metadata = opened
        stream.close()
        return metadata.st_dev, metadata.st_ino, metadata.st_size

    def _read_after(self, mark: tuple, limit: int) -> bytes | None:
        """At most limit bytes the log gained since mark, or None while it does not exist. A log that rolled over
        since mark is read from its start."""
        opened = self._open_log()
        if opened is None:
            return None
        stream, metadata = opened
        with stream:
            same = (metadata.st_dev, metadata.st_ino) == mark[:2] and metadata.st_size >= mark[2]
            stream.seek(mark[2] if same else 0)
            return stream.read(limit)

    def lines_after(self, mark: tuple) -> list:
        """The whole lines the log gained since mark, within the console action's bounds."""
        lines = (self._read_after(mark, CONSOLE_LOG_LIMIT) or b"").decode("utf-8", "replace").split("\n")[:-1]
        return [line.rstrip("\r") for line in lines[:CONSOLE_LOG_LINES]]

    def _listed_after(self, mark: tuple) -> set | None:
        """The names, lowercased, of the first list the log shows after the first reload logged since mark, or None
        until both are there."""
        data = self._read_after(mark, LOG_LIMIT + 1)
        if data is None:
            return None
        if len(data) > LOG_LIMIT:
            raise CraftyError("the server log grew too fast to confirm the allowlist reload")
        reloaded = False
        for line in data.decode("utf-8", "replace").split("\n")[:-1]:  # whole lines only
            line = line.rstrip("\r")
            if not reloaded:
                reloaded = RELOADED.fullmatch(line) is not None
            elif (listed := LISTED.fullmatch(line)) is not None:
                return set() if listed.group(1) is None else {listed_name.lower() for listed_name in listed.group(1).split(", ")}
        return None

    def read_allowlist(self, instance: str) -> list:
        return self._read_list(self.path, "allowlist")

    def read_operators(self, instance: str) -> list:
        return self._read_list(self.ops, "operators")

    def _read_list(self, path: Path, what: str) -> list:
        # The server rewrites the file in place, so a read can catch it half written: read once more.
        for attempt in range(2):
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(descriptor, "rb") as stream:
                data = stream.read(ALLOWLIST_LIMIT + 1)
            if len(data) > ALLOWLIST_LIMIT:
                raise CraftyError(f"the server {what} exceeded its size limit")
            try:
                return json.loads(data)
            except ValueError:
                if attempt:
                    raise
                self.sleep(1)
        raise AssertionError("unreachable")

    def write_allowlist(self, entries: list, expected: list) -> None:
        """Replace whitelist.json, read as expected, atomically and durably, keeping the owner and mode the
        server's own account needs."""
        current = os.lstat(self.path)
        if not stat.S_ISREG(current.st_mode):
            raise CraftyError("the server allowlist is not a regular file")
        descriptor, partial = tempfile.mkstemp(prefix=".whitelist.", dir=self.path.parent)
        try:
            with os.fdopen(descriptor, "w") as handle:
                # Through the descriptor, never the name: the server's account can swap the name for a link.
                os.fchown(handle.fileno(), current.st_uid, current.st_gid)
                os.fchmod(handle.fileno(), stat.S_IMODE(current.st_mode) & 0o777)
                json.dump(entries, handle, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            # The server or the Crafty console may have changed the list since it was read; never write over that.
            if self.read_allowlist("") != expected:
                raise CraftyError("the server allowlist changed during the removal; retry it")
            os.replace(partial, self.path)
        except BaseException:
            Path(partial).unlink(missing_ok=True)
            raise
        folder = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)


class _ServerFolder:
    """The stopped server's folder, reached only through descriptors that never follow a link. Crafty's own account
    can write there, so a name it swapped for a link must never send root's reads or writes elsewhere."""

    def __init__(self, path: Path):
        try:
            self.fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as exc:
            raise CraftyError("the Crafty server directory is missing") from exc

    def __enter__(self):
        return self

    def __exit__(self, *details):
        os.close(self.fd)

    def _parent(self, path: str, create: bool = False) -> tuple[int, str]:
        """A descriptor of the folder holding path, which the caller closes, and path's last name. A missing folder
        raises FileNotFoundError, or with create is made as the folder above it is owned."""
        *folders, name = path.split("/")
        current = os.dup(self.fd)
        try:
            for folder in folders:
                try:
                    below = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current)
                except FileNotFoundError:
                    if not create:
                        raise
                    os.mkdir(folder, 0o755, dir_fd=current)
                    below = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current)
                    above = os.fstat(current)
                    os.fchown(below, above.st_uid, above.st_gid)
                os.close(current)
                current = below
        except FileNotFoundError:
            os.close(current)
            raise
        except OSError as exc:
            os.close(current)
            raise CraftyError(f"{path} in the server folder is not reached through plain folders") from exc
        return current, name

    def open_directory(self, path: str) -> int:
        """Return an open descriptor for a directory under the server root. The caller closes it."""
        return self._parent(path + "/")[0]

    def read_properties(self) -> bytes:
        try:
            fd = os.open("server.properties", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd)
        except FileNotFoundError:
            return b""
        except OSError as exc:
            raise CraftyError("server.properties could not be opened in the server folder") from exc
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise CraftyError("server.properties must be a regular file")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                data = stream.read(PROPERTIES_LIMIT + 1)
        finally:
            os.close(fd)
        if len(data) > PROPERTIES_LIMIT:
            raise CraftyError("server.properties is too large")
        return data

    def digest(self, path: str) -> str | None:
        """The SHA-256 of the regular file at path, or None for anything else."""
        try:
            folder, name = self._parent(path)
        except FileNotFoundError:
            return None
        try:
            descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        except OSError:
            return None  # missing, or a link: never the pinned file, and replacing it never follows it
        finally:
            os.close(folder)
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return None
            digest = hashlib.sha256()
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
        return digest.hexdigest()

    def read(self, path: str, limit: int) -> bytes | None:
        """The bytes of the regular file at path, or None when nothing is there. A link, any other kind of file, or one
        over limit is refused, and is never followed or read past limit."""
        try:
            folder, name = self._parent(path)
            try:
                descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
            finally:
                os.close(folder)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise CraftyError(f"{path} in the server folder is not a plain file") from exc
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            os.close(descriptor)
            raise CraftyError(f"{path} in the server folder is not a plain file")
        with os.fdopen(descriptor, "rb") as stream:
            data = stream.read(limit + 1)
        if len(data) > limit:
            raise CraftyError(f"{path} in the server folder is too large")
        return data

    def move(self, source: str, target: str) -> bool:
        """Move the regular file at source to target, unless something is already there. Answers whether it moved."""
        try:
            origin, name = self._parent(source)
        except FileNotFoundError:
            return False
        try:
            try:
                if not stat.S_ISREG(os.stat(name, dir_fd=origin, follow_symlinks=False).st_mode):
                    return False
            except FileNotFoundError:
                return False
            destination, new = self._parent(target, create=True)
            try:
                try:
                    os.stat(new, dir_fd=destination, follow_symlinks=False)
                    return False
                except FileNotFoundError:
                    pass
                os.rename(name, new, src_dir_fd=origin, dst_dir_fd=destination)
                os.fsync(destination)
            except OSError as exc:
                raise CraftyError(f"{source} could not be moved in the server folder") from exc
            finally:
                os.close(destination)
        finally:
            os.close(origin)
        return True

    def mod_jars(self) -> list:
        """The path of every jar directly in mods/, whatever put it there. Folders are never listed."""
        try:
            folder, _ = self._parent("mods/jar")
        except FileNotFoundError:
            return []
        try:
            with os.scandir(folder) as entries:
                return sorted(f"mods/{entry.name}" for entry in entries
                              if entry.name.endswith(".jar") and not entry.is_dir(follow_symlinks=False))
        finally:
            os.close(folder)

    def write(self, path: str, chunks, sha256: str) -> None:
        """Replace path with chunks' bytes, which must hash to sha256, owned as the file it replaces or else as its
        folder, so the server's own account can still read and replace it."""
        folder, name = self._parent(path, create=True)
        try:
            try:
                current = os.stat(name, dir_fd=folder, follow_symlinks=False)
            except FileNotFoundError:
                current = None
            if current is not None and stat.S_ISREG(current.st_mode):
                owner, mode = (current.st_uid, current.st_gid), stat.S_IMODE(current.st_mode) & 0o775
            else:
                above = os.fstat(folder)
                owner, mode = (above.st_uid, above.st_gid), 0o644
            partial = f".{name}.{secrets.token_hex(8)}"
            descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=folder)
            try:
                with os.fdopen(descriptor, "wb") as output:
                    os.fchown(output.fileno(), *owner)
                    os.fchmod(output.fileno(), mode)
                    digest = hashlib.sha256()
                    for chunk in chunks:
                        output.write(chunk)
                        digest.update(chunk)
                    output.flush()
                    os.fsync(output.fileno())
                    written = os.fstat(output.fileno())
                if digest.hexdigest() != sha256:
                    raise CraftyError(f"{path} does not match its pinned SHA-256")
                os.replace(partial, name, src_dir_fd=folder, dst_dir_fd=folder)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(partial, dir_fd=folder)
                raise
            landed = os.stat(name, dir_fd=folder, follow_symlinks=False)
            if (landed.st_dev, landed.st_ino) != (written.st_dev, written.st_ino):
                raise CraftyError(f"{path} changed while it was replaced; start the server again")
            os.fsync(folder)
        except OSError as exc:
            raise CraftyError(f"{path} could not be written in the server folder") from exc
        finally:
            os.close(folder)

    def remove(self, path: str) -> None:
        try:
            folder, name = self._parent(path)
        except FileNotFoundError:
            return
        try:
            os.unlink(name, dir_fd=folder)  # removes a link itself, never what it points at
            os.fsync(folder)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise CraftyError(f"{path} could not be removed from the server folder") from exc
        finally:
            os.close(folder)


class _Reading:
    """The player statistics of a stopped world, read through its _ServerFolder and within READING_* bounds. Any
    unreadable or faulty file ends the reading: counters are never filled in from what could not be read."""

    def __init__(self, folder: "_ServerFolder", world: str, monotonic):
        self.folder, self.world, self.monotonic = folder, world, monotonic
        self.deadline, self.spent = monotonic() + READING_READ_SECONDS, 0

    def players(self) -> dict:
        """Each player's five counters under the digest of their server identity. The current layout
        (players/stats) wins over the legacy one (stats) for the same UUID, so a player counts once."""
        level = self.level_name()
        try:
            os.close(self.folder.open_directory(level))
        except FileNotFoundError:
            raise ReadingError("the world folder is missing") from None
        except CraftyError:
            raise ReadingError("the world folder is not a plain folder") from None
        current = self.layout(f"{level}/players/stats", ())
        found = {**self.layout(f"{level}/stats", current), **current}
        if len(found) > READING_PLAYERS:
            raise ReadingError("the world has too many players' statistics")
        players = {reading_digest(self.world, uuid): self.counters(data) for uuid, data in found.items()}
        self.check_time()
        return players

    def level_name(self) -> str:
        name = "world"
        for _, logical, _, _ in _property_lines(self.folder.read_properties()):
            if logical:
                key, value = _property_pair(logical)
                if key == "level-name":
                    name = value
        if not name or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
            raise ReadingError("the level name is not a plain folder name")
        return name

    def layout(self, directory: str, skip) -> dict:
        """UUID to bytes of each statistics file in directory except those of skip; nothing when it is not there."""
        try:
            fd = self.folder.open_directory(directory)
        except FileNotFoundError:
            return {}
        except CraftyError:
            raise ReadingError("a statistics folder is not a plain folder") from None
        try:
            names = {}
            with os.scandir(fd) as entries:
                for count, entry in enumerate(entries, 1):
                    match = STATS_FILE.fullmatch(entry.name)
                    if count > READING_ENTRIES:
                        raise ReadingError("a statistics folder holds too many entries")
                    if match is None:
                        continue
                    if not entry.is_file(follow_symlinks=False):
                        raise ReadingError("a statistics file is not a regular file")
                    if match[1].lower() in names:
                        raise ReadingError("a player has two statistics files")
                    names[match[1].lower()] = entry.name
            return {uuid: self.read(fd, name) for uuid, name in sorted(names.items()) if uuid not in skip}
        finally:
            os.close(fd)

    def check_time(self) -> None:
        if self.monotonic() > self.deadline:
            raise ReadingError("reading the statistics took too long")

    def read(self, fd: int, name: str) -> bytes:
        self.check_time()
        try:
            descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            with os.fdopen(descriptor, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ReadingError("a statistics file is not a regular file")
                data = stream.read(READING_FILE_LIMIT + 1)
        except OSError:
            raise ReadingError("a statistics file could not be read") from None
        self.spent += len(data)
        if len(data) > READING_FILE_LIMIT or self.spent > READING_BYTES:
            raise ReadingError("the statistics files are too large")
        return data

    @staticmethod
    def counters(data: bytes) -> dict:
        try:
            document = json.loads(data)
        except (ValueError, RecursionError):
            raise ReadingError("a statistics file is not valid JSON") from None
        stats = document.get("stats") if isinstance(document, dict) else None
        if not isinstance(stats, dict) or any(not isinstance(stats.get(f"minecraft:{name}", {}), dict)
                                              for name in ("mined", "killed", "custom", "crafted")):
            raise ReadingError("a statistics file holds no statistics")
        mined, killed, custom, crafted = (stats.get(f"minecraft:{name}", {}) for name in ("mined", "killed", "custom", "crafted"))

        def count(value: object) -> int:
            if type(value) is not int or not 0 <= value <= SAFE_INTEGER:
                raise ReadingError("a statistic is not a count")
            return value

        counters = {
            "diamond_ore": sum(count(mined.get(block, 0)) for block in DIAMOND_ORES),
            "logs": sum(count(mined.get(block, 0)) for block in LOGS),
            "mob_kills": count(custom.get("minecraft:mob_kills", 0)),
            "crafted": sum(count(value) for value in crafted.values()),
            "ender_dragon": count(killed.get("minecraft:ender_dragon", 0)),
        }
        if any(value > SAFE_INTEGER for value in counters.values()):
            raise ReadingError("a statistic is not a count")
        return counters


class _Placements(_Reading):
    """Creative's hand placements from a bounded private copy of the level's untrusted Ledger database, counted
    into the level's checkpoint: a generation, the last action id counted and each player's count (ADR 0013)."""

    def __init__(self, folder: "_ServerFolder", world: str, monotonic, staging: Path, jar: str, sha256: str):
        super().__init__(folder, world, monotonic)
        self.deadline = monotonic() + PLACEMENT_SECONDS
        self.staging, self.jar, self.sha256 = staging, jar, sha256

    def update(self) -> dict:
        level = self.level_name()
        if self.folder.digest(self.jar) != self.sha256 or self.folder.digest(f"{level}/level.dat") is None:
            raise ReadingError("the pinned Ledger or the level is missing")
        path = f"{level}/{PLACEMENT_FILE}"
        known = self.checkpoint(path)
        with tempfile.TemporaryDirectory(dir=self.staging, prefix="ledger-") as scratch:
            newest, added = self.scan(self.copy(level, Path(scratch) / "ledger.sqlite"), known and known["last_id"])
        if known is None or added is None:
            # No checkpoint, or a database behind it: a new generation, with history not counted.
            state = {"schema": 1, "generation": secrets.token_hex(16), "last_id": newest, "counts": {}}
        else:
            counts = dict(known["counts"])
            for digest, count in added.items():
                counts[digest] = counts.get(digest, 0) + count
            if len(counts) > READING_PLAYERS or not all(map(_whole, counts.values())):
                raise ReadingError("the placement counts are too large")
            state = {**known, "last_id": newest, "counts": counts}
        if state != known:
            data = json.dumps(state, sort_keys=True, separators=(",", ":")).encode() + b"\n"
            self.folder.write(path, [data], hashlib.sha256(data).hexdigest())
        return {"generation": state["generation"], "counts": state["counts"]}

    def checkpoint(self, path: str) -> dict | None:
        try:
            data = self.folder.read(path, PLACEMENT_FILE_LIMIT)
            state = json.loads(data) if data is not None else None
        except (CraftyError, ValueError, RecursionError):
            state = False
        if state is not None and not (
                isinstance(state, dict) and state.keys() == {"schema", "generation", "last_id", "counts"} and state["schema"] == 1
                and re.fullmatch(r"[0-9a-f]{32}", str(state["generation"])) and _whole(state["last_id"], PLACEMENT_ID_LIMIT)
                and isinstance(state["counts"], dict) and len(state["counts"]) <= READING_PLAYERS
                and all(SHA256.fullmatch(digest) and _whole(count) for digest, count in state["counts"].items())):
            raise ReadingError("the placement checkpoint is not a valid file")
        return state

    def copy(self, level: str, target: Path) -> Path:
        """Copy ledger.sqlite and a committed -wal into the private folder of target, so SQLite rebuilds -shm there.
        A rollback journal, or a log beside a database not in WAL mode, cannot be trusted."""
        directory = self.folder.open_directory(level)
        try:
            try:
                journal = os.stat("ledger.sqlite-journal", dir_fd=directory, follow_symlinks=False).st_size
            except FileNotFoundError:
                journal = 0
            size, wal = self.duplicate(directory, "ledger.sqlite", target), self.duplicate(directory, "ledger.sqlite-wal", Path(f"{target}-wal"))
            if size is None:
                raise ReadingError("the level has no Ledger database")
            with open(target, "rb") as database:
                if journal or wal and database.read(20)[18:20] != b"\x02\x02":
                    raise ReadingError("the Ledger files cannot be trusted")
        except OSError:
            raise ReadingError("the Ledger files cannot be trusted") from None
        finally:
            os.close(directory)
        return target

    def duplicate(self, directory: int, name: str, target: Path) -> int | None:
        """Copy the regular file name of directory to target within the bounds; its size, or None when absent."""
        try:
            descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except FileNotFoundError:
            return None
        with os.fdopen(descriptor, "rb") as source, open(target, "xb") as private:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise ReadingError("the Ledger files cannot be trusted")
            size = 0
            while chunk := source.read(1024 * 1024):
                size += len(chunk)
                self.spent += len(chunk)
                self.check_time()
                if self.spent > PLACEMENT_DATABASE_LIMIT:
                    raise ReadingError("the Ledger database is too large")
                private.write(chunk)
        return size

    def scan(self, copy: Path, after: int | None) -> tuple[int, dict | None]:
        """The newest action id and each player's placements after id `after`: none for None, None when past it."""
        try:
            import sqlite3
        except ImportError:
            raise ReadingError("Python has no sqlite3") from None
        try:
            with contextlib.closing(sqlite3.connect(f"file:{urllib.parse.quote(str(copy))}?mode=ro", uri=True,
                                                    timeout=0, isolation_level=None)) as db:
                db.execute("PRAGMA trusted_schema = OFF")
                db.execute("PRAGMA query_only = ON")
                db.set_progress_handler(lambda: self.monotonic() > self.deadline, 10000)
                tables = {name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
                other = db.execute("SELECT count(*) FROM sqlite_master WHERE type NOT IN ('table', 'index') "
                                   "OR sql LIKE 'CREATE VIRTUAL%'").fetchone()[0]
                sequence = db.execute("SELECT seq FROM sqlite_sequence WHERE name = 'actions'").fetchall()
                top = db.execute("SELECT max(id) FROM actions").fetchone()[0] or 0
                newest = sequence[0][0] if sequence else 0
                if (tables != PLACEMENT_TABLES or other or len(sequence) > 1 or not _whole(top, newest) or not _whole(newest, PLACEMENT_ID_LIMIT)):
                    raise ReadingError("the Ledger database is not the one the pinned Ledger writes")
                if after is None or newest == after:
                    return newest, {}
                if newest < after:
                    return newest, None
                rows = db.execute(
                    "SELECT p.player_id, count(*) FROM actions a JOIN players p ON p.id = a.player_id "
                    "JOIN sources s ON s.id = a.source JOIN ActionIdentifiers k ON k.id = a.action_id "
                    "JOIN ObjectIdentifiers o ON o.id = a.object_id "
                    "WHERE a.id > ? AND a.id <= ? AND s.name = 'player' AND k.action_identifier = 'block-place' "
                    f"AND o.identifier NOT IN ({','.join('?' * len(PLACEMENT_EXCLUDED))}) GROUP BY p.player_id LIMIT ?",
                    (after, newest, *PLACEMENT_EXCLUDED, READING_PLAYERS + 1)).fetchall()
        except sqlite3.Error:
            raise ReadingError("the Ledger database could not be read") from None
        added = {}
        for blob, count in rows:
            if type(blob) is not bytes or len(blob) != 16 or not count or not _whole(count):
                raise ReadingError("the Ledger database could not be read")
            h = blob.hex()
            added[reading_digest(self.world, f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}")] = count
        if len(added) > READING_PLAYERS:
            raise ReadingError("Ledger has too many players' placements")
        return newest, added


def _whole(value: object, top: int = SAFE_INTEGER) -> bool:
    return type(value) is int and 0 <= value <= top


def reading_digest(world: str, uuid: str) -> str:
    """What a reading holds in place of a player's UUID. The Launcher computes it the same way from the allowlist."""
    return hashlib.sha256(f"minecraft-reading:v1:{world}:{uuid}".encode()).hexdigest()


def archive_week(key: str) -> tuple[int, int] | None:
    try:
        stamp = datetime.datetime.strptime(Path(key).name, "%Y%m%dT%H%M%SZ.tar.gz")
    except ValueError:
        return None
    return stamp.isocalendar()[:2]


def weekly_archives(recovery_points: list[str], now: datetime.datetime) -> set[str]:
    today = now.astimezone(datetime.timezone.utc).date()
    completed = {(today - datetime.timedelta(weeks=n)).isocalendar()[:2] for n in range(1, KEEP_WEEKS + 1)}
    newest = {}
    for key in recovery_points:
        week = archive_week(key)
        if week in completed:
            newest[week] = max(key, newest.get(week, ""))
    return set(newest.values())


def read_private(path: Path, limit: int, name: str):
    """The JSON in a private file the launcher writes for one command: a regular file owned by this user with
    mode 0600, never a link, of at most limit bytes. Its contents are never echoed."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise CraftyError(f"cannot open the private {name} file") from exc
    with os.fdopen(descriptor, "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid()
                or stat.S_IMODE(metadata.st_mode) != 0o600):
            raise CraftyError(f"the {name} file must be a private regular file (mode 0600) owned by this user")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise CraftyError(f"the {name} file exceeded its size limit")
    try:
        return json.loads(data)
    except ValueError:
        raise CraftyError(f"the {name} file is not JSON") from None


def read_player_file(path: Path) -> dict:
    """The identity of the one player an allowlist or operator change names."""
    value = read_private(path, PLAYER_FILE_LIMIT, "player")
    if not isinstance(value, dict):
        raise CraftyError("the player file must hold a JSON object")
    return value


def read_allowlist_file(path: Path) -> list:
    """The family allowlist a start carries, in whitelist.json's own format: each player's UUID and name."""
    from minecraft_access import AccessError, canonical_uuid  # only a start that carries the allowlist needs it

    entries = read_private(path, ALLOWLIST_LIMIT, "allowlist")
    try:
        valid = isinstance(entries, list) and all(
            isinstance(entry, dict) and set(entry) == {"uuid", "name"} and canonical_uuid(entry["uuid"])
            and isinstance(entry["name"], str) and 1 <= len(entry["name"]) <= 32 for entry in entries)
    except AccessError:
        valid = False
    if not valid:
        raise CraftyError("the allowlist file must list each player's canonical UUID and a name of 1 to 32 characters")
    return entries


def read_ops_file(path: Path) -> list:
    """A world's operators a start carries, in ops.json's own format: each player's UUID and name, the permission
    level and whether they may join a full server."""
    from minecraft_access import AccessError, canonical_uuid  # only a start that carries the operators needs it

    entries = read_private(path, ALLOWLIST_LIMIT, "operators")
    try:
        valid = isinstance(entries, list) and all(
            isinstance(entry, dict) and set(entry) == {"uuid", "name", "level", "bypassesPlayerLimit"}
            and canonical_uuid(entry["uuid"]) and isinstance(entry["name"], str) and 1 <= len(entry["name"]) <= 32
            and type(entry["level"]) is int and 1 <= entry["level"] <= 4 and type(entry["bypassesPlayerLimit"]) is bool
            for entry in entries)
    except AccessError:
        valid = False
    if not valid:
        raise CraftyError("the operators file must list each player's canonical UUID, a name of 1 to 32 characters, a level of 1 to 4 and bypassesPlayerLimit")
    return entries


def write_durably(path: Path, value: dict | bytes, *, mode: int | None = None) -> None:
    """Replace a small JSON state file, or a file holding value's bytes, so that, once this returns, a power loss
    cannot undo it."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("wb", dir=path.parent, delete=False) as output:
        output.write(value if isinstance(value, bytes) else json.dumps(value, sort_keys=True).encode())
        if mode is not None:
            os.fchmod(output.fileno(), mode)
        output.flush()
        os.fsync(output.fileno())
        temporary = Path(output.name)
    temporary.replace(path)
    sync_folder(path.parent)


def write_private(path: Path, data: bytes) -> None:
    """Create path as a new file only its owner, root, may read, holding data durably. An existing file or link is
    never replaced; that raises FileExistsError."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as output:
            os.fchmod(output.fileno(), 0o600)
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    sync_folder(path.parent)


def sync_folder(path: Path) -> None:
    folder = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(folder)
    finally:
        os.close(folder)


# First setup: stage the reviewed server files for Crafty's "import from folder" ------------

def load_manifest(path: Path) -> dict:
    """The pinned server content, schema 3: the server properties every world shares, what each loader's server
    holds, the catalog of mods, and the worlds in display order, each with its loader, its own server properties
    and the mods that may be switched on it."""
    try:
        manifest = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise CraftyError("cannot read the pinned server content") from exc
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 3 or not re.fullmatch(
            r"registry\.gitlab\.com/crafty-controller/crafty-4@sha256:[0-9a-f]{64}", manifest.get("crafty", {}).get("image", "")):
        raise CraftyError("manifest must be schema 3 and pin the Crafty image by digest")
    base, loaders, mods, worlds = manifest.get("base"), manifest.get("loaders"), manifest.get("mods"), manifest.get("worlds")
    if (not isinstance(base, dict) or not isinstance(loaders, dict) or not loaders or not isinstance(mods, dict)
            or not isinstance(worlds, list) or not worlds):
        raise CraftyError("manifest must hold the base content, the loaders, the mods and at least one world")
    names, paths = set(), set()

    def pin(name: str, artifact: dict) -> None:
        url = urllib.parse.urlsplit(artifact.get("url", ""))
        path = artifact.get("path", "")
        if (not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", str(name)) or name in names
                or path in paths or not SHA256.fullmatch(artifact.get("sha256", ""))
                or url.scheme != "https" or url.netloc not in ARTIFACT_HOSTS or url.query or "latest" in url.path.lower()
                or not JAR_PATH.fullmatch(path)):
            raise CraftyError("every artifact and mod needs a plain unique name and jar path, an exact HTTPS URL and a SHA-256")
        names.add(name)
        paths.add(path)

    for loader in loaders.values():
        artifacts = loader.get("artifacts") if isinstance(loader, dict) else None
        if not isinstance(artifacts, list):
            raise CraftyError("every loader needs its artifacts")
        for artifact in artifacts:
            pin(artifact.get("name", ""), artifact)
        # The jar Crafty launches, then Geyser and Floodgate for Bedrock players.
        held = {artifact["name"].split("-")[0] for artifact in artifacts}
        if loader.get("jar") not in {artifact["path"] for artifact in artifacts} or "/" in loader["jar"] or not {"geyser", "floodgate"} <= held:
            raise CraftyError("every loader must include the jar it launches, Geyser and Floodgate")
    for name, mod in mods.items():
        # A mod's id names its jar among the artifacts of a world it is on for (world_content).
        pin(name, mod)
        if (not INSTANCE_ID.fullmatch(name) or not mod["path"].startswith("mods/")
                or not isinstance(mod.get("loaders"), list) or not mod["loaders"] or not set(mod["loaders"]) <= set(loaders)):
            raise CraftyError("every mod needs an id of the kind a world has, a jar in mods/ and the loaders it runs on")
    for mod in mods.values():
        # A library a mod needs goes on with it (world_content), so it must run wherever the mod does.
        needs = mod.get("needs", [])
        if (not isinstance(needs, list) or not set(needs) <= set(mods)
                or any(mods[need].get("needs") or not set(mod["loaders"]) <= set(mods[need]["loaders"]) for need in needs)):
            raise CraftyError("a mod may need only catalog mods that run on its loaders and need nothing themselves")
    for entry in [*loaders.values(), *mods.values()]:
        files = entry.get("managed_files", [])
        if not isinstance(files, list):
            raise CraftyError("managed files must be a list")
        for managed in files:
            # Written under sudo, so only plain relative paths inside the server folder are accepted.
            if not isinstance(managed, dict) or not re.fullmatch(
                    r"(?:[A-Za-z0-9][A-Za-z0-9._-]*/)*[A-Za-z0-9][A-Za-z0-9._-]*", str(managed.get("path", ""))):
                raise CraftyError("managed file paths must be plain relative paths")
            try:
                verified_managed_file_bytes(managed)
            except ValueError as exc:
                raise CraftyError(str(exc)) from exc
    if not isinstance(base.get("server_properties"), dict) or type(base["server_properties"].get("server-port")) is not int:
        raise CraftyError("manifest must include server properties with the Java port")
    _property_values(base["server_properties"])
    ids = set()
    for world in worlds:
        properties, switches = world.get("server_properties"), world.get("mods")
        if (not INSTANCE_ID.fullmatch(str(world.get("id", ""))) or world["id"] in ids
                or not isinstance(world.get("name"), str) or not world["name"]
                or not isinstance(properties, dict) or SHARED_PROPERTIES & set(properties)
                or world.get("loader") not in loaders
                or not isinstance(switches, dict) or not set(switches) <= set(mods)
                or any(world["loader"] not in mods[name]["loaders"] for name in switches)
                or any(type(default) is not bool for default in switches.values())):
            raise CraftyError("every world needs a unique id, a name, a loader, server properties of its own and mods "
                              "from the catalog that run on its loader")
        _property_values(properties)
        ids.add(world["id"])
    try:
        manifest_bedrock_transport(manifest)
    except ValueError as exc:
        raise CraftyError(str(exc)) from exc
    return manifest


def world_content(manifest: dict, world: str, mods: list | None = None) -> dict:
    """What one world's server holds with mods switched on, as one server's content: its loader's artifacts and
    managed files with each mod's jar and files, the jar Crafty launches, and the base's server properties under
    the world's own. Without mods, the world's defaults are on. A mod the manifest does not list for the world is
    refused. A library a mod that is on needs is on with it."""
    entry = next((item for item in manifest["worlds"] if item["id"] == world), None)
    if entry is None:
        raise CraftyError("the pinned server content has no such world")
    if mods is None:
        mods = [name for name, default in entry["mods"].items() if default]
    if not set(mods) <= set(entry["mods"]):
        raise CraftyError("the pinned server content lists no such mod for this world")
    wanted = set(mods) | {need for name in mods for need in manifest["mods"][name].get("needs", [])}
    loader, on = manifest["loaders"][entry["loader"]], [manifest["mods"][name] | {"name": name} for name in sorted(wanted)]
    return {"crafty": manifest["crafty"], "jar": loader["jar"], "artifacts": loader["artifacts"] + on,
            "managed_files": loader.get("managed_files", []) + [item for mod in on for item in mod.get("managed_files", [])],
            "server_properties": manifest["base"]["server_properties"] | entry["server_properties"]}


def bedrock_transport(manifest: dict) -> str:
    """The approved Bedrock transport for this world's pinned content."""
    try:
        return loader_bedrock_transport(manifest)
    except ValueError as exc:
        raise CraftyError(str(exc)) from exc


def render_compose(manifest: dict, crafty_root: Path) -> bytes:
    """Crafty's Compose file: the pinned image, the game ports the transport needs, the web UI on loopback only (reached
    through SSM), and Crafty's folders under the data root. It is the same for every world: only the base decides it."""
    java = manifest["server_properties"]["server-port"]
    ports = [f"{java}:{java}/tcp", "19132:19132/udp"]
    if bedrock_transport(manifest) == "both":
        ports += ["19132:19132/tcp", "19133:19133/udp"]
    lines = ["services:", "  crafty:", f"    image: {manifest['crafty']['image']}", "    platform: linux/arm64",
             "    restart: unless-stopped", "    stop_grace_period: 180s", "    environment:", "      TZ: Etc/UTC", "    ports:"]
    lines += [f'      - "{port}"' for port in [*ports, "127.0.0.1:8443:8443/tcp"]]
    lines.append("    volumes:")
    lines += [f"      - {crafty_root}/{folder}:/crafty/{inside}" for folder, inside in
              (("backups", "backups"), ("logs", "logs"), ("servers", "servers"), ("config", "app/config"), ("import", "import"))]
    lines += ["    logging:", "      driver: json-file", "      options:", "        max-size: 10m", '        max-file: "3"']
    return ("\n".join(lines) + "\n").encode()


def launch_command(current: str, address: str | None, jar: str | None = None) -> str:
    """Crafty's launch command with the NetherNet address flag for address before -jar, or with no flag for None,
    launching jar when one is named: a server Crafty imported under an earlier loader keeps that loader's jar in
    its command until this replaces it."""
    command = ADVERTISE.sub("", current)
    if jar is not None:
        if len(LAUNCHED.findall(command)) != 1:
            raise CraftyError("the server's launch command names no single jar to launch")
        command = LAUNCHED.sub(f" -jar {jar}", command)
    if address is None:
        return command
    try:
        public = ipaddress.IPv4Address(address).is_global
    except ValueError:
        public = False
    if command.count(" -jar ") != 1 or not public:
        raise CraftyError("the server's launch command cannot carry the NetherNet address")
    return command.replace(" -jar ", f" -DgeyserAdvertiseAddresses={address} -jar ", 1)


def download(url: str, sha256: str, target: Path) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "CraigMinecraft/1.0 (https://github.com/CraigDevJohnson/minecraft)"})
    digest = hashlib.sha256()
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                while chunk := response.read(1024 * 1024):
                    output.write(chunk)
                    digest.update(chunk)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    if digest.hexdigest() != sha256:
        temporary.unlink(missing_ok=True)
        raise CraftyError(f"downloaded {target.name} does not match its pinned SHA-256")
    temporary.chmod(0o644)
    temporary.replace(target)


def _property_values(values: dict) -> dict[str, str]:
    wanted = {}
    for key, value in values.items():
        if not isinstance(key, str) or not re.fullmatch(r"[a-z0-9.-]+", key) or not isinstance(value, (str, int, float)):
            raise CraftyError("server properties must be simple key/value pairs")
        text = str(value).lower() if isinstance(value, bool) else str(value)
        if re.search(r"[\x00\r\n\ud800-\udfff]", text):
            raise CraftyError("server properties must be simple key/value pairs")
        wanted[key] = text
    return wanted


def _unescape_property(text: str) -> str | None:
    def decode(match):
        if match[1] is None:
            # Java and JSON use the same UTF-16 escapes, including pairs for supplementary characters.
            return json.loads(f'"{match[0]}"')
        return {"t": "\t", "n": "\n", "r": "\r", "f": "\f"}.get(match[1], match[1])

    try:
        return re.sub(r"(?:\\u[0-9a-fA-F]{0,4})+|\\(.)", decode, text)
    except json.JSONDecodeError:
        return None


def _escape_property(text: str) -> str:
    def unicode_escape(match):
        units = match[0].encode("utf-16-be").hex()
        return "".join("\\u" + units[i:i + 4] for i in range(0, len(units), 4))

    text = text.replace("\\", "\\\\")
    if text.startswith(" "):
        text = "\\" + text
    return re.sub(r"[^\x20-\x7e]+", unicode_escape, text)


def _property_lines(data: bytes):
    """Java joins continued lines before it looks for the key."""
    lines = data.splitlines(keepends=True)
    parts = []
    start = 0
    for end, raw in enumerate(lines, 1):
        body = raw.rstrip(b"\r\n")
        part = body.lstrip(b" \t\f")
        if not parts and part.startswith((b"#", b"!")):
            part = b""
        continued = (len(part) - len(part.rstrip(b"\\"))) % 2 == 1
        parts.append(part[:-1] if continued else part)
        if continued and end < len(lines):
            continue
        yield b"".join(lines[start:end]), b"".join(parts), raw[len(body):], continued
        start = end
        parts.clear()


def _property_pair(logical: bytes) -> tuple[str | None, str | None]:
    """Split at the first unescaped Java property separator."""
    try:
        line = logical.decode("utf-8")
    except UnicodeDecodeError:
        line = logical.decode("latin-1")
    key, value = re.fullmatch(r"((?:\\.|[^\\=:\t\f ])*)[ \t\f]*[=:]?[ \t\f]*(.*)", line).groups()
    return _unescape_property(key), _unescape_property(value)


def merge_properties(current: bytes, values: dict) -> tuple[bytes, list[str]]:
    wanted = _property_values(values)
    entries, last = [], {}
    newline, continued = b"\n", False
    for raw, logical, ending, continued in _property_lines(current):
        entries.append(raw)
        newline = ending or newline
        if not logical:
            continue
        key, value = _property_pair(logical)
        if key in wanted:
            last[key] = len(entries) - 1, ending, value

    changed, missing = [], []
    for key, text in sorted(wanted.items()):
        index, ending, actual = last.get(key, (None, newline, None))
        if actual == text:
            continue
        changed.append(key)
        pair = f"{key}={_escape_property(text)}".encode("ascii") + ending
        if index is None:
            missing.append(pair)
        else:
            entries[index] = pair
            if index == len(entries) - 1:
                continued = False
    if not changed:
        return current, []
    if missing:
        if current and not current.endswith((b"\r", b"\n")):
            entries.append(newline)
        if continued:
            # A dangling backslash would absorb the first appended setting.
            entries.append(newline)
        entries.extend(missing)
    return b"".join(entries), changed


def render_properties(values: dict) -> bytes:
    return merge_properties(b"", values)[0]


def stage_import(manifest: dict, destination: Path, *, fetch=download, archive: Path | None = None) -> Path:
    """Write the server folder, and optionally the archive Crafty imports. Refuses to touch existing ones."""
    destination = Path(destination)
    if destination.exists() or (archive is not None and os.path.lexists(archive)):
        raise CraftyError("the import folder or archive already exists; remove it after a completed import")
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Build beside the destination and rename on success, so a failed download leaves nothing to clean up.
    partial = Path(tempfile.mkdtemp(prefix=f".{destination.name}.partial-", dir=destination.parent))
    created = None
    try:
        (partial / "mods").mkdir()
        for artifact in manifest["artifacts"]:
            fetch(artifact["url"], artifact["sha256"], partial / artifact["path"])
        for managed in manifest.get("managed_files", []):
            target = partial / managed["path"]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(_managed_file_bytes(managed))
        (partial / "server.properties").write_bytes(render_properties(manifest["server_properties"]))
        # Craig accepted the Minecraft EULA for this family server on issue #5. No trailing newline:
        # Crafty 4.11 compares the first line exactly and silently refuses to start otherwise.
        (partial / "eula.txt").write_text("eula=true")
        if archive is not None:
            archive = Path(archive)
            archive.parent.mkdir(parents=True, exist_ok=True)
            # The jars are already compressed, so store them; server files sit at the archive root.
            # Crafty's own account can write to this folder, so never follow or reuse a planted link.
            try:
                folder = os.open(archive.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    descriptor = os.open(archive.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o660, dir_fd=folder)
                finally:
                    os.close(folder)
            except OSError as exc:
                raise CraftyError("the import archive could not be created as a new regular file in a real folder") from exc
            created = archive
            with os.fdopen(descriptor, "wb") as output, zipfile.ZipFile(output, "w", zipfile.ZIP_STORED) as bundle:
                os.fchmod(output.fileno(), 0o660)
                for path in sorted(partial.rglob("*")):
                    if path.is_file():
                        bundle.write(path, path.relative_to(partial).as_posix())
        partial.chmod(0o755)
        partial.rename(destination)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        if created is not None:
            created.unlink(missing_ok=True)
        raise
    return destination


def main(argv=None, *, api=None, host=None, manifest=MANIFEST) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("/etc/minecraft/operator.json"))
    commands = parser.add_subparsers(dest="action", required=True)
    start = commands.add_parser("start")
    start.add_argument("instance")
    start.add_argument("--mods", help="the mods that are on, as ids with commas between; without it, the world's defaults")
    start.add_argument("--allowlist-file", type=Path, help="a private file in whitelist.json's format to start the server with")
    start.add_argument("--ops-file", type=Path, help="a private file in ops.json's format to start the server with")
    for name in ("stop", "status"):
        commands.add_parser(name).add_argument("instance")
    commands.add_parser("host-drain")
    commands.add_parser("host-status")
    stage = commands.add_parser("stage-import", help="download and verify the pinned server files for a first Crafty import")
    stage.add_argument("--manifest", type=Path, required=True)
    stage.add_argument("--world", required=True, help="the world to stage, with its default mods")
    stage.add_argument("--destination", type=Path, required=True)
    stage.add_argument("--archive", type=Path, help="also write the .zip that Crafty 4.11 imports")
    compose = commands.add_parser("render-compose", help="print the Compose file the pinned server content calls for")
    compose.add_argument("--manifest", type=Path, required=True)
    compose.add_argument("--data-root", type=Path, required=True)
    restore = commands.add_parser("restore", help="replace the stopped server folder with a verified archive from S3")
    restore.add_argument("instance")
    restore.add_argument("--key", required=True)
    allow = commands.add_parser("allowlist", help="add or remove one verified player on the running server")
    allow.add_argument("instance")
    allow.add_argument("operation", choices=("add", "remove"))
    allow.add_argument("--edition", choices=("java", "bedrock"), required=True)
    allow.add_argument("--player-file", type=Path, required=True)
    op = commands.add_parser("operator", help="make one verified player an operator of the running server, or no longer one")
    op.add_argument("instance")
    op.add_argument("operation", choices=("add", "remove"))
    op.add_argument("--edition", choices=("java", "bedrock"), required=True)
    op.add_argument("--player-file", type=Path, required=True)
    send = commands.add_parser("console", help="send one line to the running server's console and print what it logged")
    send.add_argument("instance")
    send.add_argument("line")
    commands.add_parser("setup-api-key", help="create the lifecycle API key on a freshly installed Crafty and store its token")
    args = parser.parse_args(argv)
    try:
        if args.action == "stage-import":
            path = stage_import(world_content(load_manifest(args.manifest), args.world), args.destination, archive=args.archive)
            print(json.dumps({"staged": str(path), **({"archive": str(args.archive)} if args.archive else {})}))
            return 0
        if args.action == "render-compose":
            pinned = load_manifest(args.manifest)
            sys.stdout.buffer.write(render_compose(world_content(pinned, pinned["worlds"][0]["id"]), args.data_root / "crafty"))  # the same for every world
            return 0
        config = load_config(args.config)
        if getattr(args, "instance", None) is not None and args.instance not in config["instances"]:
            raise CraftyError("instance is not configured")
        content = allowlist = operators = None
        if args.action == "start":
            # A start applies the pinned content the launcher installed beside the adapter, and fails without it: the
            # instance is the world, with the mods the launcher names. Every file is checked before anything changes.
            mods = None if args.mods is None else [name for name in args.mods.split(",") if name]
            content = world_content(load_manifest(manifest), args.instance, mods)
            if args.allowlist_file is not None:
                allowlist = read_allowlist_file(args.allowlist_file)
            if args.ops_file is not None:
                operators = read_ops_file(args.ops_file)
        if api is None:
            # setup-api-key makes the token, and so does the first start on a new host: both begin without one.
            token_file = Path(config["token_file"])
            token = token_file.read_text().strip() if args.action != "setup-api-key" and token_file.exists() else None
            api = CraftyAPI(config["crafty_url"], token)
        adapter = Adapter(config, api, host, content)
        if args.action == "start":
            output = adapter.start(args.instance, allowlist, operators)
        elif args.action in ("stop", "status"):
            output = getattr(adapter, args.action)(args.instance)
        elif args.action == "restore":
            output = adapter.restore(args.instance, args.key)
        elif args.action == "allowlist":
            output = adapter.allowlist(args.instance, args.operation, args.edition, read_player_file(args.player_file))
        elif args.action == "operator":
            output = adapter.operator(args.instance, args.operation, args.edition, read_player_file(args.player_file))
        elif args.action == "console":
            output = adapter.console_command(args.instance, args.line)
        elif args.action == "setup-api-key":
            output = adapter.setup_api_key()
        elif args.action == "host-drain":
            output = adapter.host_drain()
        else:
            output = adapter.host_status()
        print(json.dumps(output, sort_keys=True))
        return 0
    except (CraftyError, OSError) as exc:
        print(json.dumps({"error": str(exc) if isinstance(exc, CraftyError) else "host file access failed"}, sort_keys=True))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
