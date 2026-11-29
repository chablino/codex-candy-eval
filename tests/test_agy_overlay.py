import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path

from agy_overlay import (
    CLI_PRECREATED_DIRECTORIES,
    CLI_PRECREATED_FILES,
    CLI_SUBDIR_NAME,
    TOP_PRECREATED_DIRECTORIES,
    TOP_PRECREATED_FILES,
    AgyOverlayError,
    link_agy_shared_entries,
    reclaim_agy_overlay_entries,
)


class LinkTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.shared = self.root / "shared"
        self.shared.mkdir()
        self.overlay = self.root / "overlay"
        self.overlay.mkdir()

    def link(self):
        link_agy_shared_entries(self.overlay, self.shared)

    def test_existing_top_and_cli_entries_are_linked_with_isolated_cli_dir(self):
        (self.shared / "config").mkdir()
        (self.shared / "config" / "mcp_config.json").write_text("{}", "utf-8")
        (self.shared / "custom-top").mkdir()
        elsewhere = self.root / "dotfiles-gemini.md"
        elsewhere.write_text("rules", "utf-8")
        (self.shared / "GEMINI.md").symlink_to(elsewhere)

        shared_cli = self.shared / CLI_SUBDIR_NAME
        shared_cli.mkdir()
        (shared_cli / "conversations").mkdir()
        (shared_cli / "conversations" / "c1.db").write_text("db", "utf-8")
        (shared_cli / "installation_id").write_text("inst-1", "utf-8")

        self.link()

        overlay_cli = self.overlay / CLI_SUBDIR_NAME
        self.assertTrue(overlay_cli.is_dir())
        self.assertFalse(overlay_cli.is_symlink())
        self.assertEqual(stat.S_IMODE(overlay_cli.stat().st_mode), 0o700)

        for name in ("config", "custom-top", "GEMINI.md"):
            with self.subTest(top=name):
                self.assertTrue((self.overlay / name).is_symlink())
                self.assertEqual(
                    os.readlink(self.overlay / name), str(self.shared / name)
                )
        self.assertEqual((self.overlay / "GEMINI.md").read_text("utf-8"), "rules")

        for name in ("conversations", "installation_id"):
            with self.subTest(cli=name):
                self.assertTrue((overlay_cli / name).is_symlink())
                self.assertEqual(
                    os.readlink(overlay_cli / name), str(shared_cli / name)
                )

    def test_missing_known_state_is_precreated_or_prelinked(self):
        self.link()

        for name in TOP_PRECREATED_DIRECTORIES:
            with self.subTest(top_dir=name):
                self.assertTrue((self.shared / name).is_dir())
                self.assertEqual(
                    stat.S_IMODE((self.shared / name).stat().st_mode), 0o700
                )
                self.assertTrue((self.overlay / name).is_symlink())
        for name in TOP_PRECREATED_FILES:
            with self.subTest(top_file=name):
                self.assertTrue((self.overlay / name).is_symlink())
                self.assertFalse((self.shared / name).exists())

        shared_cli = self.shared / CLI_SUBDIR_NAME
        overlay_cli = self.overlay / CLI_SUBDIR_NAME
        for name in CLI_PRECREATED_DIRECTORIES:
            with self.subTest(cli_dir=name):
                self.assertTrue((shared_cli / name).is_dir())
                self.assertEqual(
                    stat.S_IMODE((shared_cli / name).stat().st_mode), 0o700
                )
                self.assertTrue((overlay_cli / name).is_symlink())
        for name in CLI_PRECREATED_FILES:
            with self.subTest(cli_file=name):
                self.assertTrue((overlay_cli / name).is_symlink())
                self.assertFalse((shared_cli / name).exists())

        (overlay_cli / "conversation_summaries.db").write_text("sqlite", "utf-8")
        self.assertEqual(
            (shared_cli / "conversation_summaries.db").read_text("utf-8"),
            "sqlite",
        )

    def test_launcher_owned_and_transient_entries_are_not_linked(self):
        shared_cli = self.shared / CLI_SUBDIR_NAME
        shared_cli.mkdir()
        for name in (
            "settings.json",
            "settings.json.bak",
            "provider-settings.json",
            "cli.log",
            "conversation_summaries.db-wal",
            "conversation_summaries.db-shm",
            "conversation_summaries.db-journal",
            "settings.json.tmp.123",
            "draft.tmp",
            "session.lock",
        ):
            (shared_cli / name).write_text("x", "utf-8")
        (self.shared / "top.lock").write_text("x", "utf-8")

        self.link()

        overlay_cli = self.overlay / CLI_SUBDIR_NAME
        for name in (
            "settings.json",
            "settings.json.bak",
            "provider-settings.json",
            "cli.log",
            "conversation_summaries.db-wal",
            "conversation_summaries.db-shm",
            "conversation_summaries.db-journal",
            "settings.json.tmp.123",
            "draft.tmp",
            "session.lock",
        ):
            with self.subTest(name=name):
                self.assertFalse(os.path.lexists(overlay_cli / name))
        self.assertFalse(os.path.lexists(self.overlay / "top.lock"))

    def test_removing_overlay_keeps_shared_state(self):
        shared_cli = self.shared / CLI_SUBDIR_NAME
        (shared_cli / "conversations").mkdir(parents=True)
        kept = shared_cli / "conversations" / "keep.db"
        kept.write_text("keep", "utf-8")

        self.link()
        shutil.rmtree(self.overlay)

        self.assertEqual(kept.read_text("utf-8"), "keep")

    def test_link_failure_is_reported(self):
        (self.shared / CLI_SUBDIR_NAME).write_text("not-a-dir", "utf-8")

        with self.assertRaises(AgyOverlayError):
            self.link()


class ReclaimTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.shared = self.root / "shared"
        (self.shared / CLI_SUBDIR_NAME).mkdir(parents=True)
        self.overlay = self.root / "overlay"
        (self.overlay / CLI_SUBDIR_NAME).mkdir(parents=True)

    def test_new_top_and_cli_entries_move_to_shared_home(self):
        (self.overlay / "new-top.json").write_text("{}", "utf-8")
        overlay_cli = self.overlay / CLI_SUBDIR_NAME
        (overlay_cli / "installation_id").write_text("id-123", "utf-8")
        (overlay_cli / "jetski_state.pbtxt").write_text("state", "utf-8")

        reclaim_agy_overlay_entries(self.overlay, self.shared)

        self.assertEqual((self.shared / "new-top.json").read_text("utf-8"), "{}")
        shared_cli = self.shared / CLI_SUBDIR_NAME
        self.assertEqual(
            (shared_cli / "installation_id").read_text("utf-8"), "id-123"
        )
        self.assertEqual(
            (shared_cli / "jetski_state.pbtxt").read_text("utf-8"), "state"
        )

    def test_shared_copy_wins_and_owned_or_transient_entries_stay(self):
        shared_cli = self.shared / CLI_SUBDIR_NAME
        overlay_cli = self.overlay / CLI_SUBDIR_NAME
        (shared_cli / "installation_id").write_text("shared", "utf-8")
        (overlay_cli / "installation_id").write_text("overlay", "utf-8")
        (overlay_cli / "settings.json").write_text("{}", "utf-8")
        (overlay_cli / "provider-settings.json").write_text("{}", "utf-8")
        (overlay_cli / "cli.log").write_text("log", "utf-8")
        (overlay_cli / "state.lock").write_text("l", "utf-8")
        (overlay_cli / "summary.db-wal").write_text("wal", "utf-8")
        (overlay_cli / "hooks.json").symlink_to(shared_cli / "hooks.json")

        reclaim_agy_overlay_entries(self.overlay, self.shared)

        self.assertEqual(
            (shared_cli / "installation_id").read_text("utf-8"), "shared"
        )
        for name in (
            "settings.json",
            "provider-settings.json",
            "cli.log",
            "state.lock",
            "summary.db-wal",
            "hooks.json",
        ):
            with self.subTest(name=name):
                self.assertFalse(os.path.lexists(shared_cli / name))
        self.assertTrue((overlay_cli / "hooks.json").is_symlink())


if __name__ == "__main__":
    unittest.main()
