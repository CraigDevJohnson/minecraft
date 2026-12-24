#!/usr/bin/env python3
"""Download every file the pinned server content names and check its SHA-256.

The repository's own checks run offline, so they can only tell that a pin is well formed. The Pins workflow runs
this where the downloads are possible, and it fails when a URL does not answer the file its pin names.

With --readiness, compare Geyser support and look for Modrinth builds for each loader and Java Edition release.
With --modrinth-version it prints the pin for one Modrinth version instead, for adding a mod Modrinth hosts: the
file's URL and name, and the SHA-256 of the file as downloaded.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import http.client
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path

MANIFEST = Path(__file__).resolve().parents[1] / "runtime" / "crafty" / "server.json"
USER_AGENT = "CraigMinecraft/1.0 (https://github.com/CraigDevJohnson/minecraft)"
MODRINTH_API = "https://api.modrinth.com/v2/version/"
MODRINTH_UPDATE = "https://api.modrinth.com/v2/version_files/update"
MOJANG = "https://launchermeta.mojang.com/mc/game/version_manifest_v2.json"
GEYSER = "https://download.geysermc.org/v2/projects/geyser"
GEYSER_SUPPORT = "https://geysermc.org/wiki/geyser/supported-versions/"
# GeyserMC publishes current support only. The December 23 entry in client-compatibility-readiness.md records this build.
GEYSER_VERSION, GEYSER_BUILD = "2.12.2", 1352
PINNED_JAVA, PINNED_BEDROCK = "26.3", "26.71"
MODRINTH_FILES = "cdn.modrinth.com"
MODRINTH_VERSION = re.compile(r"[A-Za-z0-9]{8}")
VERSION = r"[0-9]+(?:\.[0-9]+){1,2}"
ANSWER_LIMIT = 4 * 1024 * 1024
DOWNLOAD_LIMIT = 512 * 1024 * 1024


class PinError(Exception):
    """A pin that cannot be checked."""


CHECK_ERRORS = (OSError, http.client.HTTPException, ValueError, PinError)


def pins(value, label: str = "") -> list:
    """Every (label, url, sha256) in the content: each object that carries both a url and a sha256."""
    found = []
    if isinstance(value, dict):
        if isinstance(value.get("url"), str) and isinstance(value.get("sha256"), str):
            found.append((str(value.get("name") or label or value["url"]), value["url"], value["sha256"]))
        for key, item in value.items():
            found += pins(item, str(key))
    elif isinstance(value, list):
        for item in value:
            found += pins(item, label)
    return found


def fetch(url: str) -> dict:
    """The SHA-256, SHA-512 and size of what url answers."""
    if urllib.parse.urlsplit(url).scheme != "https":
        raise PinError("a pin must be an HTTPS URL")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    sha256, sha512, size = hashlib.sha256(), hashlib.sha512(), 0
    with urllib.request.urlopen(request, timeout=60) as response:
        while chunk := response.read(1024 * 1024):
            size += len(chunk)
            if size > DOWNLOAD_LIMIT:
                raise PinError("the download exceeded its size limit")
            sha256.update(chunk)
            sha512.update(chunk)
    return {"sha256": sha256.hexdigest(), "sha512": sha512.hexdigest(), "size": size}


def annotate(level: str, title: str, text: str) -> None:
    """Show text on the run's summary page too, where GitHub Actions runs this."""
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::{level} title={title}::{text}")


def check(manifest: Path, *, fetch=fetch, readiness: str | None = None) -> int:
    """Return the number of failed downloads, or one if the readiness report requires attention."""
    content = json.loads(manifest.read_text())
    found = pins(content)
    if not found:
        raise PinError("the pinned content names no downloads")
    downloads, failures = {}, []
    for label, url, expected in found:
        if url not in downloads:
            try:
                downloads[url] = fetch(url)
            except CHECK_ERRORS as exc:
                downloads[url] = {"sha256": f"download failed ({exc})"}
        actual = downloads[url]["sha256"]
        if actual == expected:
            print(f"ok       {label}  {expected}")
            continue
        failures.append(f"MISMATCH {label}  pinned {expected}  downloaded {actual}  {url}")
        annotate("error", "Pin mismatch", f"{label}: pinned {expected}, downloaded {actual}")
    if failures:
        if readiness is None:
            print(*failures, sep="\n")
        else:
            report(["## Pin verification failed", ""] + [f"    {failure}" for failure in failures])
        return len(failures)
    if readiness is not None:
        return check_readiness(content, downloads, readiness)
    return 0


def report(lines: list[str]) -> None:
    text = "\n".join(lines) + "\n"
    print(text, end="")
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as summary:
            summary.write(text)


def read(url: str, *, payload: dict | None = None, accept: str = "application/json") -> bytes:
    headers = {"User-Agent": USER_AGENT, "Accept": accept}
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode()
    request = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(request, timeout=30) as response:
        data = response.read(ANSWER_LIMIT + 1)
    if len(data) > ANSWER_LIMIT:
        raise PinError("upstream response exceeded the size limit")
    return data


def read_json(url: str, payload: dict | None = None) -> dict:
    value = json.loads(read(url, payload=payload))
    if not isinstance(value, dict):
        raise PinError("expected a JSON object")
    return value


def version(value: str) -> tuple[int, ...]:
    if not isinstance(value, str) or not re.fullmatch(VERSION, value):
        raise PinError("expected a numeric game or build version")
    major, minor, *patch = map(int, value.split("."))
    return major, minor, patch[0] if patch else 0


def latest_geyser() -> tuple[str, int]:
    series = GEYSER_VERSION.rsplit(".", 1)[0] + "."
    project = read_json(GEYSER)
    releases = project.get("versions")
    if project.get("project_id") != "geyser" or not isinstance(releases, list):
        raise PinError("unexpected project metadata")
    patches = [v for v in releases if isinstance(v, str) and v.startswith(series) and v[len(series):].isdecimal()]
    if not patches:
        raise PinError(f"no releases in the {series}x series")
    release = max(patches, key=version)
    latest = read_json(f"{GEYSER}/versions/{release}/builds/latest")
    build = latest.get("build")
    if (latest.get("project_id") != "geyser" or latest.get("version") != release
            or type(build) is not int or build < GEYSER_BUILD):
        raise PinError("unexpected latest build metadata")
    return release, build


def check_geyser(content: dict, lines: list[str]) -> bool:
    for loader, server in content["loaders"].items():
        jars = [item for item in server["artifacts"] if item["name"] == f"geyser-{loader}"]
        url = f"{GEYSER}/versions/{GEYSER_VERSION}/builds/{GEYSER_BUILD}/downloads/{loader}"
        if (len(jars) != 1 or jars[0]["url"] != url or jars[0].get("version") != GEYSER_VERSION
                or jars[0].get("build") != GEYSER_BUILD):
            raise PinError(f"review the Geyser support baseline for {loader} against its pin")
    if not content["loaders"] or content["minecraft_version"] != PINNED_JAVA:
        raise PinError("review the Geyser support baseline against the manifest")
    lines.append(f"- Pinned Geyser {GEYSER_VERSION} build {GEYSER_BUILD} supports Java {PINNED_JAVA} "
                 f"and Bedrock through {PINNED_BEDROCK}.")
    release, build = latest_geyser()
    lines.append(f"- The latest build in the pinned series is {release} build {build}.")
    page = read(GEYSER_SUPPORT, accept="text/html").decode()
    text = " ".join(html.unescape(re.sub(r"<[^>]*>", " ", page)).split())
    span = rf"({VERSION})(?: *(?:[-–—/]|to) *({VERSION}))?"
    matches = re.findall(rf"Geyser currently supports Minecraft Bedrock {span} "
                         rf"and Minecraft Java {span} *(?=\.(?: |$)|$)", text)
    if len(matches) != 1:
        raise PinError("cannot read the supported versions on the Geyser wiki")
    low_bedrock, high_bedrock, low_java, high_java = matches[0]
    bedrock, java = high_bedrock or low_bedrock, high_java or low_java
    if version(low_bedrock) > version(bedrock) or version(low_java) > version(java):
        raise PinError("invalid version range on the Geyser wiki")
    java_range = f"{low_java} through {java}" if high_java else java
    bedrock_range = f"{low_bedrock} through {bedrock}" if high_bedrock else bedrock
    lines.append(f"- [GeyserMC]({GEYSER_SUPPORT}) currently lists Java {java_range} and Bedrock {bedrock_range}.")
    newer = [f"{edition} {current}" for edition, current, pinned in
             (("Bedrock", bedrock, PINNED_BEDROCK), ("Java", java, PINNED_JAVA)) if version(current) > version(pinned)]
    if newer:
        lines.extend(["", "**Geyser now supports " + " and ".join(newer) + " beyond the pinned build.**"])
    return bool(newer)


def modrinth_updates(hashes: list[str], loader: str, candidate: str) -> dict:
    updates = read_json(MODRINTH_UPDATE, {"hashes": hashes, "algorithm": "sha512",
                                          "loaders": [loader], "game_versions": [candidate]})
    if updates.keys() - set(hashes):
        raise PinError("Modrinth returned an unrequested hash")
    return updates


def matching_build(item, url: str, loader: str, candidate: str) -> tuple[str, str] | None:
    if not isinstance(item, dict):
        return None
    version_id = item.get("id")
    if not isinstance(version_id, str) or not MODRINTH_VERSION.fullmatch(version_id):
        return None
    number = item.get("version_number")
    if not isinstance(number, str) or not number.strip() or not number.isprintable():
        return None
    if not isinstance(item.get("loaders"), list) or loader not in item["loaders"]:
        return None
    if not isinstance(item.get("game_versions"), list) or candidate not in item["game_versions"]:
        return None
    project = item.get("project_id")
    if not isinstance(project, str) or not url.startswith(f"https://{MODRINTH_FILES}/data/{project}/"):
        return None
    kind = item.get("version_type")
    if kind not in ("release", "beta", "alpha"):
        return None
    return (number if kind == "release" else f"{number} ({kind})"), version_id


def cell(text: str) -> str:
    return html.escape(text).replace("|", "&#124;").replace("`", "&#96;").replace("\n", " ").replace("\r", " ")


def check_readiness(content: dict, downloads: dict, candidate: str) -> int:
    lines = ["All pinned downloads matched their SHA-256.", ""]
    try:
        failed = check_geyser(content, lines)
    except CHECK_ERRORS as exc:
        lines.append(f"- Geyser support unknown. {cell(str(exc))}")
        failed = True

    if not candidate or candidate == "latest":
        try:
            latest = read_json(MOJANG).get("latest")
            candidate = latest.get("release") if isinstance(latest, dict) else None
            version(candidate)
        except CHECK_ERRORS as exc:
            report(lines + [f"- Mojang latest.release unknown. {cell(str(exc))}"])
            return 1

    rows = {"unknown": [], "blocking": [], "check upstream": [], "available": []}
    for loader, server in content["loaders"].items():
        projects = []
        items = [(a["name"], "required", a) for a in server["artifacts"]]
        items.extend((key, "catalog", mod) for key, mod in content["mods"].items() if loader in mod["loaders"])
        for key, role, pin in items:
            if key == f"geyser-{loader}":
                continue
            url = pin["url"]
            label = f"| {loader} | {cell(pin.get('name', key))} | {role} | {cell(pin['version'])} |"
            if urllib.parse.urlsplit(url).hostname == MODRINTH_FILES:
                projects.append((url, label, downloads[url]["sha512"]))
            else:
                rows["check upstream"].append(f"{label} check upstream | | |")
        if not projects:
            continue
        hashes = list(dict.fromkeys(digest for _, _, digest in projects))
        try:
            updates = modrinth_updates(hashes, loader, candidate)
        except CHECK_ERRORS as exc:
            lines.append(f"- Modrinth matches for {loader} unknown. {cell(str(exc))}")
            rows["unknown"].extend(f"{label} unknown | | |" for _, label, _ in projects)
            continue
        for url, label, digest in projects:
            if digest not in updates:
                rows["blocking"].append(f"{label} blocking | | |")
            elif match := matching_build(updates[digest], url, loader, candidate):
                number, version_id = match
                rows["available"].append(f"{label} available | {cell(number)} | {version_id} |")
            else:
                rows["unknown"].append(f"{label} unknown | invalid Modrinth match | |")

    lines = [f"## Minecraft Java {candidate} readiness", ""] + lines
    lines += ["", "| Loader | Pin | Role | Pinned | Status | Newest build | Modrinth ID |",
              "| --- | --- | --- | --- | --- | --- | --- |"]
    for group in rows.values():
        lines.extend(group)
    report(lines)
    return int(failed or bool(rows["unknown"]))


def modrinth_pin(version: str, *, read_json=read_json, fetch=fetch) -> dict:
    """The pin for a Modrinth version's primary file, checked against the SHA-512 Modrinth publishes for it."""
    if not MODRINTH_VERSION.fullmatch(version):
        raise PinError("a Modrinth version id is eight letters or digits")
    described = read_json(MODRINTH_API + version)
    files = described.get("files") or []
    chosen = next((item for item in files if item.get("primary")), files[0] if files else None)
    if chosen is None:
        raise PinError("the Modrinth version has no file")
    url, name = str(chosen.get("url", "")), str(chosen.get("filename", ""))
    if urllib.parse.urlsplit(url).netloc != MODRINTH_FILES or not re.fullmatch(r"[A-Za-z0-9._+-]+\.jar", name):
        raise PinError("the Modrinth version's file is not a jar on Modrinth's own file host")
    downloaded = fetch(url)
    if downloaded["sha512"] != chosen.get("hashes", {}).get("sha512"):
        raise PinError("the download does not match the SHA-512 Modrinth publishes")
    return {"version": str(described.get("version_number", "")), "file": name, "url": url, "sha256": downloaded["sha256"],
            "game_versions": described.get("game_versions", []), "loaders": described.get("loaders", [])}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=MANIFEST)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--readiness", nargs="?", const="", metavar="JAVA_VERSION",
                      help="report compatibility with this Java Edition version (default: Mojang latest release)")
    mode.add_argument("--modrinth-version", help="print the pin for this Modrinth version id instead")
    args = parser.parse_args(argv)
    try:
        if args.modrinth_version:
            pin = modrinth_pin(args.modrinth_version)
            print(json.dumps(pin, indent=2, sort_keys=True))
            annotate("notice", "Modrinth pin", json.dumps(pin, sort_keys=True))
            return 0
        if args.readiness and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", args.readiness):
            raise PinError("invalid Java Edition version")
        failed = check(args.manifest, readiness=args.readiness)
        if failed and args.readiness is None:
            print(f"{failed} pinned download(s) did not match", file=sys.stderr)
        return 1 if failed else 0
    except (*CHECK_ERRORS, KeyError, TypeError) as exc:
        if args.readiness is not None and not isinstance(exc, OSError):
            report([f"Readiness unknown. {cell(str(exc))}"])
        print(f"cannot check the pins: {exc}", file=sys.stderr)
        annotate("error", "Pins", f"cannot check the pins: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
