import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import cc_switch_config
import claude_candy_eval
import codex_candy_eval
import codex_juice_eval
import codex_tps_eval


class CodexCandyTests(unittest.TestCase):
    def test_success_keeps_session_and_returns_usage_and_thread_id(self):
        usage = {"input_tokens": 10, "output_tokens": 20, "reasoning_output_tokens": 5}
        events = [
            {"type": "thread.started", "thread_id": "test-thread"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "21"}},
            {"type": "turn.completed", "usage": usage},
        ]
        with mock.patch.object(
            codex_candy_eval, "resolve_codex_executable", return_value="codex"
        ), mock.patch.object(
            codex_candy_eval.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(
                [], 0, "\n".join(json.dumps(event) for event in events), ""
            ),
        ) as run:
            result = codex_candy_eval.run_codex("gpt-6.1-sol", "ultra")

        self.assertEqual(result, ("21", usage, "test-thread"))
        self.assertNotIn("--ephemeral", run.call_args.args[0])
        self.assertIn("notify=[]", run.call_args.args[0])

    def test_request_seconds_reads_selected_runtime_and_supported_rollout_names(self):
        events = [
            {"type": "turn_context", "timestamp": "2026-11-30T00:00:00Z"},
            {"type": "token_usage_record", "timestamp": "2026-11-30T00:00:01Z"},
            {"type": "token_usage_record", "timestamp": "2026-11-30T00:00:02.500Z"},
        ]
        for suffix in ("", "_segment-id"):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as directory:
                sessions = Path(directory) / "sessions" / "2026" / "11" / "30"
                sessions.mkdir(parents=True)
                rollout = sessions / f"rollout-2026-11-30T00-00-00-test-thread{suffix}.jsonl"
                rollout.write_text("\n".join(json.dumps(event) for event in events), encoding="utf-8")
                with mock.patch.dict(os.environ, {"CODEX_HOME": "/unused-parent-home"}):
                    seconds = codex_candy_eval.request_seconds(
                        "test-thread", environment={"CODEX_HOME": directory}
                    )
                self.assertEqual(seconds, 2.5)
                with mock.patch.dict(os.environ, {"CODEX_HOME": directory}):
                    self.assertEqual(codex_candy_eval.request_seconds("test-thread"), 2.5)
                self.assertIsNone(codex_candy_eval.request_seconds(
                    "missing-thread", environment={"CODEX_HOME": directory}
                ))

    def test_parser_accepts_selector(self):
        args = codex_candy_eval.parse_args(
            ["--cc-switch-config", "anyrouter", "-m", "gpt-test", "-n", "2"]
        )

        self.assertEqual(
            (args.cc_switch_config, args.model, args.tests),
            ("anyrouter", "gpt-test", 2),
        )

    def test_subprocess_receives_runtime_and_redacts_error(self):
        environment = {"CODEX_HOME": "/private/runtime"}
        with mock.patch.object(
            codex_candy_eval, "resolve_codex_executable", return_value="codex"
        ), mock.patch.object(
            codex_candy_eval.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 1, "", "secret-token"),
        ) as run:
            with self.assertRaisesRegex(RuntimeError, "<redacted>"):
                codex_candy_eval.run_codex(
                    None,
                    "medium",
                    environment=environment,
                    redact=lambda text: text.replace("secret-token", "<redacted>"),
                )

        child_environment = run.call_args.kwargs["env"]
        self.assertIsNot(child_environment, environment)
        self.assertEqual(child_environment["CODEX_HOME"], "/private/runtime")
        self.assertEqual(
            child_environment["CODEX_INTERNAL_ORIGINATOR_OVERRIDE"], "codex-tui"
        )
        self.assertEqual(environment, {"CODEX_HOME": "/private/runtime"})

    def test_subprocess_preserves_explicit_originator(self):
        environment = {
            "CODEX_HOME": "/private/runtime",
            "CODEX_INTERNAL_ORIGINATOR_OVERRIDE": "custom-client",
        }
        with mock.patch.object(
            codex_candy_eval, "resolve_codex_executable", return_value="codex"
        ), mock.patch.object(
            codex_candy_eval.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 1, "", "failed"),
        ) as run:
            with self.assertRaises(RuntimeError):
                codex_candy_eval.run_codex(None, "medium", environment=environment)

        child_environment = run.call_args.kwargs["env"]
        self.assertEqual(
            child_environment["CODEX_INTERNAL_ORIGINATOR_OVERRIDE"], "custom-client"
        )
        self.assertEqual(child_environment["CODEX_HOME"], "/private/runtime")
        self.assertEqual(child_environment, environment)
        self.assertIsNot(child_environment, environment)

    def test_subprocess_inherits_parent_environment_when_no_runtime_is_supplied(self):
        with mock.patch.dict(os.environ, {"CODEX_PARENT_ENV": "inherited"}, clear=True), mock.patch.object(
            codex_candy_eval, "resolve_codex_executable", return_value="codex"
        ), mock.patch.object(
            codex_candy_eval.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 1, "", "failed"),
        ) as run:
            with self.assertRaises(RuntimeError):
                codex_candy_eval.run_codex(None, "medium")

        child_environment = run.call_args.kwargs["env"]
        self.assertEqual(child_environment["CODEX_PARENT_ENV"], "inherited")
        self.assertEqual(
            child_environment["CODEX_INTERNAL_ORIGINATOR_OVERRIDE"], "codex-tui"
        )

    def test_error_uses_redacted_stdout_when_stderr_is_whitespace(self):
        with mock.patch.object(
            codex_candy_eval, "resolve_codex_executable", return_value="codex"
        ), mock.patch.object(
            codex_candy_eval.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(
                [], 1, "stdout-secret-token", " \n"
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "stdout-<redacted>"):
                codex_candy_eval.run_codex(
                    None,
                    "medium",
                    redact=lambda text: text.replace("secret-token", "<redacted>"),
                )

    def test_selector_enters_one_provider_context_for_all_runs(self):
        runtime = SimpleNamespace(
            environment={"CODEX_HOME": "/private/runtime"},
            redact=lambda text: text.replace("secret", "<redacted>"),
        )
        context_calls = []
        run_calls = []

        @contextmanager
        def fake_use_provider(app_type, selector, db_path=cc_switch_config.DEFAULT_DB_PATH):
            context_calls.append((app_type, selector, db_path))
            yield runtime

        def fake_run_codex(model, effort, *, environment=None, redact=None):
            run_calls.append((model, effort, environment, redact))
            return ("answer 21", {"input_tokens": 1, "output_tokens": 20}, "test-thread")

        output = io.StringIO()
        with mock.patch.object(
            cc_switch_config, "use_provider", side_effect=fake_use_provider
        ), mock.patch.object(
            codex_candy_eval, "run_codex", side_effect=fake_run_codex
        ), mock.patch.object(
            codex_candy_eval, "request_seconds", return_value=2.5
        ) as timing, mock.patch.object(codex_candy_eval, "setup_console", return_value=False), redirect_stdout(
            output
        ):
            result = codex_candy_eval.main(
                ["--cc-switch-config", "anyrouter", "-m", "gpt-test", "-n", "2"]
            )

        self.assertEqual(result, 0)
        self.assertEqual(context_calls, [("codex", "anyrouter", cc_switch_config.DEFAULT_DB_PATH)])
        self.assertEqual(len(run_calls), 2)
        self.assertTrue(all(call[2] is runtime.environment for call in run_calls))
        self.assertTrue(all(call[3] is runtime.redact for call in run_calls))
        self.assertEqual(timing.call_args_list, [
            mock.call("test-thread", environment=runtime.environment),
            mock.call("test-thread", environment=runtime.environment),
        ])
        self.assertIn("Graded 2/2  correct=2  accuracy=100.0%", output.getvalue())
        self.assertIn("8.0", output.getvalue())

    def test_no_selector_does_not_load_cc_switch_provider(self):
        with mock.patch.object(codex_candy_eval, "setup_console", return_value=False), mock.patch.object(
            codex_candy_eval, "run_codex", return_value=("answer 21", {"output_tokens": 2}, None)
        ), mock.patch.object(cc_switch_config, "load_provider") as load, redirect_stdout(
            io.StringIO()
        ) as output:
            result = codex_candy_eval.main(["-n", "1"])

        self.assertEqual(result, 0)
        load.assert_not_called()
        self.assertIn("Graded 1/1  correct=1  accuracy=100.0%", output.getvalue())

    def test_configuration_error_stops_before_first_request(self):
        with mock.patch.object(
            cc_switch_config,
            "use_provider",
            side_effect=cc_switch_config.CcSwitchConfigError("bad selector"),
        ), mock.patch.object(codex_candy_eval, "setup_console", return_value=False), mock.patch.object(
            codex_candy_eval, "run_codex"
        ) as run, redirect_stderr(io.StringIO()) as errors:
            result = codex_candy_eval.main(
                ["--cc-switch-config", "missing", "-n", "1"]
            )

        self.assertEqual(result, 2)
        self.assertIn("bad selector", errors.getvalue())
        run.assert_not_called()


class ClaudeCandyTests(unittest.TestCase):
    def test_parser_accepts_selector(self):
        args = claude_candy_eval.parse_args(
            ["--cc-switch-config", "anyrouter", "-m", "sonnet", "-n", "2"]
        )

        self.assertEqual(
            (args.cc_switch_config, args.model, args.tests),
            ("anyrouter", "sonnet", 2),
        )

    def test_executable_prefers_cometix_over_official_claude(self):
        paths = {"cometix": "/home/me/.local/bin/cometix", "claude": "/usr/bin/claude"}
        with mock.patch.object(claude_candy_eval.os, "name", "posix"), mock.patch.object(
            claude_candy_eval.shutil, "which", side_effect=paths.get
        ):
            self.assertEqual(
                claude_candy_eval.resolve_claude_executable(),
                "/home/me/.local/bin/cometix",
            )

    def test_executable_falls_back_to_official_claude(self):
        with mock.patch.object(claude_candy_eval.os, "name", "posix"), mock.patch.object(
            claude_candy_eval.shutil, "which", side_effect={"claude": "/usr/bin/claude"}.get
        ) as which:
            self.assertEqual(claude_candy_eval.resolve_claude_executable(), "/usr/bin/claude")

        self.assertEqual(which.call_args_list, [mock.call("cometix"), mock.call("claude")])

    def test_windows_executable_prefers_launchable_cometix(self):
        cases = (
            ({"cometix.cmd": "C:/npm/cometix.cmd", "claude.cmd": "C:/npm/claude.cmd"}, "C:/npm/cometix.cmd"),
            # 无扩展名 shim 无法直接启动，可启动的 claude.cmd 优先于它。
            ({"cometix": "C:/bin/cometix", "claude.cmd": "C:/npm/claude.cmd"}, "C:/npm/claude.cmd"),
        )
        for paths, expected in cases:
            with self.subTest(paths=paths), mock.patch.object(
                claude_candy_eval.os, "name", "nt"
            ), mock.patch.object(claude_candy_eval.shutil, "which", side_effect=paths.get):
                self.assertEqual(claude_candy_eval.resolve_claude_executable(), expected)

    def test_missing_executable_names_both_commands(self):
        with mock.patch.object(claude_candy_eval.shutil, "which", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "cometix 或 claude"):
                claude_candy_eval.resolve_claude_executable()

    def test_subprocess_receives_runtime_and_redacts_nonzero_error(self):
        environment = {"CLAUDE_CONFIG_DIR": "/private/runtime"}
        with mock.patch.object(
            claude_candy_eval, "resolve_claude_executable", return_value="claude"
        ), mock.patch.object(
            claude_candy_eval.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 1, "", "secret-token"),
        ) as run:
            with self.assertRaisesRegex(RuntimeError, "<redacted>"):
                claude_candy_eval.run_claude(
                    None,
                    None,
                    environment=environment,
                    redact=lambda text: text.replace("secret-token", "<redacted>"),
                )

        self.assertIs(run.call_args.kwargs["env"], environment)
        self.assertNotIn("CODEX_INTERNAL_ORIGINATOR_OVERRIDE", environment)

    def test_json_error_result_is_redacted(self):
        response = '{"is_error":true,"result":"failed with secret-token"}'
        with mock.patch.object(
            claude_candy_eval, "resolve_claude_executable", return_value="claude"
        ), mock.patch.object(
            claude_candy_eval.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0, response, ""),
        ):
            with self.assertRaisesRegex(RuntimeError, "failed with <redacted>"):
                claude_candy_eval.run_claude(
                    None,
                    None,
                    redact=lambda text: text.replace("secret-token", "<redacted>"),
                )

    def test_json_error_subtype_fallback_is_redacted(self):
        response = '{"is_error":true,"result":"","subtype":"secret-subtype"}'
        with mock.patch.object(
            claude_candy_eval, "resolve_claude_executable", return_value="claude"
        ), mock.patch.object(
            claude_candy_eval.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0, response, ""),
        ):
            with self.assertRaisesRegex(RuntimeError, "<redacted>-subtype"):
                claude_candy_eval.run_claude(
                    None,
                    None,
                    redact=lambda text: text.replace("secret", "<redacted>"),
                )

    def test_selector_enters_one_claude_context_for_all_runs(self):
        runtime = SimpleNamespace(
            environment={"CLAUDE_CONFIG_DIR": "/private/runtime"},
            redact=lambda text: text.replace("secret", "<redacted>"),
            default_effort=None,
        )
        context_calls = []
        run_calls = []

        @contextmanager
        def fake_use_provider(app_type, selector, db_path=cc_switch_config.DEFAULT_DB_PATH):
            context_calls.append((app_type, selector, db_path))
            yield runtime

        def fake_run_claude(model, effort, *, environment=None, redact=None):
            run_calls.append((model, effort, environment, redact))
            return ("answer 21", 1, 2)

        with mock.patch.object(
            cc_switch_config, "use_provider", side_effect=fake_use_provider
        ), mock.patch.object(
            claude_candy_eval, "run_claude", side_effect=fake_run_claude
        ), mock.patch.object(claude_candy_eval, "setup_console", return_value=False), redirect_stdout(
            io.StringIO()
        ):
            result = claude_candy_eval.main(
                ["--cc-switch-config", "anyrouter", "-m", "sonnet", "-n", "2"]
            )

        self.assertEqual(result, 0)
        self.assertEqual(context_calls, [("claude", "anyrouter", cc_switch_config.DEFAULT_DB_PATH)])
        self.assertEqual(len(run_calls), 2)
        self.assertTrue(all(call[2] is runtime.environment for call in run_calls))
        self.assertTrue(all(call[3] is runtime.redact for call in run_calls))

    def test_configured_effort_applies_only_without_reasoning_effort(self):
        runtime = SimpleNamespace(
            environment={"CLAUDE_CONFIG_DIR": "/private/runtime"},
            redact=lambda text: text,
            default_effort="max",
        )

        @contextmanager
        def fake_use_provider(app_type, selector, db_path=cc_switch_config.DEFAULT_DB_PATH):
            yield runtime

        for argv, expected in (([], "max"), (["-r", "high"], "high")):
            with self.subTest(argv=argv), mock.patch.object(
                cc_switch_config, "use_provider", side_effect=fake_use_provider
            ), mock.patch.object(
                claude_candy_eval, "run_claude", return_value=("answer 21", 1, 2)
            ) as run_claude, mock.patch.object(
                claude_candy_eval, "setup_console", return_value=False
            ), redirect_stdout(io.StringIO()):
                result = claude_candy_eval.main(
                    ["--cc-switch-config", "anyrouter", *argv]
                )

            self.assertEqual(result, 0)
            self.assertEqual(run_claude.call_args.args, (None, expected))

    def test_no_selector_does_not_load_cc_switch_provider(self):
        with mock.patch.object(claude_candy_eval, "setup_console", return_value=False), mock.patch.object(
            claude_candy_eval, "run_claude", return_value=("answer 21", 1, 2)
        ), mock.patch.object(cc_switch_config, "load_provider") as load, redirect_stdout(
            io.StringIO()
        ):
            result = claude_candy_eval.main(["-n", "1"])

        self.assertEqual(result, 0)
        load.assert_not_called()

    def test_configuration_error_stops_before_first_request(self):
        with mock.patch.object(
            cc_switch_config,
            "use_provider",
            side_effect=cc_switch_config.CcSwitchConfigError("bad selector"),
        ), mock.patch.object(claude_candy_eval, "setup_console", return_value=False), mock.patch.object(
            claude_candy_eval, "run_claude"
        ) as run, redirect_stderr(io.StringIO()) as errors:
            result = claude_candy_eval.main(
                ["--cc-switch-config", "missing", "-n", "1"]
            )

        self.assertEqual(result, 2)
        self.assertIn("bad selector", errors.getvalue())
        run.assert_not_called()


class CodexTpsTests(unittest.TestCase):
    def test_parser_accepts_selector_and_model(self):
        args = codex_tps_eval.parse_args(
            ["--cc-switch-config", "anyrouter", "-m", "gpt-test", "-r", "high"]
        )

        self.assertEqual(
            (args.cc_switch_config, args.model, args.reasoning_effort),
            ("anyrouter", "gpt-test", "high"),
        )

    def test_subprocess_receives_runtime_and_redacts_error(self):
        environment = {"CODEX_HOME": "/private/runtime"}
        with mock.patch.object(
            codex_tps_eval.shutil, "which", return_value="codex"
        ), mock.patch.object(
            codex_tps_eval.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 1, "", "secret-token"),
        ) as run:
            with self.assertRaisesRegex(RuntimeError, "<redacted>"):
                codex_tps_eval.run_codex(
                    "prompt",
                    "gpt-test",
                    "medium",
                    environment=environment,
                    redact=lambda text: text.replace("secret-token", "<redacted>"),
                )

        child_environment = run.call_args.kwargs["env"]
        self.assertIsNot(child_environment, environment)
        self.assertEqual(child_environment["CODEX_HOME"], "/private/runtime")
        self.assertEqual(
            child_environment["CODEX_INTERNAL_ORIGINATOR_OVERRIDE"], "codex-tui"
        )
        self.assertEqual(environment, {"CODEX_HOME": "/private/runtime"})

    def test_subprocess_preserves_explicit_originator(self):
        environment = {
            "CODEX_HOME": "/private/runtime",
            "CODEX_INTERNAL_ORIGINATOR_OVERRIDE": "custom-client",
        }
        with mock.patch.object(
            codex_tps_eval.shutil, "which", return_value="codex"
        ), mock.patch.object(
            codex_tps_eval.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 1, "", "failed"),
        ) as run:
            with self.assertRaises(RuntimeError):
                codex_tps_eval.run_codex(
                    "prompt", "gpt-test", "medium", environment=environment
                )

        child_environment = run.call_args.kwargs["env"]
        self.assertEqual(
            child_environment["CODEX_INTERNAL_ORIGINATOR_OVERRIDE"], "custom-client"
        )
        self.assertEqual(child_environment, environment)
        self.assertIsNot(child_environment, environment)

    def test_subprocess_inherits_parent_environment_when_no_runtime_is_supplied(self):
        with mock.patch.dict(
            os.environ, {"CODEX_PARENT_ENV": "inherited"}, clear=True
        ), mock.patch.object(
            codex_tps_eval.shutil, "which", return_value="codex"
        ), mock.patch.object(
            codex_tps_eval.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 1, "", "failed"),
        ) as run:
            with self.assertRaises(RuntimeError):
                codex_tps_eval.run_codex("prompt", "gpt-test", "medium")

        child_environment = run.call_args.kwargs["env"]
        self.assertEqual(child_environment["CODEX_PARENT_ENV"], "inherited")
        self.assertEqual(
            child_environment["CODEX_INTERNAL_ORIGINATOR_OVERRIDE"], "codex-tui"
        )

    def test_selector_uses_one_context_for_all_questions(self):
        runtime = SimpleNamespace(
            environment={"CODEX_HOME": "/private/runtime"},
            redact=lambda text: text.replace("secret", "<redacted>"),
        )
        context_calls = []
        run_calls = []

        @contextmanager
        def fake_use_provider(app_type, selector, db_path=cc_switch_config.DEFAULT_DB_PATH):
            context_calls.append((app_type, selector, db_path))
            yield runtime

        def fake_run_codex(prompt, model, effort, *, environment=None, redact=None):
            run_calls.append((prompt, model, effort, environment, redact))
            return ("answer", 10, 20, 5)

        with mock.patch.object(
            cc_switch_config, "use_provider", side_effect=fake_use_provider
        ), mock.patch.object(
            codex_tps_eval, "run_codex", side_effect=fake_run_codex
        ), mock.patch.object(codex_tps_eval, "setup_console", return_value=False), redirect_stdout(
            io.StringIO()
        ):
            result = codex_tps_eval.main(
                ["--cc-switch-config", "anyrouter", "-m", "gpt-test"]
            )

        self.assertEqual(result, 0)
        self.assertEqual(context_calls, [("codex", "anyrouter", cc_switch_config.DEFAULT_DB_PATH)])
        self.assertEqual(len(run_calls), len(codex_tps_eval.QUESTIONS))
        self.assertEqual(len(run_calls), 5)
        self.assertTrue(all(call[3] is runtime.environment for call in run_calls))
        self.assertTrue(all(call[4] is runtime.redact for call in run_calls))

    def test_no_selector_does_not_load_cc_switch_provider(self):
        with mock.patch.object(codex_tps_eval, "setup_console", return_value=False), mock.patch.object(
            codex_tps_eval, "run_codex", return_value=("answer", 10, 20, 5)
        ), mock.patch.object(cc_switch_config, "load_provider") as load, redirect_stdout(
            io.StringIO()
        ):
            result = codex_tps_eval.main(["-m", "gpt-test"])

        self.assertEqual(result, 0)
        load.assert_not_called()


class CodexJuiceTests(unittest.TestCase):
    def test_efforts_cover_legacy_and_new_models(self):
        base = ("low", "medium", "high", "xhigh")
        cases = {
            "gpt-5.5": base,
            "custom-model": base,
            "gpt-5.6-luna": (*base, "max"),
            "gpt-5.6-sol": (*base, "max", "ultra"),
            "gpt-6": (*base, "max", "ultra"),
            "gpt-6.1-sol": (*base, "max", "ultra"),
            "gpt-6.2-terra": (*base, "max", "ultra"),
            "gpt-6.1-luna": (*base, "max"),
        }
        for model, expected in cases.items():
            with self.subTest(model=model):
                self.assertEqual(codex_juice_eval.model_efforts(model), expected)

    def test_parser_accepts_selector_and_model(self):
        args = codex_juice_eval.parse_args(
            ["--cc-switch-config", "anyrouter", "-m", "gpt-test"]
        )

        self.assertEqual(
            (args.cc_switch_config, args.model), ("anyrouter", "gpt-test")
        )

    def test_subprocess_receives_runtime_and_redacts_error(self):
        environment = {"CODEX_HOME": "/private/runtime"}
        with mock.patch.object(
            codex_juice_eval.shutil, "which", return_value="codex"
        ), mock.patch.object(
            codex_juice_eval.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 1, "", "secret-token"),
        ) as run:
            with self.assertRaisesRegex(RuntimeError, "<redacted>"):
                codex_juice_eval.ask(
                    "gpt-test",
                    "medium",
                    environment=environment,
                    redact=lambda text: text.replace("secret-token", "<redacted>"),
                )

        child_environment = run.call_args.kwargs["env"]
        self.assertIsNot(child_environment, environment)
        self.assertEqual(child_environment["CODEX_HOME"], "/private/runtime")
        self.assertEqual(
            child_environment["CODEX_INTERNAL_ORIGINATOR_OVERRIDE"], "codex-tui"
        )
        self.assertEqual(environment, {"CODEX_HOME": "/private/runtime"})

    def test_subprocess_preserves_explicit_originator(self):
        environment = {
            "CODEX_HOME": "/private/runtime",
            "CODEX_INTERNAL_ORIGINATOR_OVERRIDE": "custom-client",
        }
        with mock.patch.object(
            codex_juice_eval.shutil, "which", return_value="codex"
        ), mock.patch.object(
            codex_juice_eval.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 1, "", "failed"),
        ) as run:
            with self.assertRaises(RuntimeError):
                codex_juice_eval.ask("gpt-test", "medium", environment=environment)

        child_environment = run.call_args.kwargs["env"]
        self.assertEqual(
            child_environment["CODEX_INTERNAL_ORIGINATOR_OVERRIDE"], "custom-client"
        )
        self.assertEqual(child_environment, environment)
        self.assertIsNot(child_environment, environment)

    def test_subprocess_inherits_parent_environment_when_no_runtime_is_supplied(self):
        with mock.patch.dict(
            os.environ, {"CODEX_PARENT_ENV": "inherited"}, clear=True
        ), mock.patch.object(
            codex_juice_eval.shutil, "which", return_value="codex"
        ), mock.patch.object(
            codex_juice_eval.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 1, "", "failed"),
        ) as run:
            with self.assertRaises(RuntimeError):
                codex_juice_eval.ask("gpt-test", "medium")

        child_environment = run.call_args.kwargs["env"]
        self.assertEqual(child_environment["CODEX_PARENT_ENV"], "inherited")
        self.assertEqual(
            child_environment["CODEX_INTERNAL_ORIGINATOR_OVERRIDE"], "codex-tui"
        )

    def test_selector_uses_one_context_for_all_efforts(self):
        runtime = SimpleNamespace(
            environment={"CODEX_HOME": "/private/runtime"},
            redact=lambda text: text.replace("secret", "<redacted>"),
        )
        context_calls = []
        ask_calls = []

        @contextmanager
        def fake_use_provider(app_type, selector, db_path=cc_switch_config.DEFAULT_DB_PATH):
            context_calls.append((app_type, selector, db_path))
            yield runtime

        def fake_ask(model, effort, *, environment=None, redact=None):
            ask_calls.append((model, effort, environment, redact))
            return "1.25"

        with mock.patch.object(
            cc_switch_config, "use_provider", side_effect=fake_use_provider
        ), mock.patch.object(
            codex_juice_eval, "ask", side_effect=fake_ask
        ), redirect_stdout(io.StringIO()):
            result = codex_juice_eval.main(
                ["--cc-switch-config", "anyrouter", "-m", "gpt-6.1-sol"]
            )

        self.assertEqual(result, 0)
        self.assertEqual(context_calls, [("codex", "anyrouter", cc_switch_config.DEFAULT_DB_PATH)])
        self.assertEqual(
            [(call[0], call[1]) for call in ask_calls],
            [("gpt-6.1-sol", effort) for effort in ("low", "medium", "high", "xhigh", "max", "ultra")],
        )
        self.assertTrue(all(call[2] is runtime.environment for call in ask_calls))
        self.assertTrue(all(call[3] is runtime.redact for call in ask_calls))

    def test_no_selector_does_not_load_cc_switch_provider(self):
        with mock.patch.object(codex_juice_eval, "ask", return_value="1.25"), mock.patch.object(
            cc_switch_config, "load_provider"
        ) as load, redirect_stdout(
            io.StringIO()
        ):
            result = codex_juice_eval.main(["-m", "gpt-test"])

        self.assertEqual(result, 0)
        load.assert_not_called()


if __name__ == "__main__":
    unittest.main()
