import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import check_pins  # noqa: E402

GOOD = "a" * 64
OTHER = "b" * 64


def answers(digests: dict):
    def fetch(url: str) -> dict:
        if url not in digests:
            raise OSError("not found")
        return {"sha256": digests[url], "sha512": "c" * 128, "size": 1}
    return fetch


class CheckPinsTests(unittest.TestCase):
    def run_check(self, content: dict, digests: dict):
        with tempfile.TemporaryDirectory() as folder:
            manifest = Path(folder) / "server.json"
            manifest.write_text(json.dumps(content))
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                failed = check_pins.check(manifest, fetch=answers(digests))
        return failed, output.getvalue()

    def test_every_pin_in_the_content_is_found_wherever_it_sits(self):
        content = {"artifacts": [{"name": "paper", "url": "https://a.example/paper.jar", "sha256": GOOD}],
                   "mods": {"claims": {"url": "https://a.example/claims.jar", "sha256": OTHER, "name": "Claims"}},
                   "base": {"artifacts": [{"url": "https://a.example/plain.jar", "sha256": GOOD}]},
                   "crafty": {"image": "registry.example/image@sha256:" + GOOD}}
        self.assertEqual(check_pins.pins(content), [
            ("paper", "https://a.example/paper.jar", GOOD),
            ("Claims", "https://a.example/claims.jar", OTHER),
            ("artifacts", "https://a.example/plain.jar", GOOD),
        ])

    def test_the_real_pinned_content_names_downloads(self):
        found = check_pins.pins(json.loads(check_pins.MANIFEST.read_text()))
        self.assertTrue(found)
        for _, url, sha256 in found:
            self.assertTrue(url.startswith("https://"))
            self.assertRegex(sha256, r"^[0-9a-f]{64}$")

    def test_matching_downloads_pass(self):
        failed, output = self.run_check({"artifacts": [{"name": "paper", "url": "https://a.example/p.jar", "sha256": GOOD}]},
                                        {"https://a.example/p.jar": GOOD})
        self.assertEqual(failed, 0)
        self.assertIn("ok       paper", output)

    def test_a_download_that_differs_or_fails_is_counted_with_what_was_downloaded(self):
        content = {"artifacts": [{"name": "paper", "url": "https://a.example/p.jar", "sha256": GOOD},
                                 {"name": "gone", "url": "https://a.example/gone.jar", "sha256": GOOD}]}
        failed, output = self.run_check(content, {"https://a.example/p.jar": OTHER})
        self.assertEqual(failed, 2)
        self.assertIn("downloaded " + OTHER, output)
        self.assertIn("download failed", output)

    def test_content_without_downloads_is_refused(self):
        with self.assertRaises(check_pins.PinError):
            self.run_check({"artifacts": []}, {})

    def test_a_plain_http_pin_is_refused(self):
        with self.assertRaises(check_pins.PinError):
            check_pins.fetch("http://a.example/p.jar")

    def test_a_modrinth_version_answers_its_pin(self):
        described = {"version_number": "1.2.3", "game_versions": ["26.3"], "loaders": ["paper"], "files": [
            {"url": "https://cdn.modrinth.com/data/abc/versions/def/Other.jar", "filename": "Other.jar", "primary": False,
             "hashes": {"sha512": "d" * 128}},
            {"url": "https://cdn.modrinth.com/data/abc/versions/def/Claims.jar", "filename": "Claims.jar", "primary": True,
             "hashes": {"sha512": "c" * 128}}]}
        pin = check_pins.modrinth_pin("AbCd1234", read_json=lambda url: described,
                                      fetch=answers({"https://cdn.modrinth.com/data/abc/versions/def/Claims.jar": GOOD}))
        self.assertEqual((pin["version"], pin["file"], pin["sha256"]), ("1.2.3", "Claims.jar", GOOD))
        self.assertEqual(pin["url"], "https://cdn.modrinth.com/data/abc/versions/def/Claims.jar")

    def test_a_modrinth_file_elsewhere_or_with_another_checksum_is_refused(self):
        elsewhere = {"files": [{"url": "https://files.example/Claims.jar", "filename": "Claims.jar", "hashes": {"sha512": "c" * 128}}]}
        changed = {"files": [{"url": "https://cdn.modrinth.com/data/a/versions/b/Claims.jar", "filename": "Claims.jar",
                              "hashes": {"sha512": "e" * 128}}]}
        for described in (elsewhere, changed, {"files": []}):
            with self.subTest(described=described), self.assertRaises(check_pins.PinError):
                check_pins.modrinth_pin("AbCd1234", read_json=lambda url, described=described: described,
                                        fetch=answers({"https://cdn.modrinth.com/data/a/versions/b/Claims.jar": GOOD}))
        with self.assertRaises(check_pins.PinError):
            check_pins.modrinth_pin("not a version id", read_json=lambda url: {}, fetch=answers({}))


class ReadinessTests(unittest.TestCase):
    def setUp(self):
        self.files = {}
        self.fetched = []
        self.posts = []
        self.mojang = {"latest": {"release": "26.5", "snapshot": "26.6-rc-1"}}
        self.geyser = {"project_id": "geyser", "versions": ["2.13.9", "2.14.0", "2.13.10", "2.13.3-SNAPSHOT"]}
        self.latest_version = "2.13.10"
        self.page = "<strong>Geyser currently supports Minecraft Bedrock 26.40-26.71 and Minecraft Java 26.4.1</strong>."
        self.content = self.manifest_with_pinned_bridges()
        self.updates = {loader: {} for loader in self.content["loaders"]}
        fabric = self.content["loaders"]["fabric"]["artifacts"]
        self.pinned = fabric[0]
        self.latest = {"project_id": "geyser", "version": self.latest_version, "build": self.pinned["build"] + 1}
        launcher = "https://meta.fabricmc.net/server"
        fabric.append({"name": "launcher", "version": "0.20", "url": launcher, "sha256": self.download(launcher)})
        fabric.append(self.project("API", ["fabric"]))
        self.content["mods"]["sit"] = self.project("Sit", ["fabric", "neoforge"])

    def manifest_with_pinned_bridges(self):
        manifest = json.loads(check_pins.MANIFEST.read_text())
        loaders = {}
        for loader, server in manifest["loaders"].items():
            bridge = next(a for a in server["artifacts"] if a["name"] == f"geyser-{loader}")
            bridge["sha256"] = self.download(bridge["url"])
            loaders[loader] = {"artifacts": [bridge]}
        return {"minecraft_version": manifest["minecraft_version"], "loaders": loaders, "mods": {}}

    def download(self, url):
        self.files[url] = url.encode()
        return hashlib.sha256(self.files[url]).hexdigest()

    def project(self, name, loaders):
        url = f"https://cdn.modrinth.com/data/{name}/versions/old/mod.jar"
        digest = hashlib.sha512(url.encode()).hexdigest()
        for loader in loaders:
            self.updates[loader][digest] = {"project_id": name, "id": "aBCd1234", "version_number": f"2.1-{loader}",
                                            "loaders": [loader], "game_versions": ["26.5"], "version_type": "release"}
        return {"name": name, "version": "1.0", "loaders": loaders, "url": url, "sha256": self.download(url)}

    def open_url(self, request, timeout):
        url = request.full_url
        if url in self.files:
            self.fetched.append(url)
            return io.BytesIO(self.files[url])
        if url == "https://geysermc.org/wiki/geyser/supported-versions/":
            return io.BytesIO(self.page.encode())
        if url == "https://download.geysermc.org/v2/projects/geyser":
            result = self.geyser
        elif url == f"https://download.geysermc.org/v2/projects/geyser/versions/{self.latest_version}/builds/latest":
            result = self.latest
        elif url == "https://launchermeta.mojang.com/mc/game/version_manifest_v2.json":
            self.assertIsNotNone(self.mojang, "an explicit release should skip Mojang")
            result = self.mojang
        else:
            self.assertEqual(url, "https://api.modrinth.com/v2/version_files/update")
            self.assertEqual(request.get_method(), "POST")
            self.assertEqual(request.get_header("Content-type"), "application/json")
            payload = json.loads(request.data)
            self.posts.append(payload)
            loader, = payload["loaders"]
            result = self.updates[loader]
        if isinstance(result, Exception):
            raise result
        return io.BytesIO(json.dumps(result).encode())

    def run_pins(self, *args):
        with tempfile.TemporaryDirectory() as folder:
            manifest = Path(folder) / "server.json"
            original = json.dumps(self.content)
            manifest.write_text(original)
            summary = Path(folder) / "summary"
            summary.write_text("")
            output = io.StringIO()
            with (patch("urllib.request.urlopen", self.open_url),
                  patch.dict(os.environ, GITHUB_STEP_SUMMARY=str(summary)),
                  contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO())):
                status = check_pins.main(["--manifest", str(manifest), *args])
            self.assertEqual(manifest.read_text(), original)
            text = summary.read_text()
            self.assertIn(text, output.getvalue())
            return status, text

    def test_weekly_report_checks_both_loaders_with_one_download_per_url(self):
        status, text = self.run_pins("--readiness")
        self.assertEqual(status, 0, text)
        self.assertCountEqual(self.fetched, self.files.keys())
        self.assertEqual(len(self.posts), 2)
        for post in self.posts:
            loader, = post["loaders"]
            self.assertEqual(post["algorithm"], "sha512")
            self.assertEqual(post["game_versions"], ["26.5"])
            self.assertCountEqual(post["hashes"], self.updates[loader].keys())
        self.assertIn("Minecraft Java 26.5 readiness", text)
        self.assertIn("Java 26.4.1 and Bedrock 26.40 through 26.71", text)
        self.assertIn("launcher | required | 0.20 | check upstream", text)
        self.assertIn("fabric | API | required | 1.0 | available | 2.1-fabric | aBCd1234", text)
        self.assertIn("fabric | Sit | catalog | 1.0 | available | 2.1-fabric | aBCd1234", text)
        self.assertIn("neoforge | Sit | catalog | 1.0 | available | 2.1-neoforge | aBCd1234", text)
        self.assertIn(f"2.13.10 build {self.latest['build']}", text)
        self.assertNotIn("blocking", text)

    def test_a_missing_match_only_blocks_its_loader_and_does_not_fail_the_job(self):
        self.mojang = None
        self.updates["neoforge"] = {}
        for match in self.updates["fabric"].values():
            match["game_versions"] = ["26.6"]
        status, text = self.run_pins("--readiness", "26.6")
        self.assertEqual([post["game_versions"] for post in self.posts], [["26.6"], ["26.6"]])
        self.assertEqual(status, 0, text)
        self.assertIn("neoforge | Sit | catalog | 1.0 | blocking", text)
        self.assertIn("fabric | Sit | catalog | 1.0 | available | 2.1-fabric | aBCd1234", text)

    def test_untrustworthy_updates_do_not_become_blockers(self):
        digest, = self.updates["neoforge"]
        valid = self.updates["neoforge"][digest]
        for bad in (None, [], OSError("offline"), {"error": "busy"}, {digest: None},
                    {digest: dict(valid, loaders=["fabric"])}, {digest: dict(valid, game_versions=["26.3"])},
                    {digest: dict(valid, version_number="")}, {digest: dict(valid, project_id="other")},
                    {digest: dict(valid, id="bad")}, {digest: dict(valid, version_type="bad")}):
            with self.subTest(bad=bad):
                self.updates["neoforge"] = bad
                status, text = self.run_pins("--readiness")
                self.assertEqual(status, 1)
                self.assertIn("neoforge | Sit | catalog | 1.0 | unknown", text)
                self.assertNotIn("blocking", text)
                self.assertIn("API | required | 1.0 | available", text)

    def test_newer_support_in_either_edition_fails_even_with_the_same_build(self):
        self.latest_version = self.pinned["version"]
        self.geyser["versions"] = [self.latest_version]
        self.latest.update(version=self.latest_version, build=self.pinned["build"])
        original = self.page
        for old, new, edition in (("26.71", "26.100", "Bedrock"), ("26.4.1", "26.10", "Java")):
            with self.subTest(edition=edition):
                self.page = original.replace(old, new)
                status, text = self.run_pins("--readiness")
                self.assertEqual(status, 1)
                self.assertIn(f"Geyser {self.latest_version} build {self.pinned['build']}", text)
                self.assertIn(f"Geyser now supports {edition} {new}", text)

    def test_single_bedrock_and_java_ranges_still_name_new_support(self):
        for separator in (" - ", "/", " &ndash; "):
            with self.subTest(separator=separator):
                self.page = f"Geyser currently supports Minecraft Bedrock 26.80 and Minecraft Java 26.4.1{separator}26.5."
                status, text = self.run_pins("--readiness")
                self.assertEqual(status, 1, text)
                self.assertIn("Geyser now supports Bedrock 26.80 and Java 26.5", text)

    def test_prerelease_matches_are_labelled_and_remain_available(self):
        match, = self.updates["neoforge"].values()
        for kind in ("alpha", "beta"):
            with self.subTest(kind=kind):
                match["version_type"] = kind
                status, text = self.run_pins("--readiness")
                self.assertEqual(status, 0, text)
                self.assertIn(f"available | 2.1-neoforge ({kind}) | aBCd1234", text)

    def test_patch_zero_does_not_change_support(self):
        self.content["minecraft_version"] = "26.4"
        self.page = self.page.replace("26.71", "26.71.0").replace("26.4.1", "26.4.0")
        with patch.object(check_pins, "PINNED_JAVA", "26.4"):
            status, text = self.run_pins("--readiness")
        self.assertEqual(status, 0, text)

    def test_a_changed_pin_requires_a_fresh_support_baseline(self):
        self.content["loaders"]["neoforge"]["artifacts"][0]["build"] += 1
        status, text = self.run_pins("--readiness")
        self.assertEqual(status, 1)
        self.assertIn("Geyser support baseline for neoforge", text)

    def test_unknown_upstreams_fail_and_name_the_source(self):
        for field, value, source in (("page", "Maintenance", "Geyser"),
                                     ("page", self.page.replace("26.40", "26.80"), "Geyser"),
                                     ("geyser", {"project_id": "geyser", "versions": ["2.12.1", "2.14.0"]}, "Geyser"),
                                     ("latest", {}, "Geyser"),
                                     ("mojang", {"latest": {"snapshot": "26.5"}}, "Mojang")):
            with self.subTest(field=field), patch.object(self, field, value):
                status, text = self.run_pins("--readiness")
                self.assertEqual(status, 1)
                self.assertRegex(text, source + ".*unknown")

    def test_changed_bytes_anywhere_fail_before_modrinth_lookup(self):
        url = "https://example.org/nested"
        self.content["extra"] = [{"name": "other", "url": url, "sha256": self.download(url)}]
        self.files[url] = b"changed"
        status, text = self.run_pins("--readiness")
        self.assertEqual(status, 1)
        self.assertIn("MISMATCH other", text)
        self.assertFalse(self.posts)

    def test_readiness_uses_the_same_cli_mode_as_the_weekly_job(self):
        for flag in ("--readiness=latest", "--readiness="):
            with self.subTest(flag=flag):
                status, text = self.run_pins(flag)
                self.assertEqual(status, 0, text)
                self.assertIn("Minecraft Java 26.5 readiness", text)

    def test_cli_rejects_conflicting_requests_before_any_download(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.run_pins("--readiness", "26.4", "--modrinth-version", "AbCd1234")
        self.assertEqual(self.fetched, [])

    def test_readiness_checks_every_pin_even_when_the_url_repeats(self):
        pin = self.content["mods"]["sit"]
        self.content["extra"] = [{"name": "alias", "url": pin["url"], "sha256": OTHER}]
        status, text = self.run_pins("--readiness")
        self.assertEqual(status, 1)
        self.assertIn("MISMATCH alias", text)
        self.assertEqual(self.fetched.count(pin["url"]), 1)
        self.assertFalse(self.posts)

    def test_default_is_still_integrity_only(self):
        self.mojang = None
        self.latest = OSError("offline")
        status, _ = self.run_pins()
        self.assertEqual(status, 0)
        self.assertCountEqual(self.fetched, self.files.keys())
        self.assertFalse(self.posts)


if __name__ == "__main__":
    unittest.main()
