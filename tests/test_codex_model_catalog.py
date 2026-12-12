import json
import os
import shutil
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from codex_model_catalog import build_model_catalog
from codex_runtime import materialize_codex_runtime
from cc_switch_config import SelectedProvider
from tests.test_cc_switch_config import CODEX_SETTINGS


class CodexModelCatalogTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)

    @mock.patch("codex_model_catalog._bundled_models")
    def test_empty_catalog_keeps_provider_toml_and_skips_probe(self, probe):
        settings = dict(CODEX_SETTINGS)
        settings["config"] = 'model_catalog_json = "/my/models.json"\n' + settings["config"]
        provider = SelectedProvider("id", "codex", "selected", settings)
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home)}, clear=True):
            for value in (None, {}, {"models": []}, {"models": [None, {}, {"model": " "}]}):
                settings["modelCatalog"] = value
                with self.subTest(value=value), materialize_codex_runtime(provider) as runtime:
                    config = tomllib.loads(runtime.config_path.read_text())
                    self.assertEqual(config["model_catalog_json"], "/my/models.json")
                    self.assertFalse((runtime.home / "cc-switch-model-catalog.json").exists())
        probe.assert_not_called()

    @mock.patch("codex_model_catalog.shutil.which", return_value="/bin/codex")
    @mock.patch("codex_model_catalog.subprocess.run")
    def test_bundle_is_isolated_and_aliases_keep_tools_and_prompts(self, run, which):
        template = {
            "slug": "gpt-test", "display_name": "Test", "visibility": "hide",
            "apply_patch_tool_type": "freeform", "default_reasoning_level": "low",
            "model_messages": {"instructions_template": "model instructions"},
            "supported_reasoning_levels": [{"effort": "low", "description": "Quick"}],
            "service_tiers": [{"id": "priority"}], "use_responses_lite": True,
        }
        run.return_value.stdout = json.dumps({"models": [
            dict(template, slug="gpt", apply_patch_tool_type="function"), template,
        ]})
        catalog = {"models": [
            {"model": "gpt-test", "reasoningLevels": ["high", "low", "low", "typo"]},
            {"model": "provider/gpt-test-suffix", "displayName": "Alias",
             "reasoningLevels": ["medium", "high"], "defaultReasoningLevel": "typo"},
            {"model": "gpt-test", "displayName": "Duplicate"},
        ]}
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "should-not-be-passed"}):
            original, alias = build_model_catalog(catalog, {}, self.home)["models"]
        self.assertEqual(run.call_args.args[0], ["/bin/codex", "debug", "models", "--bundled"])
        env = run.call_args.kwargs["env"]
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertEqual(env["CODEX_HOME"], str(self.home))
        self.assertEqual(original["display_name"], "Test")
        self.assertEqual(original["visibility"], "list")
        self.assertEqual(original["default_reasoning_level"], "low")
        self.assertEqual([x["effort"] for x in original["supported_reasoning_levels"]], ["low", "high"])
        self.assertEqual(original["supported_reasoning_levels"][0]["description"], "Quick")
        self.assertEqual(alias["apply_patch_tool_type"], "freeform")
        self.assertEqual(alias["base_instructions"], "model instructions")
        self.assertEqual(alias["display_name"], "Alias")
        self.assertEqual(alias["default_reasoning_level"], "high")
        self.assertFalse(alias["use_responses_lite"])
        self.assertEqual(alias["service_tiers"], [])

    @mock.patch("codex_model_catalog.shutil.which", return_value="/bin/codex")
    @mock.patch("codex_model_catalog.subprocess.run", side_effect=subprocess.TimeoutExpired("codex", 5))
    def test_custom_models_still_work_when_bundled_probe_fails(self, run, which):
        catalog = {"models": [
            {"model": "new-model", "inputModalities": ["text"], "contextWindow": "32000",
             "reasoning_levels": ["medium", "xhigh"], "default_reasoning_level": "medium"},
            {"model": "other"},
        ]}
        first, other = build_model_catalog(catalog, {}, self.home)["models"]
        self.assertEqual(first["input_modalities"], ["text"])
        self.assertEqual(first["context_window"], 32000)
        self.assertEqual(first["auto_compact_token_limit"], 28800)
        self.assertEqual(first["default_reasoning_level"], "medium")
        self.assertEqual([x["effort"] for x in other["supported_reasoning_levels"]], ["none", "high"])
        config = {"model_context_window": 64000, "model_auto_compact_token_limit": 50000}
        for entry in build_model_catalog(catalog, config, self.home)["models"]:
            self.assertEqual(entry["max_context_window"], 64000)
            self.assertEqual(entry["auto_compact_token_limit"], 50000)

    def test_installed_cli_accepts_generated_catalog(self):
        codex = shutil.which("codex")
        if not codex:
            self.skipTest("Codex CLI is unavailable")
        settings = dict(CODEX_SETTINGS)
        settings["config"] = settings["config"].replace("https://provider.example", "http://127.0.0.1:1")
        settings["modelCatalog"] = {"models": [
            {"model": "gpt-test", "reasoningLevels": ["low", "medium", "high"]},
            {"model": "gpt-6.3-astra", "reasoningLevels": ["medium", "xhigh"],
             "defaultReasoningLevel": "xhigh"},
        ]}
        provider = SelectedProvider("id", "codex", "selected", settings)
        env = {"CODEX_HOME": str(self.home), "HOME": str(self.home), "PATH": os.environ["PATH"]}
        with mock.patch.dict(os.environ, env, clear=True), materialize_codex_runtime(provider) as runtime:
            def debug_models(*args):
                return subprocess.run(
                    [codex, "debug", "models", *args], cwd=self.home, env=runtime.environment,
                    capture_output=True, text=True, timeout=10,
                )

            if debug_models("--help").returncode:
                self.skipTest("Installed Codex lacks debug models")
            result = debug_models()
            self.assertEqual(result.returncode, 0, result.stderr)
            custom, astra = json.loads(result.stdout)["models"]
            self.assertEqual(custom["slug"], "gpt-test")
            self.assertEqual(astra["default_reasoning_level"], "xhigh")
            self.assertEqual([x["effort"] for x in astra["supported_reasoning_levels"]],
                             ["medium", "xhigh"])
