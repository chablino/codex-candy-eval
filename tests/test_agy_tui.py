import contextlib
import importlib.util
import io
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import agy_tui
from cc_switch_config import CcSwitchConfigError


class LauncherApiTests(unittest.TestCase):
    def test_launcher_module_exists(self):
        self.assertIsNotNone(importlib.util.find_spec("agy_tui"))

    def test_argument_parser_is_public(self):
        self.assertTrue(hasattr(agy_tui, "parse_args"))

    def test_main_is_public(self):
        self.assertTrue(hasattr(agy_tui, "main"))


class ParserTests(unittest.TestCase):
    def test_selector_is_required(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as raised:
                agy_tui.parse_args([])

        self.assertEqual(raised.exception.code, 2)

    def test_separator_is_removed_and_arguments_keep_order(self):
        arguments = agy_tui.parse_args(
            [
                "--cc-switch-config",
                "gemini-relay",
                "--",
                "--resume",
                "session-id",
                "--model",
                "Gemini 3.8 Flash (Low)",
                "--effort",
                "high",
            ]
        )

        self.assertEqual(arguments.cc_switch_config, "gemini-relay")
        self.assertEqual(
            arguments.agy_args,
            [
                "--resume",
                "session-id",
                "--model",
                "Gemini 3.8 Flash (Low)",
                "--effort",
                "high",
            ],
        )

    def test_no_forwarded_arguments_is_supported(self):
        arguments = agy_tui.parse_args(["--cc-switch-config", "provider-id"])

        self.assertEqual(arguments.agy_args, [])

    def test_forwarded_agy_arguments_keep_order_without_separator(self):
        arguments = agy_tui.parse_args(
            [
                "--cc-switch-config",
                "provider-id",
                "--continue",
                "--mode",
                "accept-edits",
            ]
        )

        self.assertEqual(
            arguments.agy_args, ["--continue", "--mode", "accept-edits"]
        )

    def test_forwarded_launcher_owned_flags_are_rejected(self):
        cases = (
            ["--gemini_dir", "/tmp/other"],
            ["--gemini_dir=/tmp/other"],
            ["-gemini_dir", "/tmp/other"],
            ["-gemini_dir=/tmp/other"],
            ["--settings", "/tmp/other.json"],
            ["--settings=/tmp/other.json"],
            ["-settings", '{"modelProvider":"gemini"}'],
            ['-settings={"modelProvider":"gemini"}'],
        )
        for agy_args in cases:
            with self.subTest(agy_args=agy_args), contextlib.redirect_stderr(
                io.StringIO()
            ):
                with self.assertRaises(SystemExit) as raised:
                    agy_tui.parse_args(
                        ["--cc-switch-config", "relay", "--", *agy_args]
                    )
                self.assertEqual(raised.exception.code, 2)


class MainTests(unittest.TestCase):
    def setUp(self):
        self.environment = {
            "GEMINI_API_KEY": "provider-secret",
            "GOOGLE_GEMINI_BASE_URL": "https://gemini-relay.example",
        }
        self.gemini_dir = Path("/private/tmp/agy-window")
        self.settings_path = self.gemini_dir / "antigravity-cli" / "provider-settings.json"
        self.runtime = SimpleNamespace(
            provider_id="provider-id",
            provider_name="gemini-relay",
            gemini_dir=self.gemini_dir,
            settings_path=self.settings_path,
            environment=self.environment,
            default_model=None,
        )

    def runtime_context(self):
        manager = mock.MagicMock()
        manager.__enter__.return_value = self.runtime
        manager.__exit__.return_value = False
        return manager

    def launch(self, forwarded):
        with mock.patch.object(
            agy_tui.shutil, "which", return_value="/usr/local/bin/agy"
        ), mock.patch.object(
            agy_tui, "use_agy_profile", return_value=self.runtime_context()
        ), mock.patch.object(
            agy_tui.subprocess,
            "run",
            return_value=mock.Mock(returncode=0),
        ) as run:
            result = agy_tui.main(
                ["--cc-switch-config", "gemini-relay", "--", *forwarded]
            )

        self.assertEqual(result, 0)
        return run.call_args.args[0]

    def test_launches_resume_with_gemini_dir_and_settings_and_returns_child_code(self):
        manager = self.runtime_context()
        completed = mock.Mock(returncode=19)
        forwarded = ["--resume", "session-id", "--effort", "high"]

        with mock.patch.object(
            agy_tui.shutil, "which", return_value="/Users/me/.local/bin/agy"
        ) as which, mock.patch.object(
            agy_tui, "use_agy_profile", return_value=manager
        ) as use_profile, mock.patch.object(
            agy_tui.subprocess, "run", return_value=completed
        ) as run:
            result = agy_tui.main(
                ["--cc-switch-config", "gemini-relay", "--", *forwarded]
            )

        self.assertEqual(result, 19)
        which.assert_called_once_with("agy")
        use_profile.assert_called_once_with("gemini-relay")
        run.assert_called_once_with(
            [
                "/Users/me/.local/bin/agy",
                f"--gemini_dir={self.gemini_dir}",
                f"--settings={self.settings_path}",
                *forwarded,
            ],
            env=self.environment,
        )
        self.assertNotIn("provider-secret", " ".join(run.call_args.args[0]))
        manager.__enter__.assert_called_once_with()
        manager.__exit__.assert_called_once()

    def test_configured_default_model_is_passed_when_not_overridden(self):
        self.runtime.default_model = "Gemini 3.8 Flash (High)"

        command = self.launch(["--continue"])

        self.assertEqual(
            command,
            [
                "/usr/local/bin/agy",
                f"--gemini_dir={self.gemini_dir}",
                f"--settings={self.settings_path}",
                "--model",
                "Gemini 3.8 Flash (High)",
                "--continue",
            ],
        )

    def test_forwarded_model_replaces_configured_default_model(self):
        self.runtime.default_model = "Gemini 3.8 Flash (High)"

        for forwarded in (
            ["--model", "gemini-3.8-flash-low"],
            ["--model=gemini-3.8-flash-low"],
            ["-model", "gemini-3.8-flash-low"],
            ["-model=gemini-3.8-flash-low"],
        ):
            with self.subTest(forwarded=forwarded):
                command = self.launch(forwarded)
                self.assertEqual(command[3:], forwarded)
                self.assertNotIn("Gemini 3.8 Flash (High)", command)

    def test_non_model_subcommands_omit_default_model_flag(self):
        self.runtime.default_model = "Gemini 3.8 Flash (High)"

        for subcommand in (["models"], ["mcp", "list"], ["plugin", "list"]):
            with self.subTest(subcommand=subcommand):
                command = self.launch(subcommand)
                self.assertEqual(command[3:], subcommand)
                self.assertNotIn("--model", command)

    def test_missing_agy_returns_two_before_provider_selection(self):
        stderr = io.StringIO()

        with mock.patch.object(
            agy_tui.shutil, "which", return_value=None
        ), mock.patch.object(
            agy_tui, "use_agy_profile"
        ) as use_profile, mock.patch.object(
            agy_tui.subprocess, "run"
        ) as run, contextlib.redirect_stderr(stderr):
            result = agy_tui.main(["--cc-switch-config", "gemini-relay"])

        self.assertEqual(result, 2)
        self.assertIn("Antigravity CLI", stderr.getvalue())
        self.assertIn("agy", stderr.getvalue())
        use_profile.assert_not_called()
        run.assert_not_called()

    def test_configuration_error_returns_two_before_child_launch(self):
        manager = self.runtime_context()
        manager.__enter__.side_effect = CcSwitchConfigError(
            "failed to load selected provider"
        )
        stderr = io.StringIO()

        with mock.patch.object(
            agy_tui.shutil, "which", return_value="/bin/agy"
        ), mock.patch.object(
            agy_tui, "use_agy_profile", return_value=manager
        ), mock.patch.object(
            agy_tui.subprocess, "run"
        ) as run, contextlib.redirect_stderr(stderr):
            result = agy_tui.main(["--cc-switch-config", "gemini-relay"])

        self.assertEqual(result, 2)
        self.assertIn("failed to load selected provider", stderr.getvalue())
        run.assert_not_called()

    def test_executable_launch_error_is_sanitized_and_returns_two(self):
        token = "launch-error-secret"
        manager = self.runtime_context()
        stderr = io.StringIO()

        with mock.patch.object(
            agy_tui.shutil, "which", return_value="/bin/agy"
        ), mock.patch.object(
            agy_tui, "use_agy_profile", return_value=manager
        ), mock.patch.object(
            agy_tui.subprocess, "run", side_effect=OSError(token)
        ), contextlib.redirect_stderr(stderr):
            result = agy_tui.main(["--cc-switch-config", "gemini-relay"])

        self.assertEqual(result, 2)
        self.assertIn("failed to launch Antigravity CLI", stderr.getvalue())
        self.assertNotIn(token, stderr.getvalue())
        manager.__exit__.assert_called_once()

    def test_launcher_owned_argument_stops_before_all_runtime_side_effects(self):
        with mock.patch.object(agy_tui.shutil, "which") as which, mock.patch.object(
            agy_tui, "use_agy_profile"
        ) as use_profile, mock.patch.object(
            agy_tui.subprocess, "run"
        ) as run, contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as raised:
                agy_tui.main(
                    [
                        "--cc-switch-config",
                        "gemini-relay",
                        "--",
                        "--gemini_dir=/tmp/other",
                    ]
                )

        self.assertEqual(raised.exception.code, 2)
        which.assert_not_called()
        use_profile.assert_not_called()
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
