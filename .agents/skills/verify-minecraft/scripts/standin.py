#!/usr/bin/env python3
"""Local AWS, HTTP proxy, Cloudflare/Mojang/Geyser, Lambda Runtime, and Minecraft ping stand-in."""

from __future__ import annotations

import argparse
import base64
from dataclasses import dataclass, field
import datetime as dt
import email.utils
import http.server
import json
import os
from pathlib import Path
import queue
import re
import shlex
import shutil
import signal
import socket
import socketserver
import ssl
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
import xml.sax.saxutils as xmlutils


WORLDS_ORDER = ("survival", "creative", "adventure")
CONTENT = json.loads((Path(__file__).resolve().parents[4] / "runtime" / "crafty" / "server.json").read_text(encoding="utf-8"))
DEFAULT_WORLD_MODS = {world["id"]: sorted(mod for mod, on in world["mods"].items() if on) for world in CONTENT["worlds"]}
ALLOWED_EXTERNAL_HOSTS = {
    "api.cloudflare.com",
    "api.mojang.com",
    "api.geysermc.org",
}
CF_ZONE_ID = "0123456789abcdef0123456789abcdef"
CF_TOKEN_PARAM = "/minecraft/verify/cloudflare-token"
MODS_PARAM = "/minecraft/verify/mods"
ALLOWLIST_PARAM = "/minecraft/verify/allowlist"
OPERATORS_PARAM = "/minecraft/verify/operators"
BACKUP_BUCKET = "minecraft-verify-backups"
SITE_ROLE_ARN = "arn:aws:iam::123456789012:role/site-dev-server"
PARKED_IP = "192.0.2.1"
MINECRAFT_PORT = 25565
WORLD_LOOPBACK_IPS = {
    "survival": "127.0.0.1",
    "creative": "127.0.0.2",
    "adventure": "127.0.0.3",
}


class ConflictError(Exception):
    """Raised when a stand-in state update conflicts with active isolation limits."""


def default_ping_state() -> dict:
    return {
        "mode": "down",
        "players": 0,
        "max": 10,
        "version": "Minecraft 26.4.1",
        "motd": "Family Minecraft",
        "locked": False,
    }


def can_bind_loopback_ip(ip: str, port: int = MINECRAFT_PORT) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((ip, port))
        return True
    except OSError:
        return False
    finally:
        sock.close()

DEFAULT_MOJANG = {
    "alextest": {"id": "11111111111141118111111111111111", "name": "AlexTest"},
    "buildertest": {"id": "22222222222242228222222222222222", "name": "BuilderTest"},
    "casetest": {"id": "33333333333343338333333333333333", "name": "cAsEtEsT"},
}

DEFAULT_GEYSER = {
    "bedrocktest": {"xuid": 2535412345678901, "link": {}},
    "bedrock two": {"xuid": 2535412345678902, "link": {}},
    "linkedtest": {
        "xuid": 2535412345678903,
        "link": {
            "bedrock_id": "00000000-0000-0000-0009-01f500000003",
            "java_id": "11111111-1111-4111-8111-111111111111",
            "java_name": "AlexTest",
        },
    },
    "uncachedtest": {
        "status": 503,
        "body": {"message": "Unable to find user in our cache"},
    },
}


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso_z(when: dt.datetime) -> str:
    return when.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def iso_rfc3339(when: dt.datetime) -> str:
    return when.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def http_date(when: dt.datetime) -> str:
    return email.utils.format_datetime(when.astimezone(dt.timezone.utc), usegmt=True)


def compact_ts(when: dt.datetime) -> str:
    return when.astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def proc_start_time(pid: int) -> str:
    try:
        res = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        return res.stdout.strip()
    except OSError:
        return ""


def generate_tls_assets(cert_dir: Path) -> tuple[Path, Path, Path]:
    cert_dir.mkdir(parents=True, exist_ok=True)
    ca_key = cert_dir / "ca.key"
    ca_crt = cert_dir / "ca.crt"
    leaf_key = cert_dir / "leaf.key"
    leaf_csr = cert_dir / "leaf.csr"
    leaf_crt = cert_dir / "leaf.crt"
    ext_cfg = cert_dir / "ext.cnf"

    ext_cfg.write_text(
        "[v3_req]\n"
        "basicConstraints = CA:FALSE\n"
        "keyUsage = digitalSignature, keyEncipherment\n"
        "extendedKeyUsage = serverAuth\n"
        "subjectKeyIdentifier = hash\n"
        "authorityKeyIdentifier = keyid,issuer\n"
        "subjectAltName = DNS:api.cloudflare.com,DNS:api.mojang.com,DNS:api.geysermc.org,DNS:localhost,IP:127.0.0.1\n",
        encoding="utf-8",
    )
    ca_ext = cert_dir / "ca.cnf"
    ca_ext.write_text(
        "[req]\n"
        "distinguished_name = dn\n"
        "x509_extensions = v3_ca\n"
        "prompt = no\n"
        "[dn]\n"
        "CN = verify-minecraft-ca\n"
        "[v3_ca]\n"
        "basicConstraints = critical, CA:TRUE\n"
        "keyUsage = critical, keyCertSign, cRLSign\n"
        "subjectKeyIdentifier = hash\n"
        "authorityKeyIdentifier = keyid:always,issuer\n",
        encoding="utf-8",
    )

    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(ca_key),
            "-out",
            str(ca_crt),
            "-days",
            "2",
            "-config",
            str(ca_ext),
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "openssl",
            "req",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(leaf_key),
            "-out",
            str(leaf_csr),
            "-subj",
            "/CN=api.cloudflare.com",
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "openssl",
            "x509",
            "-req",
            "-in",
            str(leaf_csr),
            "-CA",
            str(ca_crt),
            "-CAkey",
            str(ca_key),
            "-CAcreateserial",
            "-out",
            str(leaf_crt),
            "-days",
            "2",
            "-extfile",
            str(ext_cfg),
            "-extensions",
            "v3_req",
        ],
        check=True,
        capture_output=True,
    )
    return ca_crt, leaf_crt, leaf_key


def server_ssl_context(cert_file: Path, key_file: Path) -> ssl.SSLContext:
    """Create a TLS 1.2+ server context for the local stand-in HTTPS listeners."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(certfile=str(cert_file), keyfile=str(key_file))
    return ctx


def read_varint(sock: socket.socket) -> int:
    value = 0
    shift = 0
    for _ in range(5):
        raw = sock.recv(1)
        if not raw:
            raise EOFError("unexpected EOF in varint")
        byte = raw[0]
        value |= (byte & 0x7F) << shift
        if (byte & 0x80) == 0:
            return value
        shift += 7
    raise ValueError("varint too long")


def write_varint(value: int) -> bytes:
    out = bytearray()
    v = value & 0xFFFFFFFF
    while True:
        temp = v & 0x7F
        v >>= 7
        if v:
            temp |= 0x80
        out.append(temp)
        if not v:
            break
    return bytes(out)


def read_exact(sock: socket.socket, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise EOFError("unexpected EOF")
        buf.extend(chunk)
    return bytes(buf)


@dataclass
class WorldState:
    name: str
    instance_id: str
    hostname: str
    ec2: str = "stopped"
    has_public_ip: bool = True
    public_ip: str = "127.0.0.1"
    ssm_ping: str = "Online"
    draining: bool = False
    provisioned: bool = True
    application: str = "stopped"
    backup: str = "complete"
    ready: bool = False
    ping: dict = field(default_factory=default_ping_state)
    mods: list[str] = field(default_factory=list)
    archives: list[dict] = field(default_factory=list)
    allowlist: list[dict] = field(default_factory=list)
    operators: list[dict] = field(default_factory=list)
    dns_ip: str = PARKED_IP
    dns_id: str = ""
    command_mode: str = "auto"
    hold_ec2: bool = False
    launch_time: dt.datetime | None = None
    pending_target: str | None = None
    pending_at: float = 0.0
    ec2_fault: str | None = None
    ssm_fault: str | None = None
    restored_key: str | None = None
    delete_markers: set[str] = field(default_factory=set)

    def objects(self) -> list[dict]:
        found = []
        for arch in self.archives:
            found.append({"key": arch["key"], "size": arch["size"], "last_modified": arch["last_modified"]})
            if arch.get("sha256"):
                found.append({"key": arch["key"] + ".sha256", "size": 65, "last_modified": arch["last_modified"]})
        return [o for o in found if o["key"] not in self.delete_markers]

    def snapshot(self) -> dict:
        return {
            "name": self.name,
            "instance_id": self.instance_id,
            "hostname": self.hostname,
            "ec2": self.ec2,
            "has_public_ip": self.has_public_ip,
            "public_ip": self.public_ip,
            "ssm_ping": self.ssm_ping,
            "draining": self.draining,
            "provisioned": self.provisioned,
            "application": self.application,
            "backup": self.backup,
            "ready": self.ready,
            "ping": dict(self.ping),
            "mods": list(self.mods),
            "archives": [dict(a) for a in self.archives],
            "allowlist": [dict(e) for e in self.allowlist],
            "operators": [dict(e) for e in self.operators],
            "dns_ip": self.dns_ip,
            "command_mode": self.command_mode,
            "hold_ec2": self.hold_ec2,
            "launch_time": iso_rfc3339(self.launch_time) if self.launch_time else None,
            "pending_target": self.pending_target,
            "ec2_fault": self.ec2_fault,
            "ssm_fault": self.ssm_fault,
            "restored_key": self.restored_key,
            "objects": [o["key"] for o in self.objects()],
            "delete_markers": sorted(self.delete_markers),
        }


def default_worlds() -> dict[str, WorldState]:
    now = utc_now()
    return {
        "survival": WorldState(
            name="survival",
            instance_id="i-verify-survival",
            hostname="survival.mc.example.test",
            mods=list(DEFAULT_WORLD_MODS["survival"]),
            dns_id="11111111111111111111111111111111",
            archives=[
                {
                    "key": "instances/survival/crafty/20261129T120000Z.tar.gz",
                    "size": 1048576,
                    "last_modified": iso_z(now - dt.timedelta(hours=36)),
                    "sha256": "a" * 64,
                },
                {
                    "key": "instances/survival/crafty/20261130T010000Z.tar.gz",
                    "size": 2097152,
                    "last_modified": iso_z(now - dt.timedelta(hours=12)),
                    "sha256": "b" * 64,
                },
            ],
        ),
        "creative": WorldState(
            name="creative",
            instance_id="i-verify-creative",
            hostname="creative.mc.example.test",
            mods=list(DEFAULT_WORLD_MODS["creative"]),
            dns_id="22222222222222222222222222222222",
            archives=[
                {
                    "key": "instances/creative/crafty/20261129T180000Z.tar.gz",
                    "size": 524288,
                    "last_modified": iso_z(now - dt.timedelta(hours=24)),
                    "sha256": "c" * 64,
                },
            ],
        ),
        "adventure": WorldState(
            name="adventure",
            instance_id="i-verify-adventure",
            hostname="adventure.mc.example.test",
            mods=list(DEFAULT_WORLD_MODS["adventure"]),
            dns_id="33333333333333333333333333333333",
            archives=[
                {
                    "key": "instances/adventure/crafty/20261128T200000Z.tar.gz",
                    "size": 786432,
                    "last_modified": iso_z(now - dt.timedelta(hours=48)),
                    "sha256": "d" * 64,
                },
            ],
        ),
    }


class RuntimeQueue:
    """Thread-safe stand-in for AWS Lambda Runtime API (one per Lambda worker process)."""

    def __init__(self, name: str, function_name: str):
        self.name = name
        self.function_name = function_name
        self._pending: queue.Queue[dict] = queue.Queue()
        self._lock = threading.Lock()
        self._waiters: dict[str, dict] = {}
        self.init_error: dict | None = None

    def invoke(self, payload: bytes, *, synchronous: bool = True, timeout: float = 30.0) -> dict:
        req_id = str(uuid.uuid4())
        entry = {
            "id": req_id,
            "payload": payload,
            "event": threading.Event(),
            "status": None,
            "response": b"",
            "error": None,
        }
        if synchronous:
            with self._lock:
                self._waiters[req_id] = entry
        self._pending.put(entry)
        if not synchronous:
            return {"request_id": req_id, "queued": True}
        if not entry["event"].wait(timeout=timeout):
            with self._lock:
                self._waiters.pop(req_id, None)
            raise TimeoutError(f"{self.name} timed out after {timeout}s")
        with self._lock:
            self._waiters.pop(req_id, None)
        return {
            "request_id": req_id,
            "status": entry["status"],
            "response": entry["response"],
            "error": entry["error"],
        }

    def next_invocation(self, wait_timeout: float = 1.0) -> dict | None:
        try:
            return self._pending.get(timeout=wait_timeout)
        except queue.Empty:
            return None

    def complete(self, req_id: str, status: str, body: bytes) -> bool:
        with self._lock:
            entry = self._waiters.get(req_id)
        if entry is None:
            return False
        entry["status"] = status
        entry["response"] = body
        if status == "error":
            entry["error"] = body.decode("utf-8", errors="replace")
        entry["event"].set()
        return True


class StandinState:
    def __init__(self, launcher_bin: str, idlestop_bin: str, repo: Path, state_dir: Path, ttl: int):
        self.lock = threading.RLock()
        self.launcher_bin = launcher_bin
        self.idlestop_bin = idlestop_bin
        self.repo = repo
        self.state_dir = state_dir
        self.ttl = ttl
        self.started_at = time.time()
        self.deadline = self.started_at + ttl
        self.stop_event = threading.Event()
        self.worlds: dict[str, WorldState] = {}
        self.ssm_params: dict[str, dict] = {}
        self.commands: dict[str, dict] = {}
        self.single_ip_loopback = not all(can_bind_loopback_ip(ip, MINECRAFT_PORT) for ip in WORLD_LOOPBACK_IPS.values())
        self.mojang: dict = {}
        self.geyser: dict = {}
        self.faults: dict = {}
        self.requests: list[dict] = []
        self.pin_files: dict[str, bytes] = {}
        # The goal readings the host adapter stored (instances/<world>/readings/<stamp>.json), by object key.
        self.readings: dict[str, bytes] = {}
        self.procs: dict[str, dict] = {}
        self.ports: dict[str, int] = {}
        self.ca_crt: Path | None = None
        self.leaf_crt: Path | None = None
        self.leaf_key: Path | None = None
        self.runtimes = {
            "launcher": RuntimeQueue("launcher-lambda", "minecraft-verify-dev-launcher"),
            "launcher_async": RuntimeQueue("launcher-lambda-async", "minecraft-verify-dev-launcher"),
            "idlestop": RuntimeQueue("idlestop", "minecraft-verify-idle-stop"),
        }
        self.reset()

    def reset(self) -> None:
        with self.lock:
            self.worlds = default_worlds()
            for wname, w in self.worlds.items():
                w.public_ip = "127.0.0.1" if self.single_ip_loopback else WORLD_LOOPBACK_IPS[wname]
                w.ping = default_ping_state()
            self.ssm_params = {
                CF_TOKEN_PARAM: {
                    "Name": CF_TOKEN_PARAM,
                    "Value": "verify-minecraft-cf-token",
                    "Type": "SecureString",
                },
                MODS_PARAM: {"Name": MODS_PARAM, "Value": "{}", "Type": "String"},
                ALLOWLIST_PARAM: {"Name": ALLOWLIST_PARAM, "Value": "[]", "Type": "String"},
                OPERATORS_PARAM: {"Name": OPERATORS_PARAM, "Value": "{}", "Type": "String"},
            }
            for wname in WORLDS_ORDER:
                self.ssm_params[f"/minecraft/verify/dev/{wname}/launcher"] = {
                    "Name": f"/minecraft/verify/dev/{wname}/launcher",
                    "Value": "{}",
                    "Type": "String",
                }
                self.ssm_params[f"/minecraft/verify/dev/{wname}/idle-stop"] = {
                    "Name": f"/minecraft/verify/dev/{wname}/idle-stop",
                    "Value": "{}",
                    "Type": "String",
                }
            self.commands = {}
            self.mojang = {k: dict(v) for k, v in DEFAULT_MOJANG.items()}
            self.geyser = {
                k: {"xuid": v.get("xuid"), "link": dict(v.get("link", {})), "status": v.get("status"), "body": dict(v.get("body", {}))}
                for k, v in DEFAULT_GEYSER.items()
            }
            self.faults = {
                "mojang": None,
                "geyser": None,
                "cloudflare": None,
                "s3": None,
            }
            self.pin_files = {}
            self.readings = {}

    def record(self, service: str, op: str, target: str, status: int, details: dict | None = None) -> None:
        with self.lock:
            self.requests.append({
                "seq": len(self.requests) + 1,
                "ts": time.time(),
                "service": service,
                "op": op,
                "target": target,
                "status": status,
                "details": details or {},
            })

    def world_by_instance_id(self, iid: str) -> WorldState | None:
        for w in self.worlds.values():
            if w.instance_id == iid:
                return w
        return None

    def active_other_world_locked(self, name: str) -> WorldState | None:
        for other in self.worlds.values():
            if other.name != name and other.ec2 in ("pending", "running", "stopping"):
                return other
        return None

    @staticmethod
    def _sync_world_ping_locked(w: WorldState) -> None:
        if not w.ping.get("locked"):
            w.ping["mode"] = "up" if (w.ec2 == "running" and w.application == "running") else "down"

    def effective_ping_snapshot_locked(self) -> dict:
        running = [w for w in self.worlds.values() if w.ec2 == "running"]
        if len(running) == 1:
            return dict(running[0].ping)
        active = [w for w in self.worlds.values() if w.ec2 in ("pending", "running", "stopping")]
        if len(active) == 1:
            return dict(active[0].ping)
        return default_ping_state()

    def update_ping_locked(self, ping_upd: dict) -> None:
        upd = dict(ping_upd)
        target_world = upd.pop("world", None)
        if target_world is not None:
            w = self.worlds.get(target_world)
            if w is None:
                raise KeyError(f"unknown world {target_world}")
            w.ping.update(upd)
            return
        active = [w for w in self.worlds.values() if w.ec2 in ("pending", "running", "stopping")]
        if len(active) == 1:
            active[0].ping.update(upd)
            return
        if len(active) == 0:
            if upd.get("mode") == "down" and upd.get("locked") is False:
                for w in self.worlds.values():
                    w.ping.update(upd)
                return
            raise ConflictError("ping update requires an active world or explicit 'world'")
        raise ConflictError("multiple active worlds; specify 'world' to target one ping server")

    def advance_transitions_locked(self) -> None:
        now_mono = time.monotonic()
        for w in self.worlds.values():
            if w.pending_target and not w.hold_ec2 and now_mono >= w.pending_at:
                if w.pending_target == "running":
                    w.ec2 = "running"
                    if w.launch_time is None:
                        w.launch_time = utc_now()
                    if not w.ssm_fault:
                        w.ssm_ping = "Online"
                    w.draining = False
                    w.pending_target = None
                elif w.pending_target == "stopped":
                    w.ec2 = "stopped"
                    w.launch_time = None
                    w.ssm_ping = "ConnectionLost"
                    w.draining = False
                    w.application = "stopped"
                    w.ready = False
                    w.pending_target = None
            self._sync_world_ping_locked(w)

    def set_world(self, name: str, **updates) -> dict:
        with self.lock:
            w = self.worlds.get(name)
            if w is None:
                raise KeyError(f"unknown world {name}")
            if "ec2" in updates:
                ec2 = updates.pop("ec2")
                if self.single_ip_loopback and ec2 in ("pending", "running", "stopping"):
                    other = self.active_other_world_locked(name)
                    if other is not None:
                        raise ConflictError(
                            f"Single-IP loopback stand-in cannot mark '{name}' as {ec2} "
                            f"while '{other.name}' is {other.ec2} on 127.0.0.1:{MINECRAFT_PORT}"
                        )
                w.ec2 = ec2
                w.pending_target = None
                if ec2 == "running":
                    w.launch_time = w.launch_time or utc_now()
                    if not w.ssm_fault:
                        w.ssm_ping = "Online"
                elif ec2 == "stopped":
                    w.launch_time = None
                    w.ssm_ping = "ConnectionLost"
                    w.application = "stopped"
                    w.ready = False
                    w.draining = False
            if "ping_status" in updates:
                w.ssm_ping = updates.pop("ping_status")
            if "dns_ip" in updates:
                w.dns_ip = updates.pop("dns_ip")
            for k, v in updates.items():
                if hasattr(w, k):
                    setattr(w, k, v)
            self._sync_world_ping_locked(w)
            return w.snapshot()

    def set_idle_state(self, world_name: str, *, empty_minutes: int | None = None, blocked: str = "", clear: bool = False) -> dict:
        with self.lock:
            w = self.worlds[world_name]
            param_name = f"/minecraft/verify/dev/{world_name}/idle-stop"
            if clear:
                self.ssm_params.pop(param_name, None)
                return {"cleared": param_name}
            if w.launch_time is None:
                w.launch_time = utc_now()
            state_obj: dict = {"launch_time": iso_rfc3339(w.launch_time)}
            if empty_minutes is not None:
                idle_since = utc_now() - dt.timedelta(minutes=empty_minutes)
                state_obj["idle_since"] = iso_rfc3339(idle_since)
            if blocked:
                state_obj["blocked"] = blocked
            raw = json.dumps(state_obj)
            self.ssm_params[param_name] = {"Name": param_name, "Value": raw, "Type": "String"}
            return state_obj

    def execute_ssm_command(self, iid: str, doc_name: str, commands: list[str]) -> tuple[int, dict]:
        with self.lock:
            self.advance_transitions_locked()
            w = self.world_by_instance_id(iid)
            if w is None or doc_name != "AWS-RunShellScript":
                return 400, {"__type": "InvalidInstanceId", "message": "Invalid instance or document"}
            if w.ssm_fault == "send-error":
                return 400, {"__type": "InvalidInstanceId", "message": "Simulated SSM SendCommand error"}
            if w.ec2 != "running" or w.ssm_ping != "Online":
                return 400, {"__type": "InvalidInstanceId", "message": f"Instance {iid} is not connected to SSM"}

            script_text = "\n".join(commands)
            cmd_id = str(uuid.uuid4())

            if w.command_mode == "invocation-missing":
                self.commands[cmd_id] = {
                    "id": cmd_id,
                    "instance_id": iid,
                    "world": w.name,
                    "document": doc_name,
                    "status": "InvocationDoesNotExist",
                    "code": -1,
                    "stdout": "",
                    "stderr": "",
                }
                return 200, {"Command": {"CommandId": cmd_id, "InstanceIds": [iid], "DocumentName": doc_name, "Status": "Pending"}}

            if w.command_mode == "in-progress":
                self.commands[cmd_id] = {
                    "id": cmd_id,
                    "instance_id": iid,
                    "world": w.name,
                    "document": doc_name,
                    "status": "InProgress",
                    "code": -1,
                    "stdout": "",
                    "stderr": "",
                }
                return 200, {"Command": {"CommandId": cmd_id, "InstanceIds": [iid], "DocumentName": doc_name, "Status": "InProgress"}}

            if w.command_mode in ("fail", "timed-out"):
                status = "TimedOut" if w.command_mode == "timed-out" else "Failed"
                out = json.dumps({"error": f"simulated command {status}"})
                self.commands[cmd_id] = {
                    "id": cmd_id,
                    "instance_id": iid,
                    "world": w.name,
                    "document": doc_name,
                    "status": status,
                    "code": 1 if status == "Failed" else -1,
                    "stdout": out,
                    "stderr": out,
                }
                return 200, {"Command": {"CommandId": cmd_id, "InstanceIds": [iid], "DocumentName": doc_name, "Status": status}}

            decoded_files: dict[str, object] = {}
            for m in re.finditer(r"printf '%s' '([A-Za-z0-9+/=]*)' \| base64 -d > \"?\$([a-zA-Z0-9_]+)\"?", script_text):
                var_name = m.group(2)
                raw_b64 = m.group(1)
                try:
                    raw_bytes = base64.b64decode(raw_b64)
                    decoded_files[var_name] = json.loads(raw_bytes.decode("utf-8"))
                except Exception:
                    pass

            action_match = None
            for line in reversed(script_text.splitlines()):
                m = re.search(r"/usr/local/sbin/minecraft-instance\s+--config\s+\S+\s+(.+)$", line.strip())
                if m:
                    action_match = m.group(1)
                    break

            if action_match is None:
                return 400, {"__type": "InvalidCommand", "message": "Unrecognized remote shell command"}

            tokens = shlex.split(action_match)
            subcmd = tokens[0] if tokens else ""
            status = "Success"
            code = 0
            payload: dict = {}

            if subcmd == "host-status":
                payload = {
                    "draining": w.draining,
                    "instances": {
                        w.name: {
                            "instance": w.name,
                            "application": w.application,
                            "backup": w.backup,
                            "ready": w.ready,
                        }
                    },
                    "storage": {"size_bytes": 107374182400, "available_bytes": 53687091200, "used_percent": 50},
                }
            elif subcmd == "host-drain":
                if w.command_mode == "bad-drain":
                    payload = {
                        "draining": True,
                        "instances": {w.name: {"instance": w.name, "application": "running", "backup": "failed"}},
                    }
                else:
                    was_running = w.application == "running" or w.backup == "pending"
                    w.draining = True
                    w.application = "stopped"
                    w.ready = False
                    w.backup = "complete" if w.provisioned else "not-required"
                    if was_running and w.provisioned:
                        ts = compact_ts(utc_now())
                        key = f"instances/{w.name}/crafty/{ts}.tar.gz"
                        if all(a["key"] != key for a in w.archives):
                            w.archives.append({
                                "key": key,
                                "size": 2621440,
                                "last_modified": iso_z(utc_now()),
                                "sha256": "e" * 64,
                            })
                    self._sync_world_ping_locked(w)
                    payload = {
                        "draining": True,
                        "instances": {
                            w.name: {
                                "instance": w.name,
                                "application": w.application,
                                "backup": w.backup,
                            }
                        },
                    }
            elif subcmd == "start":
                if w.draining:
                    code = 1
                    status = "Failed"
                    payload = {"error": "host is draining"}
                else:
                    for tok in tokens[1:]:
                        if tok.startswith("--mods="):
                            raw_mods = tok.split("=", 1)[1]
                            w.mods = [m for m in raw_mods.split(",") if m]
                    if isinstance(decoded_files.get("allowlist"), list):
                        w.allowlist = list(decoded_files["allowlist"])  # type: ignore[arg-type]
                    if isinstance(decoded_files.get("ops"), list):
                        w.operators = list(decoded_files["ops"])  # type: ignore[arg-type]
                    w.provisioned = True
                    w.application = "running"
                    w.backup = "pending"
                    w.ready = True
                    self._sync_world_ping_locked(w)
                    payload = {
                        "instance": w.name,
                        "application": "running",
                        "backup": "pending",
                        "ready": True,
                        "storage": {"size_bytes": 107374182400, "available_bytes": 53687091200, "used_percent": 50},
                    }
            elif subcmd == "restore":
                key = ""
                for idx, tok in enumerate(tokens):
                    if tok == "--key" and idx + 1 < len(tokens):
                        key = tokens[idx + 1]
                exists = any(o["key"] == key for o in w.objects())
                if not exists or w.draining or not w.provisioned:
                    code = 1
                    status = "Failed"
                    payload = {"error": "archive missing or host unable to restore"}
                else:
                    w.backup = "complete"
                    w.restored_key = key
                    payload = {"instance": w.name, "restored": key, "replaced": None}
            elif subcmd in ("allowlist", "operator"):
                op = tokens[2] if len(tokens) > 2 else ""
                edition = "java"
                for idx, tok in enumerate(tokens):
                    if tok == "--edition" and idx + 1 < len(tokens):
                        edition = tokens[idx + 1]
                player = decoded_files.get("player")
                if w.draining or w.application != "running" or not w.ready:
                    code = 1
                    status = "Failed"
                    payload = {"error": f"{subcmd} changes require a running, ready server"}
                elif not isinstance(player, dict):
                    code = 1
                    status = "Failed"
                    payload = {"error": "missing player payload"}
                else:
                    target_list = w.allowlist if subcmd == "allowlist" else w.operators
                    key_name = "allowlist" if subcmd == "allowlist" else "operators"
                    changed, result_word = self._apply_access_list(
                        target_list,
                        op,
                        edition,
                        player,
                        allow_by_name=(subcmd == "allowlist"),
                    )
                    payload = {
                        "instance": w.name,
                        "edition": edition,
                        "operation": op,
                        key_name: result_word if changed is None else ("updated" if changed else "unchanged"),
                    }
            else:
                return 400, {"__type": "InvalidCommand", "message": f"Unsupported subcommand: {subcmd}"}

            out_str = json.dumps(payload, sort_keys=True)
            self.commands[cmd_id] = {
                "id": cmd_id,
                "instance_id": iid,
                "world": w.name,
                "document": doc_name,
                "status": status,
                "code": code,
                "stdout": out_str,
                "stderr": "" if code == 0 else out_str,
            }
            return 200, {"Command": {"CommandId": cmd_id, "InstanceIds": [iid], "DocumentName": doc_name, "Status": "InProgress"}}

    @staticmethod
    def _apply_access_list(entries: list[dict], op: str, edition: str, player: dict, *, allow_by_name: bool) -> tuple[bool | None, str]:
        uuid_val = player.get("uuid")
        name_val = player.get("name", "")
        if not uuid_val and allow_by_name and op == "remove" and edition == "java":
            before = len(entries)
            kept = [e for e in entries if str(e.get("name", "")).lower() != str(name_val).lower()]
            if len(kept) == before:
                return None, "not-listed"
            entries[:] = kept
            return True, "updated"
        idx = next((i for i, e in enumerate(entries) if e.get("uuid") == uuid_val), None)
        if op == "add":
            if idx is not None:
                if name_val and entries[idx].get("name") != name_val:
                    entries[idx]["name"] = name_val
                    return True, "updated"
                return False, "unchanged"
            new_entry = {"uuid": uuid_val, "name": name_val}
            entries.append(new_entry)
            return True, "updated"
        if op == "remove":
            if idx is None:
                return False, "unchanged"
            entries.pop(idx)
            return True, "updated"
        return False, "unchanged"


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def send_json(handler: http.server.BaseHTTPRequestHandler, status: int, body: object, content_type: str = "application/json") -> None:
    raw = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(raw)))
    handler.send_header("Connection", "close")
    handler.end_headers()
    handler.wfile.write(raw)


def send_xml(handler: http.server.BaseHTTPRequestHandler, status: int, xml_body: str) -> None:
    raw = xml_body.encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "text/xml; charset=utf-8")
    handler.send_header("Content-Length", str(len(raw)))
    handler.send_header("Connection", "close")
    handler.end_headers()
    handler.wfile.write(raw)


def read_http_body(handler: http.server.BaseHTTPRequestHandler) -> bytes:
    te = (handler.headers.get("Transfer-Encoding") or "").lower()
    if "chunked" in te:
        chunks: list[bytes] = []
        while True:
            size_line = handler.rfile.readline(65536)
            if not size_line:
                break
            size_hex = size_line.split(b";", 1)[0].strip()
            if not size_hex:
                continue
            chunk_len = int(size_hex, 16)
            if chunk_len == 0:
                while True:
                    trailer = handler.rfile.readline(65536)
                    if not trailer or trailer in (b"\r\n", b"\n"):
                        break
                break
            chunks.append(handler.rfile.read(chunk_len))
            handler.rfile.readline(4)
        return b"".join(chunks)
    length = int(handler.headers.get("Content-Length") or "0")
    if length <= 0:
        return b""
    return handler.rfile.read(length)


def make_aws_handler(state: StandinState):
    class AWSAndProxyHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args) -> None:
            pass

        def _read_body(self) -> bytes:
            return read_http_body(self)

        def do_HEAD(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            self._handle_s3("HEAD", parsed, b"")

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path.startswith("/client/v4/"):
                self._handle_external("api.cloudflare.com", "GET", parsed, b"")
                return
            self._handle_s3("GET", parsed, b"")

        def do_DELETE(self) -> None:
            self._handle_s3("DELETE", urllib.parse.urlparse(self.path), b"")

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            body = self._read_body()
            amz_target = self.headers.get("X-Amz-Target", "")
            if amz_target.startswith("AmazonSSM."):
                self._handle_ssm(amz_target.split(".", 1)[1], body)
                return
            if parsed.path.startswith("/2015-03-31/functions/"):
                self._handle_lambda_invoke(parsed, body)
                return
            ct = self.headers.get("Content-Type", "")
            if "application/x-www-form-urlencoded" in ct or parsed.path == "/":
                self._handle_ec2(body)
                return
            send_json(self, 404, {"error": f"Unhandled POST {parsed.path}"})

        def do_CONNECT(self) -> None:
            host, _, port_str = self.path.partition(":")
            host = host.lower()
            port = int(port_str or "443")
            if host not in ALLOWED_EXTERNAL_HOSTS or port != 443:
                state.record("proxy", "BLOCKED", f"{host}:{port}", 403)
                self.send_response(403, "Blocked by verify-minecraft stand-in")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            self.wfile.flush()
            self.close_connection = True
            ctx = server_ssl_context(state.leaf_crt, state.leaf_key)
            tls_sock = ctx.wrap_socket(self.connection, server_side=True)
            tls_sock.settimeout(15.0)
            try:
                self._serve_tunneled_https(tls_sock, host)
            finally:
                try:
                    tls_sock.close()
                except OSError:
                    pass

        def _serve_tunneled_https(self, sock: ssl.SSLSocket, host: str) -> None:
            rfile = sock.makefile("rb")
            wfile = sock.makefile("wb")
            try:
                while True:
                    req_line = rfile.readline(65536)
                    if not req_line:
                        break
                    parts = req_line.decode("latin-1").strip().split(" ", 2)
                    if len(parts) < 2:
                        break
                    method, raw_path = parts[0], parts[1]
                    headers: dict[str, str] = {}
                    while True:
                        hline = rfile.readline(65536)
                        if not hline or hline in (b"\r\n", b"\n"):
                            break
                        k, _, v = hline.decode("latin-1").partition(":")
                        headers[k.strip().lower()] = v.strip()
                    clen = int(headers.get("content-length") or "0")
                    body = rfile.read(clen) if clen > 0 else b""
                    parsed = urllib.parse.urlparse(raw_path)
                    status, resp_headers, resp_body = self._dispatch_external(host, method, parsed, body, headers)
                    reason = http.HTTPStatus(status).phrase if status in [s.value for s in http.HTTPStatus] else "OK"
                    lines = [f"HTTP/1.1 {status} {reason}"]
                    resp_headers.setdefault("Content-Type", "application/json")
                    resp_headers["Content-Length"] = str(len(resp_body))
                    resp_headers["Connection"] = "close"
                    for hk, hv in resp_headers.items():
                        lines.append(f"{hk}: {hv}")
                    wfile.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + resp_body)
                    wfile.flush()
                    break
            except (OSError, ValueError):
                pass
            finally:
                try:
                    rfile.close()
                    wfile.close()
                except OSError:
                    pass

        def _dispatch_external(self, host: str, method: str, parsed: urllib.parse.ParseResult, body: bytes, req_headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
            with state.lock:
                if host == "api.cloudflare.com":
                    fault = state.faults.get("cloudflare")
                    if fault:
                        code = int(fault)
                        state.record("cloudflare", method, parsed.path, code)
                        return code, {}, json.dumps({"success": False, "errors": [{"code": code, "message": "simulated cloudflare fault"}]}).encode("utf-8")
                    if req_headers.get("authorization") != "Bearer verify-minecraft-cf-token":
                        state.record("cloudflare", method, parsed.path, 401)
                        return 401, {}, json.dumps({"success": False, "errors": [{"code": 10000, "message": "Invalid token"}]}).encode("utf-8")
                    qs = urllib.parse.parse_qs(parsed.query)
                    zone_prefix = f"/client/v4/zones/{CF_ZONE_ID}/dns_records"
                    if method == "GET" and parsed.path == zone_prefix:
                        wanted = (qs.get("name.exact") or qs.get("name") or [""])[0]
                        results = []
                        for w in state.worlds.values():
                            if not wanted or w.hostname == wanted:
                                results.append({
                                    "id": w.dns_id,
                                    "type": "A",
                                    "name": w.hostname,
                                    "content": w.dns_ip,
                                    "ttl": 60,
                                    "proxied": False,
                                })
                        state.record("cloudflare", "GET_DNS", wanted or "*", 200, {"records": results})
                        return 200, {}, json.dumps({"success": True, "errors": [], "messages": [], "result": results}).encode("utf-8")
                    if method in ("PATCH", "PUT") and parsed.path.startswith(zone_prefix + "/"):
                        rec_id = parsed.path.rsplit("/", 1)[1]
                        req_json = json.loads(body.decode("utf-8"))
                        for w in state.worlds.values():
                            if w.dns_id == rec_id:
                                w.dns_ip = req_json.get("content", w.dns_ip)
                                res_obj = {
                                    "id": w.dns_id,
                                    "type": "A",
                                    "name": w.hostname,
                                    "content": w.dns_ip,
                                    "ttl": req_json.get("ttl", 60),
                                    "proxied": False,
                                }
                                state.record("cloudflare", "PATCH_DNS", w.hostname, 200, {"content": w.dns_ip})
                                return 200, {}, json.dumps({"success": True, "errors": [], "messages": [], "result": res_obj}).encode("utf-8")
                        state.record("cloudflare", method, parsed.path, 404)
                        return 404, {}, json.dumps({"success": False, "errors": [{"code": 81044, "message": "Record does not exist"}]}).encode("utf-8")
                    if method == "POST" and parsed.path == zone_prefix:
                        req_json = json.loads(body.decode("utf-8"))
                        name = req_json.get("name", "")
                        for w in state.worlds.values():
                            if w.hostname == name:
                                w.dns_ip = req_json.get("content", w.dns_ip)
                                res_obj = {"id": w.dns_id, "type": "A", "name": w.hostname, "content": w.dns_ip, "ttl": 60, "proxied": False}
                                state.record("cloudflare", "POST_DNS", name, 200, {"content": w.dns_ip})
                                return 200, {}, json.dumps({"success": True, "errors": [], "messages": [], "result": res_obj}).encode("utf-8")
                    return 404, {}, json.dumps({"success": False, "errors": [{"code": 1000, "message": "Not found"}]}).encode("utf-8")

                if host == "api.mojang.com":
                    fault = state.faults.get("mojang")
                    if fault:
                        code = int(fault)
                        state.record("mojang", method, parsed.path, code)
                        return code, {}, json.dumps({"errorMessage": "simulated mojang outage"}).encode("utf-8")
                    prefix = "/users/profiles/minecraft/"
                    if method == "GET" and parsed.path.startswith(prefix):
                        raw_name = urllib.parse.unquote(parsed.path[len(prefix):])
                        prof = state.mojang.get(raw_name.lower())
                        if prof is None:
                            state.record("mojang", "LOOKUP", raw_name, 404)
                            return 404, {}, json.dumps({"errorMessage": f"Couldn't find any profile with name {raw_name}"}).encode("utf-8")
                        if prof.get("status"):
                            code = int(prof["status"])
                            state.record("mojang", "LOOKUP", raw_name, code)
                            return code, {}, json.dumps(prof.get("body", {})).encode("utf-8")
                        state.record("mojang", "LOOKUP", raw_name, 200, prof)
                        return 200, {}, json.dumps({"id": prof["id"], "name": prof["name"]}).encode("utf-8")
                    return 404, {}, b"{}"

                if host == "api.geysermc.org":
                    fault = state.faults.get("geyser")
                    if fault:
                        code = int(fault)
                        state.record("geyser", method, parsed.path, code)
                        return code, {}, json.dumps({"message": "simulated geyser outage"}).encode("utf-8")
                    if method == "GET" and parsed.path.startswith("/v2/xbox/xuid/"):
                        gt = urllib.parse.unquote(parsed.path[len("/v2/xbox/xuid/"):])
                        entry = state.geyser.get(gt.lower())
                        if entry is None:
                            state.record("geyser", "XUID", gt, 404)
                            return 404, {}, json.dumps({"message": "Xbox user not found"}).encode("utf-8")
                        if entry.get("status"):
                            code = int(entry["status"])
                            state.record("geyser", "XUID", gt, code)
                            return code, {}, json.dumps(entry.get("body", {})).encode("utf-8")
                        state.record("geyser", "XUID", gt, 200, {"xuid": entry["xuid"]})
                        return 200, {}, json.dumps({"xuid": entry["xuid"]}).encode("utf-8")
                    if method == "GET" and parsed.path.startswith("/v2/link/bedrock/"):
                        xuid_str = parsed.path[len("/v2/link/bedrock/"):]
                        for entry in state.geyser.values():
                            if str(entry.get("xuid")) == xuid_str and not entry.get("status"):
                                link = entry.get("link") or {}
                                state.record("geyser", "LINK", xuid_str, 200, link)
                                return 200, {}, json.dumps(link).encode("utf-8")
                        state.record("geyser", "LINK", xuid_str, 404)
                        return 404, {}, json.dumps({"message": "Not found"}).encode("utf-8")
                    return 404, {}, b"{}"

                return 403, {}, b"{}"

        def _handle_external(self, host: str, method: str, parsed: urllib.parse.ParseResult, body: bytes) -> None:
            status, headers, raw = self._dispatch_external(host, method, parsed, body, {k.lower(): v for k, v in self.headers.items()})
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)

        def _handle_ec2(self, body: bytes) -> None:
            params = urllib.parse.parse_qs(body.decode("utf-8"))
            action = (params.get("Action") or [""])[0]
            with state.lock:
                state.advance_transitions_locked()
                if action == "DescribeInstances":
                    wanted_ids: list[str] = []
                    for k, v in sorted(params.items()):
                        if k.startswith("InstanceId."):
                            wanted_ids.extend(v)
                    for i in range(1, 20):
                        fname = (params.get(f"Filter.{i}.Name") or [""])[0]
                        if fname == "instance-id":
                            for k, v in sorted(params.items()):
                                if k.startswith(f"Filter.{i}.Value."):
                                    wanted_ids.extend(v)
                    selected: list[WorldState] = []
                    if wanted_ids:
                        for iid in wanted_ids:
                            w = state.world_by_instance_id(iid)
                            if w is None:
                                state.record("ec2", action, iid, 400)
                                send_xml(
                                    self,
                                    400,
                                    f"<Response><Errors><Error><Code>InvalidInstanceID.NotFound</Code><Message>The instance ID '{xmlutils.escape(iid)}' does not exist</Message></Error></Errors><RequestID>req-ec2</RequestID></Response>",
                                )
                                return
                            selected.append(w)
                    else:
                        selected = [state.worlds[name] for name in WORLDS_ORDER]
                    items_xml = []
                    for w in selected:
                        if w.ec2_fault == "describe-error":
                            state.record("ec2", action, w.instance_id, 500)
                            send_xml(self, 500, "<Response><Errors><Error><Code>InternalError</Code><Message>Simulated EC2 error</Message></Error></Errors><RequestID>req-ec2</RequestID></Response>")
                            return
                        code = {"pending": 0, "running": 16, "shutting-down": 32, "terminated": 48, "stopping": 64, "stopped": 80}.get(w.ec2, 80)
                        ip_xml = f"<ipAddress>{xmlutils.escape(w.public_ip)}</ipAddress>" if (w.ec2 == "running" and w.has_public_ip) else ""
                        lt_xml = f"<launchTime>{iso_z(w.launch_time)}</launchTime>" if w.launch_time else ""
                        items_xml.append(
                            f"<item><instanceId>{xmlutils.escape(w.instance_id)}</instanceId>"
                            f"<instanceState><code>{code}</code><name>{xmlutils.escape(w.ec2)}</name></instanceState>"
                            f"{ip_xml}{lt_xml}</item>"
                        )
                    state.record("ec2", action, ",".join(w.instance_id for w in selected), 200)
                    send_xml(
                        self,
                        200,
                        '<DescribeInstancesResponse xmlns="http://ec2.amazonaws.com/doc/2016-11-15/">'
                        "<requestId>req-ec2</requestId><reservationSet><item><reservationId>r-verify</reservationId>"
                        "<ownerId>123456789012</ownerId><groupSet/><instancesSet>"
                        + "".join(items_xml)
                        + "</instancesSet></item></reservationSet></DescribeInstancesResponse>",
                    )
                    return

                if action in ("StartInstances", "StopInstances"):
                    iid = (params.get("InstanceId.1") or [""])[0]
                    w = state.world_by_instance_id(iid)
                    if w is None:
                        state.record("ec2", action, iid, 400)
                        send_xml(self, 400, "<Response><Errors><Error><Code>InvalidInstanceID.NotFound</Code><Message>Not found</Message></Error></Errors><RequestID>req-ec2</RequestID></Response>")
                        return
                    prev_state = w.ec2
                    prev_code = {"pending": 0, "running": 16, "stopping": 64, "stopped": 80}.get(prev_state, 80)
                    if action == "StartInstances":
                        other = state.active_other_world_locked(w.name) if state.single_ip_loopback else None
                        if other is not None:
                            state.record("ec2", action, iid, 400, {"conflict_world": other.name})
                            send_xml(
                                self,
                                400,
                                "<Response><Errors><Error><Code>InsufficientInstanceCapacity</Code>"
                                f"<Message>Single-IP loopback stand-in cannot start '{xmlutils.escape(w.name)}' while '{xmlutils.escape(other.name)}' is {xmlutils.escape(other.ec2)} on 127.0.0.1:{MINECRAFT_PORT}</Message>"
                                "</Error></Errors><RequestID>req-ec2</RequestID></Response>",
                            )
                            return
                        if w.ec2_fault == "start-error" or prev_state in ("stopping", "shutting-down", "terminated"):
                            state.record("ec2", action, iid, 400)
                            send_xml(self, 400, "<Response><Errors><Error><Code>IncorrectInstanceState</Code><Message>Cannot start instance</Message></Error></Errors><RequestID>req-ec2</RequestID></Response>")
                            return
                        if prev_state == "stopped":
                            w.ec2 = "pending"
                            w.pending_target = "running"
                            w.pending_at = time.monotonic() + 0.02
                            curr_name, curr_code = "pending", 0
                        else:
                            curr_name, curr_code = prev_state, prev_code
                        tag = "StartInstancesResponse"
                    else:
                        if w.ec2_fault == "stop-error" or prev_state in ("stopped", "terminated"):
                            state.record("ec2", action, iid, 400)
                            send_xml(self, 400, "<Response><Errors><Error><Code>IncorrectInstanceState</Code><Message>Cannot stop instance</Message></Error></Errors><RequestID>req-ec2</RequestID></Response>")
                            return
                        if prev_state in ("running", "pending"):
                            w.ec2 = "stopping"
                            w.pending_target = "stopped"
                            w.pending_at = time.monotonic() + 0.02
                            curr_name, curr_code = "stopping", 64
                        else:
                            curr_name, curr_code = prev_state, prev_code
                        tag = "StopInstancesResponse"
                    state.record("ec2", action, iid, 200, {"prev": prev_state, "curr": curr_name})
                    send_xml(
                        self,
                        200,
                        f'<{tag} xmlns="http://ec2.amazonaws.com/doc/2016-11-15/">'
                        "<requestId>req-ec2</requestId><instancesSet><item>"
                        f"<instanceId>{xmlutils.escape(iid)}</instanceId>"
                        f"<currentState><code>{curr_code}</code><name>{curr_name}</name></currentState>"
                        f"<previousState><code>{prev_code}</code><name>{prev_state}</name></previousState>"
                        f"</item></instancesSet></{tag}>",
                    )
                    return

                send_xml(self, 400, f"<Response><Errors><Error><Code>InvalidAction</Code><Message>Unknown EC2 action {xmlutils.escape(action)}</Message></Error></Errors><RequestID>req-ec2</RequestID></Response>")

        def _handle_ssm(self, op: str, body: bytes) -> None:
            req = json.loads(body.decode("utf-8") or "{}")
            ct = "application/x-amz-json-1.1"
            with state.lock:
                state.advance_transitions_locked()
                if op == "GetParameter":
                    name = req.get("Name", "")
                    param = state.ssm_params.get(name)
                    if param is None:
                        state.record("ssm", op, name, 400)
                        send_json(self, 400, {"__type": "ParameterNotFound", "message": f"Parameter {name} not found."}, ct)
                        return
                    state.record("ssm", op, name, 200)
                    send_json(self, 200, {"Parameter": dict(param)}, ct)
                    return

                if op == "PutParameter":
                    name = req.get("Name", "")
                    val = req.get("Value", "")
                    ptype = req.get("Type") or state.ssm_params.get(name, {}).get("Type", "String")
                    state.ssm_params[name] = {"Name": name, "Value": val, "Type": ptype}
                    state.record("ssm", op, name, 200)
                    send_json(self, 200, {"Version": 1}, ct)
                    return

                if op == "DescribeInstanceInformation":
                    wanted: list[str] = []
                    for f in req.get("Filters") or []:
                        if f.get("Key") == "InstanceIds":
                            wanted.extend(f.get("Values") or [])
                    if not wanted:
                        wanted = [w.instance_id for w in state.worlds.values()]
                    infos = []
                    for iid in wanted:
                        w = state.world_by_instance_id(iid)
                        if w is None or w.ssm_ping == "absent":
                            continue
                        infos.append({
                            "InstanceId": iid,
                            "PingStatus": w.ssm_ping,
                            "LastPingDateTime": time.time(),
                            "PlatformType": "Linux",
                            "ResourceType": "EC2Instance",
                        })
                    state.record("ssm", op, ",".join(wanted), 200)
                    send_json(self, 200, {"InstanceInformationList": infos}, ct)
                    return

                if op == "SendCommand":
                    iids = req.get("InstanceIds") or []
                    iid = iids[0] if iids else ""
                    doc = req.get("DocumentName", "")
                    cmds = (req.get("Parameters") or {}).get("commands") or []
                    status_code, resp = state.execute_ssm_command(iid, doc, cmds)
                    state.record("ssm", op, iid, status_code, {"command_id": resp.get("Command", {}).get("CommandId")})
                    send_json(self, status_code, resp, ct)
                    return

                if op == "GetCommandInvocation":
                    cmd_id = req.get("CommandId", "")
                    iid = req.get("InstanceId", "")
                    cmd = state.commands.get(cmd_id)
                    if cmd is None or cmd["instance_id"] != iid or cmd["status"] == "InvocationDoesNotExist":
                        state.record("ssm", op, f"{cmd_id}/{iid}", 400)
                        send_json(self, 400, {"__type": "InvocationDoesNotExist", "message": "Invocation does not exist"}, ct)
                        return
                    state.record("ssm", op, f"{cmd_id}/{iid}", 200, {"status": cmd["status"], "code": cmd["code"]})
                    send_json(
                        self,
                        200,
                        {
                            "CommandId": cmd_id,
                            "InstanceId": iid,
                            "DocumentName": cmd["document"],
                            "Status": cmd["status"],
                            "StatusDetails": cmd["status"],
                            "ResponseCode": cmd["code"],
                            "StandardOutputContent": cmd["stdout"],
                            "StandardErrorContent": cmd["stderr"],
                        },
                        ct,
                    )
                    return

                send_json(self, 400, {"__type": "UnknownOperationException", "message": f"Unsupported SSM op {op}"}, ct)

        def _handle_s3(self, method: str, parsed: urllib.parse.ParseResult, _body: bytes) -> None:
            path = parsed.path.lstrip("/")
            bucket, _, key = path.partition("/")
            with state.lock:
                if state.faults.get("s3") == "500":
                    state.record("s3", method, parsed.path, 500)
                    send_xml(self, 500, "<Error><Code>InternalError</Code><Message>Simulated S3 error</Message></Error>")
                    return
                if bucket != BACKUP_BUCKET:
                    state.record("s3", method, parsed.path, 404)
                    send_xml(self, 404, "<Error><Code>NoSuchBucket</Code><Message>Bucket not found</Message></Error>")
                    return

                if method == "GET" and not key:
                    qs = urllib.parse.parse_qs(parsed.query)
                    prefix = (qs.get("prefix") or [""])[0]
                    max_keys = int((qs.get("max-keys") or ["1000"])[0])
                    token = (qs.get("continuation-token") or [""])[0]
                    all_objs = []
                    for w in state.worlds.values():
                        all_objs.extend(o for o in w.objects() if o["key"].startswith(prefix))
                    for name, payload in state.readings.items():
                        if name.startswith(prefix):
                            all_objs.append({"key": name, "size": len(payload), "last_modified": iso_z(utc_now())})
                    all_objs.sort(key=lambda o: o["key"])
                    start_idx = int(token) if token.isdigit() else 0
                    page = all_objs[start_idx : start_idx + max_keys]
                    truncated = (start_idx + max_keys) < len(all_objs)
                    next_tok = f"<NextContinuationToken>{start_idx + max_keys}</NextContinuationToken>" if truncated else ""
                    contents = "".join(
                        f"<Contents><Key>{xmlutils.escape(o['key'])}</Key>"
                        f"<LastModified>{xmlutils.escape(o['last_modified'])}</LastModified>"
                        f"<Size>{o['size']}</Size></Contents>"
                        for o in page
                    )
                    state.record("s3", "ListObjectsV2", prefix or "*", 200, {"count": len(page)})
                    send_xml(
                        self,
                        200,
                        '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                        f"<Name>{xmlutils.escape(bucket)}</Name><Prefix>{xmlutils.escape(prefix)}</Prefix>"
                        f"<KeyCount>{len(page)}</KeyCount><MaxKeys>{max_keys}</MaxKeys>"
                        f"<IsTruncated>{'true' if truncated else 'false'}</IsTruncated>{next_tok}{contents}</ListBucketResult>",
                    )
                    return

                if method == "HEAD" and key:
                    if state.faults.get("s3") == "head-missing":
                        state.record("s3", "HeadObject", key, 404)
                        self.send_response(404)
                        self.send_header("Content-Length", "0")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        return
                    for w in state.worlds.values():
                        if key in w.delete_markers:
                            continue
                        for arch in w.archives:
                            if arch["key"] == key:
                                state.record("s3", "HeadObject", key, 200)
                                self.send_response(200)
                                self.send_header("Content-Length", str(arch["size"]))
                                self.send_header("Last-Modified", http_date(utc_now()))
                                self.send_header("ETag", f'"{arch["sha256"][:32]}"')
                                self.send_header("Connection", "close")
                                self.end_headers()
                                return
                            if arch.get("sha256") and (arch["key"] + ".sha256") == key:
                                state.record("s3", "HeadObject", key, 200)
                                self.send_response(200)
                                self.send_header("Content-Length", "65")
                                self.send_header("Last-Modified", http_date(utc_now()))
                                self.send_header("Connection", "close")
                                self.end_headers()
                                return
                    state.record("s3", "HeadObject", key, 404)
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    return

                if method == "GET" and key:
                    key = urllib.parse.unquote(key)
                    if not re.fullmatch(r"instances/[a-z0-9-]+/readings/[0-9]{8}T[0-9]{6}Z\.json", key):
                        state.record("s3", "GetObject", key, 403, {"refused": True})
                        send_xml(self, 403, "<Error><Code>AccessDenied</Code><Message>Access Denied</Message></Error>")
                        return
                    if state.faults.get("s3") == "reading-denied":
                        state.record("s3", "GetObject", key, 403)
                        send_xml(self, 403, "<Error><Code>AccessDenied</Code><Message>Access Denied</Message></Error>")
                        return
                    stored = state.readings.get(key)
                    if stored is None:
                        state.record("s3", "GetObject", key, 404)
                        send_xml(self, 404, "<Error><Code>NoSuchKey</Code><Message>The specified key does not exist.</Message></Error>")
                        return
                    state.record("s3", "GetObject", key, 200, {"size": len(stored)})
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(stored)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(stored)
                    return

                if method == "DELETE" and key:
                    key = urllib.parse.unquote(key)
                    versioned = "versionId" in urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
                    op = "DeleteObjectVersion" if versioned else "DeleteObject"
                    kept = re.fullmatch(r"instances/([a-z0-9-]+)/crafty/keep/.+", key)
                    outside_launcher_role = versioned or kept is None or kept[1] not in state.worlds
                    if outside_launcher_role or (state.faults.get("s3") == "checksum-delete-denied" and key.endswith(".sha256")):
                        state.record("s3", op, key, 403, {"refused": True} if outside_launcher_role else None)
                        send_xml(self, 403, "<Error><Code>AccessDenied</Code><Message>Access Denied</Message></Error>")
                        return
                    state.worlds[kept[1]].delete_markers.add(key)
                    state.record("s3", op, key, 204)
                    self.send_response(204)
                    self.send_header("x-amz-delete-marker", "true")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    return

                send_xml(self, 400, "<Error><Code>InvalidRequest</Code><Message>Unsupported S3 request</Message></Error>")

        def _handle_lambda_invoke(self, parsed: urllib.parse.ParseResult, body: bytes) -> None:
            inv_type = self.headers.get("X-Amz-Invocation-Type", "RequestResponse")
            fn_part = parsed.path[len("/2015-03-31/functions/"):].split("/", 1)[0]
            state.record("lambda", f"Invoke({inv_type})", fn_part, 202 if inv_type == "Event" else 200)
            if inv_type == "Event":
                state.runtimes["launcher_async"].invoke(body, synchronous=False)
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                return
            res = state.runtimes["launcher"].invoke(body, synchronous=True, timeout=30.0)
            status = 200 if res["status"] == "response" else 500
            send_json(self, status, res["response"])

    return AWSAndProxyHandler


def make_runtime_handler(runtime: RuntimeQueue, state: StandinState):
    class LambdaRuntimeHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args) -> None:
            pass

        def _read_body(self) -> bytes:
            return read_http_body(self)

        def do_GET(self) -> None:
            if self.path == "/2018-06-01/runtime/invocation/next":
                while not state.stop_event.is_set():
                    item = runtime.next_invocation(wait_timeout=0.5)
                    if item is not None:
                        deadline_ms = int((time.time() + 300) * 1000)
                        self.send_response(200)
                        self.send_header("Lambda-Runtime-Aws-Request-Id", item["id"])
                        self.send_header(
                            "Lambda-Runtime-Invoked-Function-Arn",
                            f"arn:aws:lambda:us-west-2:123456789012:function:{runtime.function_name}",
                        )
                        self.send_header("Lambda-Runtime-Deadline-Ms", str(deadline_ms))
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(item["payload"])))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(item["payload"])
                        return
                self.send_response(503)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            send_json(self, 404, {"error": f"unknown runtime GET {self.path}"})

        def do_POST(self) -> None:
            body = self._read_body()
            m = re.fullmatch(r"/2018-06-01/runtime/invocation/([^/]+)/(response|error)", self.path)
            if m:
                req_id, kind = m.group(1), m.group(2)
                runtime.complete(req_id, kind, body)
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                return
            if self.path == "/2018-06-01/runtime/init/error":
                runtime.init_error = json.loads(body.decode("utf-8", errors="replace") or "{}")
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            send_json(self, 404, {"error": f"unknown runtime POST {self.path}"})

    return LambdaRuntimeHandler


def make_pins_handler(state: StandinState):
    class PinsHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args) -> None:
            pass

        def do_GET(self) -> None:
            with state.lock:
                data = state.pin_files.get(self.path)
            if data is None:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(data)

    return PinsHandler


def make_control_handler(state: StandinState):
    class ControlHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args) -> None:
            pass

        def _read_json(self) -> dict:
            raw = read_http_body(self) or b"{}"
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/__control/health":
                with state.lock:
                    proc_health = {
                        name: {"pid": info["pid"], "alive": info["popen"].poll() is None, "start_time": info["start_time"]}
                        for name, info in state.procs.items()
                    }
                    data = {
                        "ok": all(p["alive"] for p in proc_health.values()),
                        "ports": dict(state.ports),
                        "ttl_remaining_sec": max(0, int(state.deadline - time.time())),
                        "procs": proc_health,
                    }
                send_json(self, 200, data)
                return

            if parsed.path == "/__control/state":
                with state.lock:
                    state.advance_transitions_locked()
                    data = {
                        "worlds": {name: state.worlds[name].snapshot() for name in WORLDS_ORDER},
                        "ssm_params": dict(state.ssm_params),
                        "ping": state.effective_ping_snapshot_locked(),
                        "ping_isolation": "single-ip" if state.single_ip_loopback else "per-world-ip",
                        "mojang": dict(state.mojang),
                        "geyser": dict(state.geyser),
                        "faults": dict(state.faults),
                        "ports": dict(state.ports),
                        "readings": sorted(state.readings),
                    }
                send_json(self, 200, data)
                return

            if parsed.path == "/__control/requests":
                qs = urllib.parse.parse_qs(parsed.query)
                since = int((qs.get("since") or ["0"])[0])
                with state.lock:
                    rows = [r for r in state.requests if r["seq"] > since]
                send_json(self, 200, {"requests": rows, "total": len(state.requests)})
                return

            send_json(self, 404, {"error": f"Unknown GET {parsed.path}"})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            body = self._read_json()

            if parsed.path == "/__control/state":
                try:
                    with state.lock:
                        if body.get("reset"):
                            state.reset()
                        if "world" in body and isinstance(body.get("updates"), dict):
                            state.set_world(body["world"], **body["updates"])
                        if "idle" in body and isinstance(body["idle"], dict):
                            idle = body["idle"]
                            state.set_idle_state(
                                idle["world"],
                                empty_minutes=idle.get("empty_minutes"),
                                blocked=idle.get("blocked", ""),
                                clear=bool(idle.get("clear", False)),
                            )
                        if "ssm_param" in body and isinstance(body["ssm_param"], dict):
                            sp = body["ssm_param"]
                            if sp.get("delete"):
                                state.ssm_params.pop(sp["name"], None)
                            else:
                                state.ssm_params[sp["name"]] = {"Name": sp["name"], "Value": sp["value"], "Type": sp.get("type", "String")}
                        if "archive" in body and isinstance(body["archive"], dict):
                            ar = body["archive"]
                            w = state.worlds[ar["world"]]
                            if ar.get("clear"):
                                w.archives = []
                                w.delete_markers = set()
                            else:
                                w.delete_markers -= {ar["key"], ar["key"] + ".sha256"}
                                w.archives = [a for a in w.archives if a["key"] != ar["key"]]
                                w.archives.append({
                                    "key": ar["key"],
                                    "size": int(ar.get("size", 1048576)),
                                    "last_modified": ar.get("last_modified") or iso_z(utc_now()),
                                    "sha256": ar.get("sha256", "f" * 64),
                                })
                        if "reading" in body and isinstance(body["reading"], dict):
                            rd = body["reading"]
                            if rd.get("clear"):
                                state.readings = {}
                            else:
                                state.readings[rd["key"]] = base64.b64decode(rd["body_b64"])
                        if "ping" in body and isinstance(body["ping"], dict):
                            state.update_ping_locked(body["ping"])
                        if "faults" in body and isinstance(body["faults"], dict):
                            state.faults.update(body["faults"])
                        if "mojang_add" in body and isinstance(body["mojang_add"], dict):
                            entry = body["mojang_add"]
                            state.mojang[entry["name"].lower()] = entry
                        if "geyser_add" in body and isinstance(body["geyser_add"], dict):
                            entry = body["geyser_add"]
                            state.geyser[entry["gamertag"].lower()] = entry
                except ConflictError as exc:
                    send_json(self, 409, {"error": str(exc)})
                    return
                except KeyError as exc:
                    send_json(self, 400, {"error": str(exc)})
                    return
                send_json(self, 200, {"ok": True})
                return

            if parsed.path == "/__control/invoke":
                target = body.get("target", "launcher")
                payload = json.dumps(body.get("event", {})).encode("utf-8")
                timeout = float(body.get("timeout", 30.0))
                runtime = state.runtimes.get(target)
                if runtime is None:
                    send_json(self, 400, {"error": f"unknown runtime target {target}"})
                    return
                t0 = time.monotonic()
                try:
                    res = runtime.invoke(payload, synchronous=True, timeout=timeout)
                    elapsed_ms = int((time.monotonic() - t0) * 1000)
                    raw_resp = res["response"].decode("utf-8", errors="replace")
                    parsed_resp = None
                    try:
                        parsed_resp = json.loads(raw_resp)
                    except json.JSONDecodeError:
                        pass
                    send_json(
                        self,
                        200,
                        {
                            "status": res["status"],
                            "elapsed_ms": elapsed_ms,
                            "body": parsed_resp if parsed_resp is not None else raw_resp,
                            "error": res["error"],
                        },
                    )
                except TimeoutError as exc:
                    send_json(self, 504, {"error": str(exc)})
                return

            if parsed.path == "/__control/pins":
                with state.lock:
                    if body.get("clear"):
                        state.pin_files.clear()
                    if "path" in body and "body_b64" in body:
                        state.pin_files[body["path"]] = base64.b64decode(body["body_b64"])
                send_json(self, 200, {"ok": True})
                return

            if parsed.path == "/__control/shutdown":
                send_json(self, 200, {"shutting_down": True})
                threading.Thread(target=state.stop_event.set, daemon=True).start()
                return

            send_json(self, 404, {"error": f"Unknown POST {parsed.path}"})

    return ControlHandler


class MinecraftPingServer:
    """Minimal Java Server List Ping responder bound strictly to loopback on port 25565."""

    def __init__(self, state: StandinState, *, world_name: str | None = None, bind_ip: str = "127.0.0.1"):
        self.state = state
        self.world_name = world_name
        self.bind_ip = bind_ip
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((bind_ip, MINECRAFT_PORT))
        self.sock.listen(32)
        self.sock.settimeout(0.5)
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass

    def _serve(self) -> None:
        while not self.state.stop_event.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

    def _resolve_ping_locked(self) -> tuple[str | None, dict]:
        if self.world_name is not None:
            w = self.state.worlds[self.world_name]
            if w.ec2 != "running" and not w.ping.get("locked"):
                return w.name, default_ping_state()
            return w.name, dict(w.ping)
        running = [w for w in self.state.worlds.values() if w.ec2 == "running"]
        if len(running) == 1:
            return running[0].name, dict(running[0].ping)
        return None, default_ping_state()

    def _handle_conn(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(3.0)
            with self.state.lock:
                self.state.advance_transitions_locked()
                target_world, ping_cfg = self._resolve_ping_locked()
            target_addr = f"{self.bind_ip}:{MINECRAFT_PORT}"
            mode = ping_cfg.get("mode", "down")
            if mode == "down":
                # Immediate TCP RST so PingPlayers fails fast rather than hanging.
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                self.state.record("minecraft-ping", "PING", target_addr, 503, {"mode": "down", "world": target_world})
                return
            if mode == "hang":
                self.state.record("minecraft-ping", "PING", target_addr, 504, {"mode": "hang", "world": target_world})
                self.state.stop_event.wait(timeout=10.0)
                return
            try:
                hs_len = read_varint(conn)
                _ = read_exact(conn, hs_len)
                req_len = read_varint(conn)
                _ = read_exact(conn, req_len)
            except (EOFError, OSError, ValueError):
                return
            if mode == "bad-json":
                payload = b"{bad-json"
            else:
                payload = json.dumps({
                    "version": {"name": ping_cfg.get("version", "Minecraft 26.4.1"), "protocol": 779},
                    "players": {
                        "max": int(ping_cfg.get("max", 10)),
                        "online": int(ping_cfg.get("players", 0)),
                        "sample": [],
                    },
                    "description": {"text": ping_cfg.get("motd", "Family Minecraft")},
                }).encode("utf-8")
            inner = b"\x00" + write_varint(len(payload)) + payload
            packet = write_varint(len(inner)) + inner
            try:
                conn.sendall(packet)
                self.state.record(
                    "minecraft-ping",
                    "PING",
                    target_addr,
                    200,
                    {"players": ping_cfg.get("players", 0), "world": target_world},
                )
            except OSError:
                pass


def build_common_env(state: StandinState, aws_port: int) -> dict[str, str]:
    worlds_env = {
        name: {
            "host_id": w.instance_id,
            "hostname": w.hostname,
            "launcher_state_parameter": f"/minecraft/verify/dev/{name}/launcher",
            "idle_stop_state_parameter": f"/minecraft/verify/dev/{name}/idle-stop",
        }
        for name, w in state.worlds.items()
    }
    env = os.environ.copy()
    env.update({
        "NO_PROXY": "127.0.0.1,127.0.0.2,127.0.0.3,localhost",
        "no_proxy": "127.0.0.1,127.0.0.2,127.0.0.3,localhost",
        "HTTPS_PROXY": f"http://127.0.0.1:{aws_port}",
        "https_proxy": f"http://127.0.0.1:{aws_port}",
        "SSL_CERT_FILE": str(state.ca_crt),
        "GODEBUG": (
            f"{os.environ['GODEBUG']},x509sslcertoverrideplatform=1"
            if os.environ.get("GODEBUG")
            else "x509sslcertoverrideplatform=1"
        ),
        "AWS_ENDPOINT_URL": f"http://127.0.0.1:{aws_port}",
        "AWS_ACCESS_KEY_ID": "test",
        "AWS_SECRET_ACCESS_KEY": "test",
        "AWS_SESSION_TOKEN": "test",
        "AWS_EC2_METADATA_DISABLED": "true",
        "AWS_REGION": "us-west-2",
        "AWS_DEFAULT_REGION": "us-west-2",
        "WORLDS": json.dumps(worlds_env),
        "MODS_PARAMETER": MODS_PARAM,
        "ALLOWLIST_PARAMETER": ALLOWLIST_PARAM,
        "OPERATORS_PARAMETER": OPERATORS_PARAM,
        "BACKUP_BUCKET": BACKUP_BUCKET,
        "BEDROCK_PORT": "19132",
        "CLOUDFLARE_ZONE_ID": CF_ZONE_ID,
        "CLOUDFLARE_TOKEN_PARAMETER": CF_TOKEN_PARAM,
        "SITE_ROLE_ARNS": SITE_ROLE_ARN,
        "IDLE_MINUTES": "30",
    })
    return env


def spawn_child(state: StandinState, name: str, binary: str, env: dict[str, str], cwd: Path) -> None:
    log_path = state.state_dir / f"{name}.log"
    fh = open(log_path, "ab")
    popen = subprocess.Popen(
        [binary],
        cwd=str(cwd),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=fh,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    time.sleep(0.05)
    start_str = proc_start_time(popen.pid)
    state.procs[name] = {"popen": popen, "pid": popen.pid, "start_time": start_str, "log_fh": fh, "log_path": str(log_path)}


def pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def terminate_children(state: StandinState) -> None:
    for info in list(state.procs.values()):
        popen = info["popen"]
        if popen.poll() is None:
            try:
                popen.terminate()
                popen.wait(timeout=3)
            except Exception:
                try:
                    popen.kill()
                except Exception:
                    pass
        try:
            info["log_fh"].close()
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="verify-minecraft local stand-in supervisor")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--launcher-bin", required=True)
    parser.add_argument("--idlestop-bin", required=True)
    parser.add_argument("--ttl", type=int, default=1800)
    args = parser.parse_args(argv)

    repo = Path(args.repo).resolve()
    state_dir = Path(args.state_dir).resolve()
    state_dir.mkdir(parents=True, exist_ok=True)
    state = StandinState(args.launcher_bin, args.idlestop_bin, repo, state_dir, args.ttl)
    ca_crt, leaf_crt, leaf_key = generate_tls_assets(state_dir / "certs")
    state.ca_crt, state.leaf_crt, state.leaf_key = ca_crt, leaf_crt, leaf_key

    aws_srv = ThreadingHTTPServer(("127.0.0.1", 0), make_aws_handler(state))
    rt_srv = ThreadingHTTPServer(("127.0.0.1", 0), make_runtime_handler(state.runtimes["launcher"], state))
    rta_srv = ThreadingHTTPServer(("127.0.0.1", 0), make_runtime_handler(state.runtimes["launcher_async"], state))
    rt_idle_srv = ThreadingHTTPServer(("127.0.0.1", 0), make_runtime_handler(state.runtimes["idlestop"], state))
    ctrl_srv = ThreadingHTTPServer(("127.0.0.1", 0), make_control_handler(state))

    pins_srv = ThreadingHTTPServer(("127.0.0.1", 0), make_pins_handler(state))
    ssl_ctx = server_ssl_context(leaf_crt, leaf_key)
    pins_srv.socket = ssl_ctx.wrap_socket(pins_srv.socket, server_side=True)

    if state.single_ip_loopback:
        ping_servers = [MinecraftPingServer(state, world_name=None, bind_ip="127.0.0.1")]
    else:
        ping_servers = [
            MinecraftPingServer(state, world_name=wname, bind_ip=state.worlds[wname].public_ip)
            for wname in WORLDS_ORDER
        ]
    for ping_srv in ping_servers:
        ping_srv.start()

    aws_port = int(aws_srv.server_address[1])
    rt_port = int(rt_srv.server_address[1])
    rta_port = int(rta_srv.server_address[1])
    rt_idle_port = int(rt_idle_srv.server_address[1])
    ctrl_port = int(ctrl_srv.server_address[1])
    pins_port = int(pins_srv.server_address[1])
    local_port = pick_free_port()

    state.ports = {
        "aws": aws_port,
        "local": local_port,
        "runtime": rt_port,
        "runtime_async": rta_port,
        "runtime_idlestop": rt_idle_port,
        "control": ctrl_port,
        "pins": pins_port,
        "minecraft": MINECRAFT_PORT,
    }

    servers = [aws_srv, rt_srv, rta_srv, rt_idle_srv, ctrl_srv, pins_srv]
    for srv in servers:
        threading.Thread(target=srv.serve_forever, daemon=True).start()

    base_env = build_common_env(state, aws_port)

    local_env = dict(base_env)
    local_env.pop("AWS_LAMBDA_RUNTIME_API", None)
    local_env["LAUNCHER_ADDR"] = f"127.0.0.1:{local_port}"
    spawn_child(state, "launcher-local", args.launcher_bin, local_env, repo)

    lambda_env = dict(base_env)
    lambda_env.pop("LAUNCHER_ADDR", None)
    lambda_env["AWS_LAMBDA_RUNTIME_API"] = f"127.0.0.1:{rt_port}"
    lambda_env["AWS_LAMBDA_FUNCTION_NAME"] = "minecraft-verify-dev-launcher"
    spawn_child(state, "launcher-lambda", args.launcher_bin, lambda_env, repo)

    async_env = dict(base_env)
    async_env.pop("LAUNCHER_ADDR", None)
    async_env["AWS_LAMBDA_RUNTIME_API"] = f"127.0.0.1:{rta_port}"
    async_env["AWS_LAMBDA_FUNCTION_NAME"] = "minecraft-verify-dev-launcher"
    spawn_child(state, "launcher-lambda-async", args.launcher_bin, async_env, repo)

    idle_env = dict(base_env)
    idle_env.pop("LAUNCHER_ADDR", None)
    idle_env["AWS_LAMBDA_RUNTIME_API"] = f"127.0.0.1:{rt_idle_port}"
    idle_env["AWS_LAMBDA_FUNCTION_NAME"] = "minecraft-verify-idle-stop"
    spawn_child(state, "idlestop", args.idlestop_bin, idle_env, repo)

    meta = {
        "pid": os.getpid(),
        "start_time": proc_start_time(os.getpid()),
        "repo": str(repo),
        "state_dir": str(state_dir),
        "ca_crt": str(ca_crt),
        "ping_isolation": "single-ip" if state.single_ip_loopback else "per-world-ip",
        "ports": dict(state.ports),
        "deadline": state.deadline,
        "children": {
            name: {"pid": info["pid"], "start_time": info["start_time"], "log_path": info["log_path"]}
            for name, info in state.procs.items()
        },
    }
    meta_file = state_dir / "standin.json"
    meta_file.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")

    def on_sig(_signum, _frame):
        state.stop_event.set()

    signal.signal(signal.SIGTERM, on_sig)
    signal.signal(signal.SIGINT, on_sig)

    try:
        while not state.stop_event.is_set():
            if time.time() >= state.deadline:
                state.stop_event.set()
                break
            time.sleep(0.25)
    finally:
        terminate_children(state)
        for ping_srv in ping_servers:
            ping_srv.close()
        for srv in servers:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
