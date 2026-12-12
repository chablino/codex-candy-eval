import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from claude_plugin_state import (
    ClaudePluginStateError,
    ClaudePluginStateStore,
    RuntimeSnapshot,
    effective_plugins,
    enabled_view,
    installed_plugin_settings,
    read_installed_plugins,
    repair_install_paths,
)


PLUGIN = "superpowers@claude-plugins-official"
OTHER = "frontend-design@claude-plugins-official"
BOTH = frozenset({PLUGIN, OTHER})


class ImportTests(unittest.TestCase):
    def test_module_imports_where_fcntl_is_missing(self):
        completed = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; sys.modules['fcntl'] = None; import claude_plugin_state",
            ],
            cwd=Path(__file__).resolve().parent.parent,
            capture_output=True,
            text=True,
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)


class PluginViewTests(unittest.TestCase):
    def test_uninstalled_plugin_settings_are_omitted_without_erasing_preferences(self):
        for value in (True, False, ["^1.0"]):
            with self.subTest(value=value):
                preferences = {PLUGIN: value, OTHER: False}
                self.assertEqual(
                    installed_plugin_settings(preferences, frozenset({OTHER})),
                    {OTHER: False},
                )
                self.assertEqual(preferences[PLUGIN], value)
                self.assertEqual(installed_plugin_settings(preferences, BOTH), preferences)

    def test_unknown_installs_do_not_restore_stale_enables(self):
        with self.assertRaisesRegex(ClaudePluginStateError, "installation record"):
            installed_plugin_settings({PLUGIN: True}, None)

    def test_enabled_view_matches_claude_code(self):
        self.assertEqual(
            enabled_view(
                {"a": True, "b": False, "c": ["^1.0"], "d": "yes", "e": None}
            ),
            {"a": True, "b": False, "c": True, "d": False, "e": False},
        )

    def test_saved_switches_override_baseline_and_keep_other_values(self):
        baseline = {PLUGIN: True, "pinned@m": ["^1.0"]}

        effective = effective_plugins(baseline, {PLUGIN: False, OTHER: True})

        self.assertEqual(
            effective, {PLUGIN: False, "pinned@m": ["^1.0"], OTHER: True}
        )
        self.assertEqual(baseline, {PLUGIN: True, "pinned@m": ["^1.0"]})


class InstalledPluginsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.plugins_root = Path(directory.name)
        self.record = self.plugins_root / "installed_plugins.json"

    def test_missing_record_means_nothing_installed(self):
        self.assertEqual(read_installed_plugins(self.plugins_root), frozenset())

    def test_record_keys_are_installed_ids(self):
        self.record.write_text(
            json.dumps({"version": 2, "plugins": {PLUGIN: [{}], OTHER: [{}]}}),
            "utf-8",
        )

        self.assertEqual(read_installed_plugins(self.plugins_root), BOTH)

    def test_unreadable_record_is_unknown(self):
        for payload in (
            "{", "[]", '{"plugins": []}', '{"plugins":{"p@m":true}}',
            '{"plugins":{"p@m":["bad record"]}}',
        ):
            with self.subTest(payload=payload):
                self.record.write_text(payload, "utf-8")

                self.assertIsNone(read_installed_plugins(self.plugins_root))

    def test_empty_install_array_is_not_an_installed_plugin(self):
        self.record.write_text(json.dumps({"version": 2, "plugins": {
            PLUGIN: [], OTHER: [{"scope": "user"}],
        }}))
        self.assertEqual(read_installed_plugins(self.plugins_root), frozenset({OTHER}))


class StoreTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.store = ClaudePluginStateStore(self.home)

    def sync(self, provider_id, baseline, initial, final, installed=(BOTH, BOTH)):
        self.store.apply_runtime_changes(
            provider_id,
            baseline,
            RuntimeSnapshot(initial, installed[0]),
            RuntimeSnapshot(final, installed[1]),
        )

    def write_raw(self, provider_id, text):
        path = self.store._sidecar_path(provider_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, "utf-8")

    def test_missing_sidecar_loads_empty(self):
        self.assertEqual(self.store.load_provider_plugins("provider-a"), {})

    def test_disabling_baseline_plugin_saves_sparse_false(self):
        baseline = {PLUGIN: True, OTHER: True}

        self.sync("provider-a", baseline, baseline, {PLUGIN: False, OTHER: True})

        self.assertEqual(
            self.store.load_provider_plugins("provider-a"), {PLUGIN: False}
        )
        path = self.store._sidecar_path("provider-a")
        self.assertEqual(
            json.loads(path.read_text("utf-8")),
            {"version": 1, "provider_id": "provider-a", "plugins": {PLUGIN: False}},
        )
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)

    def test_returning_to_baseline_removes_sidecar(self):
        baseline = {PLUGIN: True}
        self.sync("provider-a", baseline, baseline, {PLUGIN: False})

        self.sync("provider-a", baseline, {PLUGIN: False}, {PLUGIN: True})

        self.assertFalse(self.store._sidecar_path("provider-a").exists())
        self.assertEqual(self.store.load_provider_plugins("provider-a"), {})

    def test_unchanged_window_writes_nothing(self):
        self.sync("provider-a", {PLUGIN: True}, {PLUGIN: True}, {PLUGIN: True})

        self.assertFalse(self.store.state_root.exists())

    def test_uninstall_clears_saved_enables_everywhere_and_keeps_disables(self):
        self.sync("provider-b", {}, {}, {PLUGIN: True})
        self.sync("provider-c", {PLUGIN: True}, {PLUGIN: True}, {PLUGIN: False})

        self.sync("provider-a", {}, {}, {}, installed=(BOTH, frozenset({OTHER})))

        self.assertEqual(self.store.load_provider_plugins("provider-b"), {})
        self.assertFalse(self.store._sidecar_path("provider-b").exists())
        self.assertEqual(
            self.store.load_provider_plugins("provider-c"), {PLUGIN: False}
        )
        self.assertEqual(self.store.load_provider_plugins("provider-a"), {})

    def test_uninstalling_baseline_plugin_saves_disable_for_current_provider(self):
        self.sync(
            "provider-a",
            {PLUGIN: True},
            {PLUGIN: True},
            {},
            installed=(frozenset({PLUGIN}), frozenset()),
        )

        self.assertEqual(
            self.store.load_provider_plugins("provider-a"), {PLUGIN: False}
        )

    def test_unknown_install_record_skips_uninstall_cleanup(self):
        self.sync("provider-b", {}, {}, {PLUGIN: True})

        for installed in ((BOTH, None), (None, frozenset())):
            with self.subTest(installed=installed):
                self.sync("provider-a", {}, {}, {}, installed=installed)

                self.assertEqual(
                    self.store.load_provider_plugins("provider-b"), {PLUGIN: True}
                )

    def test_stale_window_cannot_save_enable_for_uninstalled_plugin(self):
        self.sync("provider-a", {}, {PLUGIN: False}, {PLUGIN: True},
                  installed=(BOTH, frozenset({OTHER})))
        self.assertEqual(self.store.load_provider_plugins("provider-a"), {})

    def test_concurrent_windows_keep_both_changes(self):
        baseline = {PLUGIN: True, OTHER: True}

        self.sync("provider-a", baseline, baseline, {PLUGIN: False, OTHER: True})
        self.sync("provider-a", baseline, baseline, {PLUGIN: True, OTHER: False})
        self.sync("provider-a", baseline, baseline, baseline)

        self.assertEqual(
            self.store.load_provider_plugins("provider-a"),
            {PLUGIN: False, OTHER: False},
        )

    def test_invalid_sidecars_are_rejected_with_reset_hint(self):
        cases = (
            "{",
            '{"version": 2, "provider_id": "provider-a", "plugins": {}}',
            '{"version": 1, "provider_id": "provider-a", "plugins": {"x@m": "yes"}}',
            '{"version": 1, "provider_id": "provider-b", "plugins": {}}',
            '{"version": 1, "provider_id": "provider-a", "plugins": {}, "extra": 1}',
        )
        for text in cases:
            with self.subTest(text=text):
                self.write_raw("provider-a", text)

                with self.assertRaises(ClaudePluginStateError) as raised:
                    self.store.load_provider_plugins("provider-a")

                self.assertIn("--reset-plugin-state", str(raised.exception))

    def test_reset_removes_corrupt_sidecar(self):
        self.write_raw("provider-a", "{")

        self.store.reset_provider("provider-a")

        self.assertEqual(self.store.load_provider_plugins("provider-a"), {})

    def test_profile_directory_is_deterministic_private_and_distinct_per_provider(self):
        first = self.store.ensure_profile_directory("provider-a")
        second = self.store.ensure_profile_directory("provider-b")

        self.assertEqual(first, self.store.profile_directory("provider-a"))
        self.assertNotEqual(first, second)
        self.assertEqual(stat.S_IMODE(first.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(first.parent.stat().st_mode), 0o700)

    def test_sync_profile_changes_converges_overlapping_toggles_and_reversals(self):
        baseline = {PLUGIN: True, OTHER: True}

        # Window 1 disables PLUGIN, Window 2 disables OTHER, Window 1 exits first.
        self.store.sync_profile_changes(
            "provider-a",
            baseline,
            RuntimeSnapshot(baseline, BOTH),
            RuntimeSnapshot({PLUGIN: False, OTHER: False}, BOTH),
        )
        self.assertEqual(
            self.store.load_provider_plugins("provider-a"),
            {PLUGIN: False, OTHER: False},
        )

        # Window 2 then re-enables OTHER back to baseline and exits.
        self.store.sync_profile_changes(
            "provider-a",
            baseline,
            RuntimeSnapshot({PLUGIN: False, OTHER: True}, BOTH),
            RuntimeSnapshot({PLUGIN: False, OTHER: True}, BOTH),
        )
        self.assertEqual(
            self.store.load_provider_plugins("provider-a"),
            {PLUGIN: False},
        )

    def test_sync_profile_changes_ignores_unseen_plugins_installed_elsewhere(self):
        baseline = {PLUGIN: True, OTHER: True}

        # Window launched when only PLUGIN was installed; OTHER was installed later.
        self.store.sync_profile_changes(
            "provider-a",
            baseline,
            RuntimeSnapshot({PLUGIN: True}, frozenset({PLUGIN})),
            RuntimeSnapshot({PLUGIN: True}, BOTH),
        )

        self.assertEqual(self.store.load_provider_plugins("provider-a"), {})
        self.assertFalse(self.store._sidecar_path("provider-a").exists())

    def test_sync_profile_changes_preserves_saved_disable_while_uninstalled(self):
        baseline = {PLUGIN: True}
        self.store.sync_profile_changes(
            "provider-a",
            baseline,
            RuntimeSnapshot({PLUGIN: True}, frozenset({PLUGIN})),
            RuntimeSnapshot({}, frozenset()),
        )
        self.assertEqual(
            self.store.load_provider_plugins("provider-a"), {PLUGIN: False}
        )

        # Subsequent window while PLUGIN is still uninstalled does not erase disable.
        self.store.sync_profile_changes(
            "provider-a",
            baseline,
            RuntimeSnapshot({}, frozenset()),
            RuntimeSnapshot({}, frozenset()),
        )
        self.assertEqual(
            self.store.load_provider_plugins("provider-a"), {PLUGIN: False}
        )


class InstallPathRepairTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.shared = self.root / "shared"
        self.temporary_root = self.root / "tmp"
        self.temporary_root.mkdir()
        self.cache = self.shared / "plugins" / "cache" / "mkt" / "demo" / "1.0.0"
        self.cache.mkdir(parents=True)
        self.marketplace = self.shared / "plugins" / "marketplaces" / "mkt"
        self.marketplace.mkdir(parents=True)
        self.installed = self.shared / "plugins" / "installed_plugins.json"
        self.known = self.shared / "plugins" / "known_marketplaces.json"

    def overlay(self, name="codex-candy-eval-claude-abc", exists=True):
        path = self.temporary_root / name
        if exists:
            path.mkdir()
        return path

    def write_records(self, plugin_path, marketplace_path):
        self.installed.write_text(
            json.dumps(
                {
                    "version": 2,
                    "plugins": {
                        "demo@mkt": [
                            {"scope": "user", "installPath": plugin_path}
                        ],
                        "kept@mkt": [
                            {"scope": "user", "installPath": "/elsewhere/kept"}
                        ],
                    },
                }
            ),
            "utf-8",
        )
        self.installed.chmod(0o644)
        self.known.write_text(
            json.dumps(
                {
                    "mkt": {
                        "source": {"source": "github", "repo": "o/r"},
                        "installLocation": marketplace_path,
                    }
                }
            ),
            "utf-8",
        )

    def recorded(self):
        installed = json.loads(self.installed.read_text("utf-8"))["plugins"]
        known = json.loads(self.known.read_text("utf-8"))
        return (
            installed["demo@mkt"][0]["installPath"],
            installed["kept@mkt"][0]["installPath"],
            known["mkt"]["installLocation"],
        )

    def test_active_overlay_records_point_at_shared_home(self):
        overlay = self.overlay()
        self.write_records(
            str(overlay / "plugins/cache/mkt/demo/1.0.0"),
            str(overlay / "plugins/marketplaces/mkt"),
        )

        count = repair_install_paths(
            self.shared, self.temporary_root, active_overlay=overlay
        )

        self.assertEqual(count, 2)
        self.assertEqual(
            self.recorded(),
            (str(self.cache), "/elsewhere/kept", str(self.marketplace)),
        )
        self.assertEqual(stat.S_IMODE(self.installed.stat().st_mode), 0o644)

    def test_other_running_window_records_are_kept_at_exit(self):
        active = self.overlay("codex-candy-eval-claude-abc")
        other = self.overlay("codex-candy-eval-claude-def")
        plugin_path = str(other / "plugins/cache/mkt/demo/1.0.0")
        marketplace_path = str(other / "plugins/marketplaces/mkt")
        self.write_records(plugin_path, marketplace_path)

        count = repair_install_paths(
            self.shared, self.temporary_root, active_overlay=active
        )

        self.assertEqual(count, 0)
        self.assertEqual(
            self.recorded(), (plugin_path, "/elsewhere/kept", marketplace_path)
        )

    def test_startup_repairs_only_finished_windows_with_shared_copy(self):
        gone = self.overlay("codex-candy-eval-claude-gone", exists=False)
        running = self.overlay("codex-candy-eval-claude-run")
        running_path = str(running / "plugins/marketplaces/mkt")
        self.write_records(str(gone / "plugins/cache/mkt/demo/1.0.0"), running_path)

        self.assertEqual(repair_install_paths(self.shared, self.temporary_root), 1)
        self.assertEqual(
            self.recorded(), (str(self.cache), "/elsewhere/kept", running_path)
        )

        missing = str(gone / "plugins/cache/mkt/missing/1.0.0")
        self.write_records(missing, running_path)
        self.assertEqual(repair_install_paths(self.shared, self.temporary_root), 0)
        self.assertEqual(self.recorded()[0], missing)

    def test_unrelated_paths_are_ignored(self):
        for plugin_path in (
            str(self.root / "elsewhere" / "codex-candy-eval-claude-x" / "plugins"),
            str(self.temporary_root / "other-prefix-x" / "plugins/cache/mkt/demo/1.0.0"),
            str(self.temporary_root / "codex-candy-eval-claude-x"),
        ):
            with self.subTest(plugin_path=plugin_path):
                self.write_records(plugin_path, "/elsewhere/marketplace")

                self.assertEqual(
                    repair_install_paths(self.shared, self.temporary_root), 0
                )
                self.assertEqual(self.recorded()[0], plugin_path)

    def test_resolved_temporary_root_also_matches(self):
        link = self.root / "tmp-link"
        link.symlink_to(self.temporary_root)
        gone = self.temporary_root.resolve() / "codex-candy-eval-claude-gone"
        self.write_records(
            str(gone / "plugins/cache/mkt/demo/1.0.0"), "/elsewhere/marketplace"
        )

        self.assertEqual(repair_install_paths(self.shared, link), 1)
        self.assertEqual(self.recorded()[0], str(self.cache))

    def test_unreadable_or_linked_records_are_left_alone(self):
        self.assertEqual(repair_install_paths(self.shared, self.temporary_root), 0)

        gone = self.temporary_root / "codex-candy-eval-claude-gone"
        self.installed.write_text("{", "utf-8")
        real_known = self.root / "known.json"
        real_known.write_text(
            json.dumps(
                {"mkt": {"installLocation": str(gone / "plugins/marketplaces/mkt")}}
            ),
            "utf-8",
        )
        self.known.symlink_to(real_known)
        before = real_known.read_text("utf-8")

        self.assertEqual(repair_install_paths(self.shared, self.temporary_root), 0)
        self.assertEqual(self.installed.read_text("utf-8"), "{")
        self.assertEqual(real_known.read_text("utf-8"), before)
        self.assertTrue(os.path.islink(self.known))

    def test_persistent_profile_paths_are_canonicalized_to_shared_home(self):
        profile_a = self.shared / ".cc-switch-tui" / "profiles" / "aaa"
        profile_b = self.shared / ".cc-switch-tui" / "profiles" / "bbb"
        profile_a.mkdir(parents=True)
        profile_b.mkdir(parents=True)
        self.write_records(
            str(profile_a / "plugins/cache/mkt/demo/1.0.0"),
            str(profile_b / "plugins/marketplaces/mkt"),
        )

        # With active_overlay, only that profile's records are rewritten.
        self.assertEqual(
            repair_install_paths(
                self.shared, self.temporary_root, active_overlay=profile_a
            ),
            1,
        )
        self.assertEqual(
            self.recorded(),
            (
                str(self.cache),
                "/elsewhere/kept",
                str(profile_b / "plugins/marketplaces/mkt"),
            ),
        )

        # At startup (active_overlay=None), remaining profile paths are also canonicalized.
        self.assertEqual(
            repair_install_paths(self.shared, self.temporary_root), 1
        )
        self.assertEqual(
            self.recorded(),
            (str(self.cache), "/elsewhere/kept", str(self.marketplace)),
        )


if __name__ == "__main__":
    unittest.main()
