"""Save and reconcile one world's mod switches through the Launcher's /mods route."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal


@dataclass(frozen=True)
class ProfileMod:
    enabled: bool
    version: str | None = None


@dataclass(frozen=True)
class Profile:
    world: str
    mods: dict[str, ProfileMod]


@dataclass(frozen=True)
class LiveMod:
    enabled: bool
    version: str | None


@dataclass(frozen=True)
class LiveWorld:
    world: str
    mods: dict[str, LiveMod]


@dataclass(frozen=True)
class PlannedChange:
    mod_id: str
    before: bool
    desired: bool
    version: str | None


@dataclass(frozen=True)
class ApplyOutcome:
    mod_id: str
    status: Literal["confirmed", "refused", "conflict", "uncertain"]
    detail: str = ""
    drifted: tuple[str, ...] = ()


@dataclass(frozen=True)
class ApplyReport:
    confirmed: list[str]
    unknowns: list[str]
    remaining: list[str]


class UnknownWorld(ValueError):
    pass


def unique_keys(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key.")
    return result


def decode(text: str | bytes) -> dict:
    try:
        data = json.loads(text, object_pairs_hook=unique_keys)
    except (ValueError, RecursionError):
        raise ValueError("Invalid JSON or duplicate key.") from None
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object.")
    return data


def valid_id(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9-]{0,31}", value) is not None


def version_of(mod: dict) -> str | None:
    if "version" not in mod:
        return None
    version = mod["version"]
    if not isinstance(version, str) or not version.strip() or version != version.strip() or not version.isprintable():
        raise ValueError("Expected a non-blank, single-line version.")
    return version


def parse_profile(text: str) -> Profile:
    data = decode(text)
    if type(data.get("schema_version")) is not int or data["schema_version"] != 1:
        raise ValueError("Unsupported profile schema_version. Expected 1.")
    if data.keys() != {"schema_version", "world", "mods"}:
        raise ValueError("A profile must contain only schema_version, world and mods.")
    if not valid_id(data["world"]) or data["world"] == "none":
        raise ValueError("Invalid profile world.")
    if not isinstance(data["mods"], dict) or not data["mods"]:
        raise ValueError("A profile must list at least one mod.")
    mods = {}
    for mod_id, entry in data["mods"].items():
        if not valid_id(mod_id) or not isinstance(entry, dict):
            raise ValueError("Invalid profile mod.")
        if entry.keys() - {"enabled", "version"} or type(entry.get("enabled")) is not bool:
            raise ValueError(f"{mod_id} requires a boolean enabled field. Only version is optional.")
        mods[mod_id] = ProfileMod(entry["enabled"], version_of(entry))
    return Profile(data["world"], mods)


def parse_world(text: str | bytes, world: str) -> LiveWorld:
    data = decode(text)
    if "code" in data or not isinstance(data.get("worlds"), list):
        raise ValueError("Invalid Launcher mod list.")
    worlds = {}
    for row in data["worlds"]:
        if (not isinstance(row, dict) or not valid_id(row.get("id")) or row["id"] == "none" or row["id"] in worlds
                or not isinstance(row.get("mods"), list)):
            raise ValueError("Invalid or duplicate world in Launcher mod list.")
        worlds[row["id"]] = row["mods"]
    if world not in worlds:
        raise UnknownWorld(f"Unknown world {world}.")
    mods = {}
    for entry in worlds[world]:
        if (not isinstance(entry, dict) or not valid_id(entry.get("id")) or entry["id"] in mods
                or type(entry.get("enabled")) is not bool or type(entry.get("default", False)) is not bool):
            raise ValueError("Invalid or duplicate mod in Launcher mod list.")
        version = None if entry.get("version") == "" else version_of(entry)
        mods[entry["id"]] = LiveMod(entry["enabled"], version)
    return LiveWorld(world, mods)


def save_profile(path: Path, live: LiveWorld) -> None:
    if not live.mods:
        raise ValueError(f"{live.world} has no mods to save.")
    mods = {}
    for mod_id, mod in live.mods.items():
        entry = {"enabled": mod.enabled}
        if mod.version is not None:
            entry["version"] = mod.version
        mods[mod_id] = entry
    data = {"schema_version": 1, "world": live.world, "mods": mods}
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8")
    try:
        with temp:
            json.dump(data, temp, indent=2, sort_keys=True)
            temp.write("\n")
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def plan_changes(profile: Profile, live: LiveWorld) -> list[PlannedChange]:
    if profile.world != live.world:
        raise ValueError(f"Profile world {profile.world} does not match {live.world}.")
    errors = []
    changes = []
    for mod_id, desired in sorted(profile.mods.items()):
        current = live.mods.get(mod_id)
        if current is None:
            errors.append(f"{mod_id} is no longer listed for {live.world}.")
        elif desired.version is not None and desired.version != current.version:
            errors.append(f"{mod_id} needs version {desired.version}, catalog has {current.version or 'no version'}.")
        elif desired.enabled != current.enabled:
            changes.append(PlannedChange(mod_id, current.enabled, desired.enabled, current.version))
    if errors:
        raise ValueError("\n".join(errors))
    return changes


def show_plan(profile: Profile, live: LiveWorld, changes: list[PlannedChange]) -> None:
    print(f"{live.world} - {len(changes)} planned changes")
    for change in changes:
        direction = "off -> on" if change.desired else "on -> off"
        print(f"  {change.mod_id}  {direction}  ({change.version or 'version unavailable'})")
    print(f"Already matching: {len(profile.mods) - len(changes)}")
    extra = live.mods.keys() - profile.mods.keys()
    if extra:
        print("Untouched (not in profile): " + ", ".join(sorted(extra)))


def http_error(status: int, body: bytes) -> str:
    if not status:
        return "Launcher request failed"
    error = f"HTTP {status}"
    if 400 <= status < 500:
        try:
            code = decode(body).get("code")
        except ValueError:
            return error
        if code in ("unknown_world", "unknown_mod", "bad_request", "forbidden"):
            error += f" ({code})"
    return error


@dataclass(frozen=True)
class Launcher:
    world: str
    credentials: str
    region: str

    def request(self, change: PlannedChange | None = None) -> tuple[int, bytes]:
        args = ["curl", "--disable", "--connect-timeout", "15", "--max-time", "60", "--silent", "--show-error",
                "--config", self.credentials, "--aws-sigv4", f"aws:amz:{self.region}:lambda",
                "--request", "POST" if change else "GET", "--header", "content-type: application/json",
                "--write-out", r"\n%{http_code}"]
        if change:
            data = {"world": self.world, "mod": change.mod_id, "enabled": change.desired}
            args.extend(["--data", json.dumps(data)])
        args.append(os.environ["LAUNCHER_URL"].rstrip("/") + "/mods")
        try:
            result = subprocess.run(args, capture_output=True)
        except (OSError, KeyboardInterrupt):
            return 0, b""
        body, separator, status = result.stdout.rpartition(b"\n")
        if result.returncode or not separator or not re.fullmatch(rb"[1-5][0-9]{2}", status):
            return 0, b""
        return int(status), body

    def read(self) -> LiveWorld:
        status, body = self.request()
        if status != 200:
            raise ValueError(f"Could not read mods for {self.world}. {http_error(status, body)}.")
        return parse_world(body, self.world)


def check_write(mod_id: str, expected: LiveWorld, status: int, body: bytes) -> ApplyOutcome:
    if 400 <= status < 500:
        reason = "conflict" if status == 409 else "failure"
        return ApplyOutcome(mod_id, "refused", f"Launcher {reason} ({http_error(status, body)}).")
    if status != 200:
        return ApplyOutcome(mod_id, "uncertain", http_error(status, body))
    try:
        observed = parse_world(body, expected.world)
    except UnknownWorld as error:
        return ApplyOutcome(mod_id, "conflict", str(error))
    except ValueError:
        return ApplyOutcome(mod_id, "uncertain", "Invalid Launcher response.")
    drift = [name for name, mod in expected.mods.items() if observed.mods.get(name) != mod]
    if drift:
        drifted = tuple(sorted(drift))
        return ApplyOutcome(mod_id, "conflict", "Unexpected settings or versions for " + ", ".join(drifted) + ".", drifted=drifted)
    return ApplyOutcome(mod_id, "confirmed")


def summarize(profile: Profile, initial: LiveWorld, outcomes: list[ApplyOutcome], readback: LiveWorld | None) -> ApplyReport:
    if readback is None:
        drifted = {name for o in outcomes for name in o.drifted}
        unknowns = sorted({o.mod_id for o in outcomes if o.status in ("uncertain", "conflict")} | drifted)
        confirmed = [o.mod_id for o in outcomes if o.status == "confirmed" and o.mod_id not in unknowns]
        remaining = [name for name, mod in sorted(profile.mods.items())
                     if name not in confirmed and name not in unknowns and initial.mods[name].enabled != mod.enabled]
        return ApplyReport(confirmed, unknowns, remaining)

    report = ApplyReport([], [], [])
    for name, mod in sorted(profile.mods.items()):
        current = readback.mods.get(name)
        if current is None:
            report.unknowns.append(name)
        elif current.enabled != mod.enabled or current.version != initial.mods[name].version:
            report.remaining.append(name)
        elif current.enabled != initial.mods[name].enabled:
            report.confirmed.append(name)
    return report


def apply_changes(launcher: Launcher, profile: Profile, initial: LiveWorld, changes: list[PlannedChange]) -> int:
    expected = LiveWorld(initial.world, {name: initial.mods[name] for name in profile.mods})
    outcomes = []
    for change in changes:
        expected.mods[change.mod_id] = LiveMod(change.desired, change.version)
        outcome = check_write(change.mod_id, expected, *launcher.request(change))
        outcomes.append(outcome)
        if outcome.status != "confirmed":
            print(f"Stopped at {change.mod_id} ({outcome.status}). {outcome.detail}", file=sys.stderr)
            break

    try:
        readback = launcher.read()
    except ValueError as error:
        readback = None
        print(f"Read-back failed. {error}", file=sys.stderr)
    report = summarize(profile, initial, outcomes, readback)
    stopped = outcomes[-1].status != "confirmed"
    if readback and not stopped and (report.remaining or report.unknowns):
        print("Read-back differs from the profile. Check the switches and catalog versions.", file=sys.stderr)
    print("Confirmed changes: " + (", ".join(report.confirmed) or "none"))
    print("Unknowns: " + (", ".join(report.unknowns) or "none"))
    print("Remaining differences: " + (", ".join(report.remaining) or "none"))
    print("Changes take effect at the next start.")
    if stopped or not readback or report.remaining or report.unknowns:
        print("Run mods-preview again. After review, resume with mods-apply --confirm to change only remaining switches.",
              file=sys.stderr)
        return 1
    return 0


def main(action: str, world: str, filename: str, credentials: str = "", region: str = "", confirm: str = "") -> int:
    if action == "check":
        path = Path(filename)
        if not path.is_file():
            raise ValueError("Expected a readable profile file.")
        text = path.read_text(encoding="utf-8")
        profile = parse_profile(text)
        if profile.world != world:
            raise ValueError(f"Profile world {profile.world} does not match {world}.")
        print(text)
        return 0

    if action not in ("mods-save", "mods-preview", "mods-apply") or not credentials or not region:
        raise ValueError("Use launcher_call.sh with a mod profile action.")
    if action == "mods-apply" and confirm != "--confirm":
        raise ValueError("Run mods-preview first, then pass --confirm to mods-apply.")
    launcher = Launcher(world, credentials, region)
    if action == "mods-save":
        live = launcher.read()
        save_profile(Path(filename), live)
        print(f"Saved {len(live.mods)} mod settings for {world}.")
        return 0

    profile = parse_profile(sys.stdin.read())
    live = launcher.read()
    changes = plan_changes(profile, live)
    show_plan(profile, live, changes)
    if action == "mods-preview":
        print("No changes written. Changes take effect at the next start.")
        return 0
    if not changes:
        print(f"{world} already matches the profile. No changes written.")
        return 0
    return apply_changes(launcher, profile, live, changes)


if __name__ == "__main__":
    try:
        sys.exit(main(*sys.argv[1:]))
    except (OSError, UnicodeError):
        sys.exit("Could not read or write the mod profile. Check the file and its permissions.")
    except ValueError as error:
        sys.exit(str(error))
