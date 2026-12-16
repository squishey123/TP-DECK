"""Regression tests for persistent user data surviving application updates.

Covers tp_deck/user_data.py (data-dir resolution, legacy migration, module
rebinding) and the updater/build protections for KEEP_FILE_NAMES inside the
install directory. Every test works on temporary directories only - it never
touches the real installation or the real cache files.
"""

import json
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tp_deck import updater, user_data


class _TempRoot(unittest.TestCase):
    """Gives each test a private temp root that is removed afterwards."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="tpdeck-userdata-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)


class UserDataDirTests(_TempRoot):
    def test_env_override_wins(self):
        with mock.patch.dict(os.environ, {"TPDECK_DATA_DIR": str(self.root / "custom")}):
            self.assertEqual(user_data.user_data_dir(), self.root / "custom")

    def test_localappdata_default(self):
        env = dict(os.environ)
        env.pop("TPDECK_DATA_DIR", None)
        env["LOCALAPPDATA"] = str(self.root / "Local")
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(user_data.user_data_dir(), self.root / "Local" / "TP-DECK")

    def test_home_fallback_without_localappdata(self):
        env = dict(os.environ)
        env.pop("TPDECK_DATA_DIR", None)
        env.pop("LOCALAPPDATA", None)
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(Path, "home", return_value=self.root / "home"):
            self.assertEqual(user_data.user_data_dir(), self.root / "home" / ".tp-deck")

    def test_default_dir_is_outside_the_install_root(self):
        # Architectural invariant: the data dir must never live inside the
        # install folder, or an update that replaces the folder can wipe it.
        from tp_deck.chrome_launcher import app_root

        env = dict(os.environ)
        env.pop("TPDECK_DATA_DIR", None)
        env["LOCALAPPDATA"] = str(self.root / "Local")
        with mock.patch.dict(os.environ, env, clear=True):
            resolved = user_data.user_data_dir()
        self.assertFalse(resolved.is_relative_to(app_root()))


class UserDataPathTests(_TempRoot):
    def test_existing_target_wins_over_legacy(self):
        data = self.root / "data"
        data.mkdir()
        (data / "sku_overrides.json").write_text('{"new": true}')
        legacy_file = self.root / "pkg" / "sku_overrides.json"
        legacy_file.parent.mkdir()
        legacy_file.write_text('{"old": true}')
        with mock.patch.object(user_data, "legacy_path", return_value=legacy_file):
            resolved = user_data.user_data_path("sku_overrides.json", data_dir=data)
        self.assertEqual(resolved, data / "sku_overrides.json")

    def test_legacy_fallback_when_target_missing(self):
        # Pre-migration (or failed migration): the app must keep using the
        # file in place instead of silently starting with an empty cache.
        data = self.root / "data"
        data.mkdir()
        legacy_file = self.root / "pkg" / "sku_overrides.json"
        legacy_file.parent.mkdir()
        legacy_file.write_text('{"old": true}')
        with mock.patch.object(user_data, "legacy_path", return_value=legacy_file):
            resolved = user_data.user_data_path("sku_overrides.json", data_dir=data)
        self.assertEqual(resolved, legacy_file)

    def test_fresh_install_returns_target_and_creates_nothing(self):
        missing_legacy = self.root / "nowhere" / "brand_new.json"
        with mock.patch.object(user_data, "legacy_path", return_value=missing_legacy):
            resolved = user_data.user_data_path("brand_new.json", data_dir=self.root / "data")
        self.assertEqual(resolved, self.root / "data" / "brand_new.json")
        self.assertFalse(resolved.exists())


class EnsureUserDataDirTests(_TempRoot):
    def test_creates_missing_directory(self):
        target = self.root / "deep" / "TP-DECK"
        self.assertTrue(user_data.ensure_user_data_dir(target))
        self.assertTrue(target.is_dir())

    def test_inaccessible_target_reports_failure_without_raising(self):
        blocker = self.root / "blocker"
        blocker.write_text("I am a file, not a directory")
        self.assertFalse(user_data.ensure_user_data_dir(blocker / "sub"))


class MigrateLegacyUserDataTests(_TempRoot):
    def _make_legacy(self, contents=None):
        legacy = self.root / "install" / "tp_deck"
        legacy.mkdir(parents=True)
        for index, name in enumerate(user_data.KEEP_FILE_NAMES):
            body = (contents or {}).get(
                name, json.dumps({"file": name, "entries": [index, "data"]}).encode()
            )
            (legacy / name).write_bytes(body)
        return legacy

    def test_copies_every_file_verbatim_and_keeps_legacy(self):
        legacy = self._make_legacy()
        data = self.root / "userdata"
        results = user_data.migrate_legacy_user_data(legacy_root=legacy, data_dir=data)
        self.assertEqual(results, {name: True for name in user_data.KEEP_FILE_NAMES})
        for name in user_data.KEEP_FILE_NAMES:
            self.assertEqual((data / name).read_bytes(), (legacy / name).read_bytes())
            # Data preservation first: the legacy copy is never deleted.
            self.assertTrue((legacy / name).exists())

    def test_fresh_install_migrates_nothing(self):
        legacy = self.root / "install" / "tp_deck"
        legacy.mkdir(parents=True)
        data = self.root / "userdata"
        results = user_data.migrate_legacy_user_data(legacy_root=legacy, data_dir=data)
        self.assertEqual(results, {name: False for name in user_data.KEEP_FILE_NAMES})
        self.assertFalse(data.exists())  # nothing copied -> no directory created

    def test_repeated_updates_are_idempotent(self):
        legacy = self._make_legacy()
        data = self.root / "userdata"
        first = user_data.migrate_legacy_user_data(legacy_root=legacy, data_dir=data)
        snapshot = {name: (data / name).read_bytes() for name in user_data.KEEP_FILE_NAMES}
        # Simulate several further update cycles touching nothing else.
        for _ in range(3):
            second = user_data.migrate_legacy_user_data(legacy_root=legacy, data_dir=data)
            self.assertEqual(second, first)
            for name in user_data.KEEP_FILE_NAMES:
                self.assertEqual((data / name).read_bytes(), snapshot[name])
                self.assertEqual((legacy / name).read_bytes(), snapshot[name])

    def test_existing_target_is_never_overwritten(self):
        legacy = self._make_legacy({"settings.json": b'{"from": "legacy"}'})
        data = self.root / "userdata"
        data.mkdir()
        (data / "settings.json").write_bytes(b'{"from": "live"}')
        results = user_data.migrate_legacy_user_data(legacy_root=legacy, data_dir=data)
        self.assertTrue(results["settings.json"])
        self.assertEqual((data / "settings.json").read_bytes(), b'{"from": "live"}')

    def test_copy_failure_preserves_legacy_and_leaves_no_part(self):
        legacy = self._make_legacy()
        data = self.root / "userdata"
        with mock.patch("shutil.copy2", side_effect=OSError("disk on fire")):
            results = user_data.migrate_legacy_user_data(legacy_root=legacy, data_dir=data)
        self.assertEqual(results, {name: False for name in user_data.KEEP_FILE_NAMES})
        for name in user_data.KEEP_FILE_NAMES:
            self.assertTrue((legacy / name).exists())  # original untouched
        self.assertFalse((data / "settings.json").exists())
        self.assertEqual(list(data.glob("*.part")), [])

    def test_interrupted_copy_leaves_no_partial_target(self):
        legacy = self._make_legacy({"sku_overrides.json": b'{"A": 1}' * 500})
        data = self.root / "userdata"

        def half_write(src, dst, *args, **kwargs):
            Path(dst).write_bytes(b'{"truncated": ')
            raise OSError("interrupted mid-copy")

        with mock.patch("shutil.copy2", side_effect=half_write):
            results = user_data.migrate_legacy_user_data(legacy_root=legacy, data_dir=data)
        self.assertFalse(results["sku_overrides.json"])
        self.assertFalse((data / "sku_overrides.json").exists())  # no half-written cache
        self.assertEqual(list(data.glob("*.part")), [])           # temp cleaned up
        self.assertTrue((legacy / "sku_overrides.json").exists())

    def test_inaccessible_data_dir_is_safe_and_diagnosable(self):
        legacy = self._make_legacy()
        data = self.root / "userdata"
        data.write_text("I am a file, not a directory")  # mkdir must fail
        with self.assertLogs("tpdeck", level="ERROR"):
            results = user_data.migrate_legacy_user_data(legacy_root=legacy, data_dir=data)
        self.assertEqual(results, {name: False for name in user_data.KEEP_FILE_NAMES})
        for name in user_data.KEEP_FILE_NAMES:
            self.assertTrue((legacy / name).exists())

    def test_corrupt_legacy_is_copied_verbatim_and_loader_stays_safe(self):
        corrupt = b"{not json at all"
        legacy = self._make_legacy({"sku_overrides.json": corrupt})
        data = self.root / "userdata"
        user_data.migrate_legacy_user_data(legacy_root=legacy, data_dir=data)
        # Migration never "fixes" or discards content it does not understand.
        self.assertEqual((data / "sku_overrides.json").read_bytes(), corrupt)
        from tp_deck import sku_overrides

        with mock.patch.object(sku_overrides, "OVERRIDES_PATH", data / "sku_overrides.json"):
            # The loader degrades to empty instead of crashing on bad JSON.
            self.assertEqual(sku_overrides.load_overrides(), {})


class RebindModulePathsTests(_TempRoot):
    def test_rebind_points_migrated_modules_at_the_new_dir(self):
        import importlib

        legacy = self.root / "install" / "tp_deck"
        legacy.mkdir(parents=True)
        (legacy / "settings.json").write_bytes(b'{"mode": "single"}')
        (legacy / "sku_overrides.json").write_bytes(b'{"SKU-1": {"sister": "S-2"}}')
        data = self.root / "userdata"
        results = user_data.migrate_legacy_user_data(legacy_root=legacy, data_dir=data)
        self.assertTrue(results["settings.json"])
        self.assertFalse(results["sku_location_cache.json"])  # no legacy file

        modules = {
            mod_name: importlib.import_module(mod_name)
            for mod_name, _attr, _name in user_data.MODULE_PATH_ATTRS
        }
        saved = [
            (module, attr, getattr(module, attr))
            for module, attr, _name in
            ((modules[m], a, n) for m, a, n in user_data.MODULE_PATH_ATTRS)
        ]
        self.addCleanup(
            lambda: [setattr(mod, attr, value) for mod, attr, value in saved]
        )

        rebound = user_data.rebind_module_paths(results, data_dir=data)
        self.assertEqual(
            modules["tp_deck.settings_manager"].SETTINGS_PATH, data / "settings.json"
        )
        self.assertEqual(
            modules["tp_deck.sku_overrides"].OVERRIDES_PATH, data / "sku_overrides.json"
        )
        # locators.py reads and writes settings.json too; it must follow the
        # same binding or the session would have two sources of truth.
        self.assertEqual(modules["tp_deck.locators"].SETTINGS_PATH, data / "settings.json")
        # A name whose migration did not happen keeps its current binding.
        cache_before = next(
            value for mod, attr, value in saved
            if mod is modules["tp_deck.sku_cache"] and attr == "CACHE_PATH"
        )
        self.assertEqual(modules["tp_deck.sku_cache"].CACHE_PATH, cache_before)
        self.assertIn("settings.json", rebound)
        self.assertNotIn("sku_location_cache.json", rebound)


class UpdateSimulationTests(_TempRoot):
    """Simulates the real update lifecycle on temporary directories."""

    def _fake_install(self):
        pkg = self.root / "install" / "tp_deck"
        pkg.mkdir(parents=True)
        originals = {}
        for index, name in enumerate(user_data.KEEP_FILE_NAMES):
            body = json.dumps({"file": name, "entries": [index, "payload"]}).encode()
            (pkg / name).write_bytes(body)
            originals[name] = body
        return pkg, originals

    def test_snapshot_and_helper_restore_logic_preserve_every_keep_file(self):
        pkg, originals = self._fake_install()
        backup = updater.snapshot_keep_files(pkg.parent)
        self.assertIsNotNone(backup)
        # Simulate an update that wipes the persistent files from the folder.
        for name in user_data.KEEP_FILE_NAMES:
            (pkg / name).unlink()
        # Mirror the helper's second safety net: restore any keep file that
        # did not survive from the snapshot, never overwriting one that did.
        for path in backup.rglob("*"):
            if not path.is_file():
                continue
            target = pkg.parent / path.relative_to(backup)
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)
        for name in user_data.KEEP_FILE_NAMES:
            self.assertEqual((pkg / name).read_bytes(), originals[name])

    def test_migrated_install_survives_a_folder_replacing_update(self):
        # The architectural guarantee: once data is migrated outside the
        # install directory, replacing the folder cannot touch it at all.
        pkg, originals = self._fake_install()
        install_root = pkg.parent
        data = self.root / "userdata"
        user_data.migrate_legacy_user_data(legacy_root=pkg, data_dir=data)
        for name in user_data.KEEP_FILE_NAMES:
            resolved = user_data.user_data_path(name, data_dir=data)
            self.assertFalse(resolved.is_relative_to(install_root))
            self.assertEqual(resolved.read_bytes(), originals[name])
        # Wipe the entire simulated install; migrated data must survive.
        shutil.rmtree(install_root)
        for name in user_data.KEEP_FILE_NAMES:
            self.assertEqual((data / name).read_bytes(), originals[name])

    def test_helper_template_protects_every_keep_name(self):
        # Drift guard: the helper script hardcodes its own copy of the keep
        # list, so it must stay identical to the declared persistent files.
        script = updater._HELPER_PS1
        keep_line = next(
            line for line in script.splitlines() if "$keepNames = @(" in line
        )
        xf_line = next(line for line in script.splitlines() if "/XF" in line)
        for name in user_data.KEEP_FILE_NAMES:
            self.assertIn(f"'{name}'", keep_line, f"{name} missing from helper $keepNames")
            self.assertIn(name, xf_line, f"{name} missing from robocopy /XF")

    def test_build_exclusions_are_persistent_names(self):
        # Drift guard: whatever the build zip excludes must be a subset of
        # the declared persistent user-data files. The build filter excludes
        # cache files from the packaged tp_deck dir via a -notin @(...) list;
        # settings.json is deliberately shipped as the fresh-install default,
        # and existing installs keep theirs through the helper's keep-list
        # and the pre-update snapshot.
        ps1 = (
            Path(__file__).resolve().parent.parent / "scripts" / "build_release.ps1"
        ).read_text(encoding="utf-8")
        match = re.search(r"-notin\s*@\(([^)]*)\)", ps1)
        self.assertIsNotNone(
            match, "could not find the -notin exclusion list in build_release.ps1"
        )
        excluded = set(re.findall(r'"([^"]+)"', match.group(1)))
        self.assertTrue(excluded)
        stray = excluded - set(user_data.KEEP_FILE_NAMES)
        self.assertFalse(stray, f"build excludes names that are not persistent data: {stray}")


if __name__ == "__main__":
    unittest.main()
