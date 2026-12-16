import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import mod_profiles as profiles


PROFILE = {"schema_version": 1, "world": "creative", "mods": {"sit": {"enabled": True}}}
MOD = {"id": "sit", "enabled": False, "version": "1.2"}
WORLD = {"id": "creative", "mods": [MOD]}


class ModProfileTests(unittest.TestCase):
    def test_profile_requires_exact_keys_types_and_identifiers(self):
        for data in (None, [], {}, {**PROFILE, "other": 1}, {k: PROFILE[k] for k in ("world", "mods")},
                     *[{**PROFILE, "schema_version": v} for v in (None, True, "1", 1.0, 0, 2)],
                     *[{**PROFILE, "world": w} for w in (None, "", "none", "Creative", "a/b", "a\n", "a" * 33)],
                     *[{**PROFILE, "mods": m} for m in (None, [], {}, {"bad id": {"enabled": True}},
                                                         {"a" * 33: {"enabled": False}})]):
            with self.subTest(data=data), self.assertRaises(ValueError):
                profiles.parse_profile(json.dumps(data))
        for entry in (None, {}, True, {"enabled": False, "extra": 1},
                      *[{"enabled": v} for v in (0, 1, "true", None)],
                      *[{"enabled": True, "version": v} for v in (None, 1, "", " ", " 1.2 ", "1\n", "1\r2", "a\u2028b")]):
            with self.subTest(entry=entry), self.assertRaises(ValueError):
                profiles.parse_profile(json.dumps({**PROFILE, "mods": {"sit": entry}}))
        with self.assertRaises(ValueError):
            profiles.parse_profile('{"schema_version":1,"world":"creative","mods":{"a":{"enabled":true,"enabled":false}}}')

    def test_live_list_rejects_ambiguous_or_malformed_mod_settings(self):
        bad_mods = (None, {}, {"id": "sit"}, {**MOD, "id": "a\n"}, {**MOD, "enabled": 0},
                    {**MOD, "version": 3}, {**MOD, "version": "1\n2"})
        for worlds in (None, [], {}, [WORLD, WORLD], [None], [{"id": "creative"}], [{**WORLD, "mods": [MOD, MOD]}],
                       *[[{**WORLD, "mods": [bad]}] for bad in bad_mods]):
            with self.subTest(worlds=worlds), self.assertRaises(ValueError):
                profiles.parse_world(json.dumps({"worlds": worlds}), "creative")

    def test_a_profile_without_versions_uses_the_catalog_version_for_the_preview(self):
        profile = profiles.parse_profile(json.dumps(PROFILE))
        world = profiles.parse_world(json.dumps({"worlds": [WORLD]}), "creative")
        self.assertEqual(profiles.plan_changes(profile, world), [profiles.PlannedChange("sit", False, True, "1.2")])
        pinned = profiles.parse_profile(json.dumps({**PROFILE, "mods": {"sit": {"enabled": True, "version": "1.2"}}}))
        unversioned = {**WORLD, "mods": [{"id": "sit", "enabled": True}]}
        with self.assertRaises(ValueError):
            profiles.plan_changes(pinned, profiles.parse_world(json.dumps({"worlds": [unversioned]}), "creative"))

    def test_failed_replacement_preserves_the_old_file_and_cleans_up_the_temp_file(self):
        world = profiles.parse_world(json.dumps({"worlds": [WORLD]}), "creative")
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "saved.json"
            target.write_text("old contents")
            with patch("os.replace", side_effect=OSError), self.assertRaises(OSError):
                profiles.save_profile(target, world)
            self.assertEqual(target.read_text(), "old contents")
            self.assertEqual(list(target.parent.iterdir()), [target])


if __name__ == "__main__":
    unittest.main()
