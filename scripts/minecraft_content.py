#!/usr/bin/env python3
"""Pinned managed files and the Bedrock transport used by the Crafty adapter and Minecraft health."""

from __future__ import annotations

import hashlib
import json
import re


# Geyser 2.12.1 build 1280 removed RakNet alone (configuration version 12): it loads "raknet" as NetherNet alone.
RAKNET_ALONE_LAST_VERSION = 11
# What Bedrock clients list when Geyser cannot read the MOTD and player limit from the server. Geyser's own fallback is
# "Geyser" with 100 slots, which Bedrock showed after the Paper 26.3 upgrade, so from version 12 the family's name and
# the player limit of every world's server (base.server_properties in runtime/crafty/server.json) take its place.
FAMILY_MOTD = {"primary-motd": "Family Minecraft", "secondary-motd": "Family Minecraft", "max-players": 10}


def _approved_geyser(config_version: int, *, dual_transport: bool = False, webrtc_port: int = 19133) -> dict:
    """The Geyser configuration #30 approved: RakNet alone, or both transports with built-in signaling. Geyser 2.12
    (configuration version 11) selects NetherNet alone when no transport is named, so RakNet alone names it from there,
    and version 12 has no RakNet alone at all."""
    if not dual_transport and config_version > RAKNET_ALONE_LAST_VERSION:
        raise ValueError(f"Geyser configuration version {config_version} has no RakNet-alone transport")
    configuration = {
        "config-version": config_version,
        "bedrock": {"address": "0.0.0.0", "port": 19132, "clone-remote-port": False},
        "java": {"auth-type": "floodgate"},
        "log-player-ip-addresses": False,
        "saved-user-logins": [],
    }
    if dual_transport:
        configuration["bedrock"].update({"transport": "both", "webrtc-port": webrtc_port,
                                         "signaling": {"mode": "builtin"}})
    elif config_version >= 11:
        configuration["bedrock"]["transport"] = "raknet"
    if config_version >= 12:
        configuration["motd"] = dict(FAMILY_MOTD)
    return configuration


def _managed_file_bytes(managed: dict) -> bytes:
    """canonical-json-v1: sorted keys, compact UTF-8 JSON, and one final LF. properties-v1, for a mod that reads
    Java properties: one key=value line per key, sorted, with true and false for booleans.
    toml-v1: sorted tables of sorted integer or boolean settings."""
    if managed.get("format") == "toml-v1":
        tables = managed.get("content")
        if not isinstance(tables, dict) or not tables:
            raise ValueError("a TOML file needs at least one table")
        name = re.compile(r"[A-Za-z0-9_-]+")
        lines = []
        for table, settings in sorted(tables.items()):
            if not name.fullmatch(table) or not isinstance(settings, dict) or not settings:
                raise ValueError("a TOML table needs a simple name and at least one setting")
            lines.append(f"[{table}]\n")
            for key, value in sorted(settings.items()):
                if not name.fullmatch(key) or not isinstance(value, (bool, int)) or not -1 << 63 <= value < 1 << 63:
                    raise ValueError("a TOML setting needs a simple key and a boolean or 64-bit integer value")
                text = str(value).lower() if isinstance(value, bool) else str(value)
                lines.append(f"{key} = {text}\n")
        return "".join(lines).encode()
    if managed.get("format") == "properties-v1":
        lines = []
        for key, value in sorted(managed["content"].items()):
            text = ("true" if value else "false") if isinstance(value, bool) else str(value)
            if not re.fullmatch(r"[a-z0-9.-]+", key) or not re.fullmatch(r"[A-Za-z0-9 ._,-]*", text):
                raise ValueError("a properties file holds simple key/value pairs")
            lines.append(f"{key}={text}\n")
        return "".join(lines).encode()
    return (json.dumps(managed["content"], sort_keys=True, separators=(",", ":"),
                       ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")


def verified_managed_file_bytes(managed: dict) -> bytes:
    try:
        rendered = _managed_file_bytes(managed)
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"managed configuration cannot be written: {exc}") from exc
    if hashlib.sha256(rendered).hexdigest() != managed.get("sha256"):
        raise ValueError("managed configuration checksum mismatch")
    return rendered


# Compare the bytes Geyser will read. JSON distinguishes false from 0 even though Python compares them equal.
_APPROVED_TRANSPORTS = {
    _managed_file_bytes({"content": _approved_geyser(version, dual_transport=transport == "both")}): transport
    for version, transport in ((8, "raknet"), (8, "both"), (11, "raknet"), (11, "both"), (12, "both"))
}
_GEYSER_PATHS = {"fabric": "config/Geyser-Fabric/config.yml", "neoforge": "config/Geyser-NeoForge/config.yml"}


def loader_bedrock_transport(loader: dict, loader_id: str | None = None) -> str:
    """The approved transport pinned by the one Geyser configuration in a loader or a resolved world's content."""
    files = loader.get("managed_files") if isinstance(loader, dict) else None
    if not isinstance(files, list):
        raise ValueError("every loader needs its Geyser managed file")
    configs = [item for item in files if isinstance(item, dict) and item.get("path") in _GEYSER_PATHS.values()]
    if len(configs) != 1:
        raise ValueError("every loader needs exactly one Geyser configuration")
    geyser = configs[0]
    if loader_id in _GEYSER_PATHS and geyser["path"] != _GEYSER_PATHS[loader_id]:
        raise ValueError("the Geyser configuration must use its loader's path")
    if geyser.get("format", "canonical-json-v1") != "canonical-json-v1":
        raise ValueError("the Geyser configuration must use canonical JSON")
    transport = _APPROVED_TRANSPORTS.get(verified_managed_file_bytes(geyser))
    if transport is None:
        raise ValueError("the Geyser configuration must be one of the approved Bedrock transports")
    return transport


def manifest_bedrock_transport(manifest: dict) -> str:
    """All loaders must select the same approved Bedrock transport."""
    loaders = manifest.get("loaders") if isinstance(manifest, dict) else None
    if not isinstance(loaders, dict) or not loaders:
        raise ValueError("the manifest needs at least one loader")
    transports = {loader_bedrock_transport(loader, loader_id) for loader_id, loader in loaders.items()}
    if len(transports) != 1:
        raise ValueError("every loader's Geyser configuration must select the same Bedrock transport")
    return transports.pop()
