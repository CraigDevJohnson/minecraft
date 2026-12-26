#!/usr/bin/env python3
"""Report stable releases. Only a newer patch on the pinned line or an incomplete check fails."""

import argparse
import http.client
import json
import os
import re
import shlex
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
LOCKED = {
    "tofu": "opentofu/opentofu",
    "task": "go-task/task",
    "shellcheck": "koalaman/shellcheck",
    "shfmt": "mvdan/sh",
    "gitleaks": "gitleaks/gitleaks",
    "tflint": "terraform-linters/tflint",
    "tflint-ruleset-aws": "terraform-linters/tflint-ruleset-aws",
    "trivy": "aquasecurity/trivy",
}
WORKFLOW = {
    "actionlint": "rhysd/actionlint",
    "zizmor": "zizmorcore/zizmor",
}
CRAFTY = "https://gitlab.com/api/v4/projects/crafty-controller%2Fcrafty-4/releases"
AWS_CLI = "https://api.github.com/repos/aws/aws-cli/git/matching-refs/tags/2."
GOVULNCHECK = "https://api.github.com/repos/golang/vuln/git/matching-refs/tags/v"
GO = "https://go.dev/dl/?mode=json&include=all"
TOOLS = {name: f"https://api.github.com/repos/{repo}/releases"
         for name, repo in (LOCKED | WORKFLOW).items()}
TOOLS.update({"crafty": CRAFTY, "aws-cli": AWS_CLI, "govulncheck": GOVULNCHECK})
# These publish tags without a GitHub release for each version.
TAGS = (AWS_CLI, GOVULNCHECK)
SCRIPTS = {"aws-cli": "scripts/install_aws_cli.sh", "govulncheck": "scripts/scan_go.sh"}
MODULES = {"lambda/launcher/go.mod": GO, "lambda/idlestop/go.mod": GO}
TRIPLE = r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}"
PAGE_SIZE = 50
MAX_PAGES = 50
MAX_BYTES = 32 * 1024 * 1024
Version = tuple[int, int, int]


class ReleaseError(Exception):
    pass


class Pin(NamedTuple):
    name: str
    version: Version
    source: str

    def label(self) -> str:
        prefix = "go" if self.source == GO else ""
        return f"{self.name} pinned {prefix}{display(self.version)}"


def version(text: str) -> Version:
    if not re.fullmatch(TRIPLE, text):
        raise ValueError
    major, minor, patch = text.split(".")
    return int(major), int(minor), int(patch)


def display(value: Version) -> str:
    return ".".join(map(str, value))


def pinned(name: str) -> Version:
    if name in LOCKED:
        lock = json.loads((ROOT / "tools/lock.json").read_text())
        return version(lock["tools"][name]["version"])
    if name == "crafty":
        return version(json.loads((ROOT / "runtime/crafty/server.json").read_text())["crafty"]["version"])
    if name in SCRIPTS:
        script = (ROOT / SCRIPTS[name]).read_text()
        assignment, = re.findall(r"(?m)^[ \t]*version=(.*)$", script)
        value, = shlex.split(assignment, comments=True)
        pin = version(value)
        if name == "aws-cli" and pin[0] != 2:
            raise ReleaseError("the release feed covers AWS CLI v2 only")
        return pin
    if name in MODULES:
        module = (ROOT / name).read_text()
        directive, = re.findall(r"(?m)^[ \t]*toolchain\b(.*)$", module)
        value = directive.split("//")[0].strip()
        if not value.startswith("go"):
            raise ValueError
        return version(value[2:])

    workflow = (ROOT / ".github/workflows/security.yml").read_text().replace("\\\n", " ")
    command, = [line.strip() for line in workflow.splitlines()
                if line.strip().startswith("curl ") and f"--output {name}.tar.gz " in line]
    base = f"https://github.com/{WORKFLOW[name]}/releases/download/v"
    url, = [arg for arg in shlex.split(command, comments=True) if arg.startswith("https://")]
    if not url.startswith(base):
        raise ValueError
    tag, asset = url.removeprefix(base).split("/")
    # The zizmor archive omits its version.
    start = "zizmor-" if name == "zizmor" else f"{name}_{tag}_"
    if not asset.startswith(start) or not asset.endswith(".tar.gz"):
        raise ReleaseError("the release tag and asset name disagree")
    return version(tag)


def fetch(url: str):
    parts = urlsplit(url)
    connection = http.client.HTTPSConnection(parts.netloc, timeout=30)
    try:
        path = parts.path + ("?" + parts.query if parts.query else "")
        headers = {"User-Agent": "CraigMinecraft/1.0", "Accept": "application/json"}
        if parts.netloc == "api.github.com":
            headers["Accept"] = "application/vnd.github+json"
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        if response.status != 200:
            raise ReleaseError(f"HTTP {response.status}")
        data = response.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ReleaseError("release list exceeded the size limit")
        try:
            return json.loads(data), response.headers
        except ValueError as exc:
            raise ReleaseError("invalid JSON response") from exc
    finally:
        connection.close()


def stable(source: str, item: dict) -> Version | None:
    if source in TAGS:
        ref = item["ref"]
        if not ref.startswith("refs/tags/" + source.rpartition("/")[2]):
            raise ValueError
        tag = ref.removeprefix("refs/tags/").removeprefix("v")
        if re.fullmatch(TRIPLE + r"(?:dev|a|b|rc)[0-9]+", tag):
            return None
    elif source == GO:
        if item["stable"] is False:
            return None
        if item["stable"] is not True or not item["version"].startswith("go"):
            raise ValueError
        tag = item["version"][2:]
        # Older Go releases omitted the zero patch and include bootstrap builds.
        if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?(?:-bootstrap-[0-9]+)?", tag):
            return None
    else:
        flags = [item["upcoming_release"]] if source == CRAFTY else [item["draft"], item["prerelease"]]
        if any(not isinstance(flag, bool) for flag in flags):
            raise ValueError
        if any(flags):
            return None
        if source == TOOLS["shellcheck"] and item["tag_name"] in ("latest", "stable"):
            return None
        tag = item["tag_name"].removeprefix("v")
    if re.fullmatch(TRIPLE + r"-[0-9A-Za-z.-]+", tag):
        return None
    return version(tag)


def releases(source: str) -> list[Version]:
    versions = []
    paged = source not in (GO, *TAGS)
    more = False
    for page in range(1, MAX_PAGES + 1):
        url = f"{source}?per_page={PAGE_SIZE}&page={page}" if paged else source
        items, headers = fetch(url)
        if not isinstance(items, list) or (more and not items):
            raise ValueError
        for item in items:
            if value := stable(source, item):
                versions.append(value)
        more = re.search(r';\s*rel="?next"?(?:[,;\s]|$)', headers.get("Link", ""), re.I) is not None
        if source == CRAFTY:
            next_page = headers.get("X-Next-Page", "").strip()
            if next_page not in ("", "0", str(page + 1)):
                raise ReleaseError("unexpected release page number")
            more = more or next_page == str(page + 1)
        if not paged:
            if more:
                raise ReleaseError("unexpected pagination")
            break
        if not more and len(items) < PAGE_SIZE:
            break
    else:
        raise ReleaseError("incomplete release history")
    if not versions:
        raise ReleaseError("no stable releases found")
    return versions


def compare(pin: Pin, versions: list[Version]) -> tuple[bool, str]:
    latest = max(versions)
    patch = max((v for v in versions if v[:2] == pin.version[:2]), default=None)
    outdated = patch is not None and patch > pin.version
    status = "UPDATE" if outdated else "OK"
    if patch is None:
        status = "INFO"
    result = f"{status} {pin.label()}"
    result += f", latest on this line {display(patch) if patch else 'not listed'}"
    if latest[:2] > pin.version[:2]:
        result += f", newer line {display(latest)}"
    return outdated, result


INVALID = (KeyError, TypeError, ValueError, AttributeError, RecursionError)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--tools-only", action="store_true", help="check the build, workflow and host tools")
    group.add_argument("--go-only", action="store_true", help="check the toolchain directive of each Lambda")
    args = parser.parse_args(argv)
    sources = {}
    if not args.go_only:
        sources.update(TOOLS)
    if not args.tools_only:
        sources.update(MODULES)
    lines = []
    groups: dict[str, list[Pin]] = {}
    for name, source in sources.items():
        try:
            pin = Pin(name, pinned(name), source)
        except ReleaseError as exc:
            lines.append(f"ERROR {name} {exc}")
            continue
        except (OSError, *INVALID):
            lines.append(f"ERROR {name} missing, ambiguous or malformed local pin")
            continue
        if name == "tofu":
            try:
                other = version((ROOT / ".opentofu-version").read_text().strip())
            except (OSError, *INVALID):
                lines.append("ERROR tofu missing or malformed .opentofu-version")
                continue
            if other != pin.version:
                lines.append(f"ERROR tofu .opentofu-version {display(other)} disagrees with tools/lock.json ({display(pin.version)})")
                continue
        groups.setdefault(pin.source, []).append(pin)

    failed = bool(lines)
    for source, pins in groups.items():
        try:
            versions = releases(source)
        except ReleaseError as exc:
            error = str(exc)
        except TimeoutError:
            error = "upstream request timed out"
        except (OSError, http.client.HTTPException):
            error = "upstream request failed"
        except INVALID:
            error = "missing or malformed upstream releases"
        else:
            for pin in pins:
                outdated, result = compare(pin, versions)
                lines.append(result)
                failed |= outdated
            continue
        for pin in pins:
            lines.append(f"ERROR {pin.label()}, {error}")
        failed = True

    print("\n".join(lines))
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as file:
            print("### Pinned releases\n\n" + "\n".join(f"- {line}" for line in lines), file=file)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
