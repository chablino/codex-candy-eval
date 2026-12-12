import json
import os
import signal
import sqlite3
import stat
import tempfile
import unittest
from copy import deepcopy
from contextlib import closing, contextmanager
from pathlib import Path
from unittest import mock

import cc_switch_config
from cc_switch_config import (
    CcSwitchConfigError,
    ClaudeProfileRuntime,
    ProviderRuntime,
    SelectedProvider,
    _sigterm_as_system_exit,
    _write_private_file,
    load_provider,
    materialize_provider,
    redact_text,
    use_provider,
)
from claude_plugin_state import ClaudePluginStateStore, RuntimeSnapshot


# Claude runtimes read this file on every launch, so keep tests off the real one.
_LIVE_SETTINGS_PATCH = mock.patch.object(
    cc_switch_config,
    "CLAUDE_LIVE_SETTINGS_PATH",
    Path("/nonexistent/claude/settings.json"),
)
# Claude profiles link a shared home into each window; never use the real one.
_CLAUDE_HOME_DIRECTORY = tempfile.TemporaryDirectory()
_CLAUDE_HOME_PATCHES = (
    mock.patch.object(
        cc_switch_config,
        "CLAUDE_DEFAULT_HOME",
        Path(_CLAUDE_HOME_DIRECTORY.name) / ".claude",
    ),
    mock.patch.object(
        cc_switch_config,
        "CLAUDE_DEFAULT_GLOBAL_CONFIG",
        Path(_CLAUDE_HOME_DIRECTORY.name) / ".claude.json",
    ),
    mock.patch.object(
        cc_switch_config,
        "AGY_DEFAULT_HOME",
        Path(_CLAUDE_HOME_DIRECTORY.name) / ".gemini",
    ),
    mock.patch.object(
        cc_switch_config,
        "AGY_LIVE_SETTINGS_PATH",
        Path(_CLAUDE_HOME_DIRECTORY.name) / ".gemini/antigravity-cli/settings.json",
    ),
    mock.patch.dict(os.environ),
)


def setUpModule():
    _LIVE_SETTINGS_PATCH.start()
    for patcher in _CLAUDE_HOME_PATCHES:
        patcher.start()
    os.environ["CODEX_HOME"] = _CLAUDE_HOME_DIRECTORY.name
    for key in ("CLAUDE_CONFIG_DIR", "CLAUDE_SECURESTORAGE_CONFIG_DIR"):
        os.environ.pop(key, None)


def tearDownModule():
    for patcher in reversed(_CLAUDE_HOME_PATCHES):
        patcher.stop()
    _LIVE_SETTINGS_PATCH.stop()
    _CLAUDE_HOME_DIRECTORY.cleanup()


CODEX_SETTINGS = {
    "config": """\
model = "gpt-test"
model_provider = "custom"

[model_providers.custom]
name = "Custom"
base_url = "https://provider.example/v1"
wire_api = "responses"
requires_openai_auth = true
""",
    "auth": {"OPENAI_API_KEY": "codex-test-secret"},
}
CLAUDE_SETTINGS = {
    "env": {"ANTHROPIC_AUTH_TOKEN": "claude-test-secret"},
    "model": "sonnet",
}
CLAUDE_PROFILE_SETTINGS = {
    "env": {
        "ANTHROPIC_BASE_URL": "https://claude-provider.example/v1",
        "ANTHROPIC_AUTH_TOKEN": "claude-profile-secret",
        "ANTHROPIC_MODEL": "mapped-sonnet",
        "ANTHROPIC_CUSTOM_HEADERS": "X-Test: profile-header",
    },
    "model": "sonnet",
    "effortLevel": "high",
    "enabledPlugins": {"example@marketplace": True},
}
# The provider settings file leaves plugin switches to the window's settings.
CLAUDE_PROVIDER_FILE_SETTINGS = {
    key: value
    for key, value in CLAUDE_PROFILE_SETTINGS.items()
    if key != "enabledPlugins"
}


class ProviderDatabase:
    def __init__(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "cc-switch.db"

    def create_schema(self, schema=None):
        schema = schema or """
            CREATE TABLE providers (
                id TEXT NOT NULL,
                app_type TEXT NOT NULL,
                name TEXT NOT NULL,
                settings_config TEXT NOT NULL,
                meta TEXT NOT NULL DEFAULT '{}'
            )
        """
        with closing(sqlite3.connect(self.path)) as connection:
            with connection:
                connection.execute(schema)

    def insert(self, provider_id, app_type, name, settings, meta=None):
        payload = settings if isinstance(settings, str) else json.dumps(settings)
        meta_payload = meta if isinstance(meta, str) else json.dumps(meta or {})
        with closing(sqlite3.connect(self.path)) as connection:
            with connection:
                connection.execute(
                    "INSERT INTO providers "
                    "(id, app_type, name, settings_config, meta) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (provider_id, app_type, name, payload, meta_payload),
                )

    def set_setting(self, key, value):
        with closing(sqlite3.connect(self.path)) as connection:
            with connection:
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS settings "
                    "(key TEXT PRIMARY KEY, value TEXT)"
                )
                connection.execute(
                    "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                    (key, value),
                )

    def close(self):
        self.directory.cleanup()


class RecordingConnection:
    def __init__(self, connection):
        self.connection = connection
        self.statements = []
        self.closed = False

    def execute(self, statement, parameters=()):
        self.statements.append(statement)
        return self.connection.execute(statement, parameters)

    def close(self):
        self.closed = True
        self.connection.close()


class LoadProviderTests(unittest.TestCase):
    def setUp(self):
        self.database = ProviderDatabase()
        self.addCleanup(self.database.close)
        self.database.create_schema()

    def recreate_schema(self, schema):
        self.database.path.unlink()
        self.database.create_schema(schema)

    def test_id_wins_over_name(self):
        self.database.insert("target", "codex", "first", CODEX_SETTINGS)
        self.database.insert("other", "codex", "target", CODEX_SETTINGS)

        selected = load_provider("codex", "target", self.database.path)

        self.assertEqual((selected.provider_id, selected.name), ("target", "first"))

    def test_unique_name_is_scoped_to_app_type(self):
        self.database.insert("codex-id", "codex", "anyrouter", CODEX_SETTINGS)
        self.database.insert("claude-id", "claude", "anyrouter", CLAUDE_SETTINGS)

        selected = load_provider("codex", "anyrouter", self.database.path)

        self.assertEqual(selected.provider_id, "codex-id")
        self.assertEqual(selected.app_type, "codex")
        self.assertEqual(selected.settings, CODEX_SETTINGS)

    def test_selected_provider_repr_hides_settings(self):
        self.database.insert("codex-id", "codex", "provider", CODEX_SETTINGS)

        selected = load_provider("codex", "provider", self.database.path)

        self.assertIsInstance(selected, SelectedProvider)
        self.assertNotIn("codex-test-secret", repr(selected))

    def test_codex_provider_parses_common_config_flag_from_meta(self):
        self.database.insert(
            "codex-id",
            "codex",
            "fengwind",
            CODEX_SETTINGS,
            meta={"commonConfigEnabled": True},
        )

        selected = load_provider("codex", "fengwind", self.database.path)

        self.assertEqual(selected.meta, {"commonConfigEnabled": True})
        self.assertNotIn("codex-test-secret", repr(selected))

    def test_obsolete_common_config_flag_is_ignored(self):
        self.database.insert(
            "codex-id",
            "codex",
            "bad",
            CODEX_SETTINGS,
            meta={"commonConfigEnabled": "true"},
        )

        selected = load_provider("codex", "bad", self.database.path)
        self.assertEqual(selected.settings, CODEX_SETTINGS)


    def test_duplicate_name_lists_ids_without_settings(self):
        self.database.insert("second", "codex", "same", CODEX_SETTINGS)
        self.database.insert("first", "codex", "same", CODEX_SETTINGS)

        with self.assertRaises(CcSwitchConfigError) as raised:
            load_provider("codex", "same", self.database.path)

        message = str(raised.exception)
        self.assertIn("first", message)
        self.assertIn("second", message)
        self.assertLess(message.index("first"), message.index("second"))
        self.assertNotIn("codex-test-secret", message)

    def test_missing_name_lists_only_requested_app_metadata(self):
        self.database.insert("codex-b", "codex", "Beta", CODEX_SETTINGS)
        self.database.insert("codex-a", "codex", "Alpha", CODEX_SETTINGS)
        self.database.insert("claude-id", "claude", "Hidden", CLAUDE_SETTINGS)

        with self.assertRaises(CcSwitchConfigError) as raised:
            load_provider("codex", "missing", self.database.path)

        message = str(raised.exception)
        self.assertIn("Alpha (codex-a)", message)
        self.assertIn("Beta (codex-b)", message)
        self.assertLess(message.index("Alpha"), message.index("Beta"))
        self.assertNotIn("Hidden", message)
        self.assertNotIn("claude-id", message)
        self.assertNotIn("codex-test-secret", message)

    def test_empty_app_list_reports_none(self):
        with self.assertRaises(CcSwitchConfigError) as raised:
            load_provider("claude", "missing", self.database.path)

        self.assertIn("available names/IDs: none", str(raised.exception))

    def test_duplicate_and_missing_paths_never_query_settings(self):
        self.database.insert("first", "codex", "same", CODEX_SETTINGS)
        self.database.insert("second", "codex", "same", CODEX_SETTINGS)
        real_connect = sqlite3.connect

        for selector in ("same", "missing"):
            with self.subTest(selector=selector):
                connections = []

                def recording_connect(*args, **kwargs):
                    connection = RecordingConnection(real_connect(*args, **kwargs))
                    connections.append(connection)
                    return connection

                with mock.patch.object(
                    cc_switch_config.sqlite3, "connect", recording_connect
                ):
                    with self.assertRaises(CcSwitchConfigError):
                        load_provider("codex", selector, self.database.path)

                selects = [
                    statement
                    for connection in connections
                    for statement in connection.statements
                    if statement.lstrip().upper().startswith("SELECT")
                ]
                self.assertTrue(selects)
                self.assertTrue(
                    all("settings_config" not in statement for statement in selects)
                )
                self.assertTrue(all(connection.closed for connection in connections))

    def test_success_uses_two_read_only_connections_and_closes_them(self):
        self.database.insert("codex-id", "codex", "provider", CODEX_SETTINGS)
        real_connect = sqlite3.connect
        calls = []
        connections = []

        def recording_connect(*args, **kwargs):
            calls.append((args, kwargs))
            connection = RecordingConnection(real_connect(*args, **kwargs))
            connections.append(connection)
            return connection

        with mock.patch.object(cc_switch_config.sqlite3, "connect", recording_connect):
            load_provider("codex", "provider", self.database.path)

        self.assertEqual(len(calls), 2)
        self.assertTrue(all(args[0].startswith("file:") for args, _ in calls))
        self.assertTrue(all("mode=ro" in args[0] for args, _ in calls))
        self.assertTrue(all(kwargs == {"uri": True} for _, kwargs in calls))
        self.assertTrue(all(connection.closed for connection in connections))
        self.assertTrue(
            all(
                statement.lstrip().upper().startswith(("SELECT", "PRAGMA"))
                for connection in connections
                for statement in connection.statements
            )
        )

    def test_missing_database_is_not_created(self):
        missing = Path(self.database.directory.name) / "missing.db"

        with self.assertRaisesRegex(CcSwitchConfigError, "not a file"):
            load_provider("codex", "anything", missing)

        self.assertFalse(missing.exists())

    def test_missing_providers_table_is_reported(self):
        self.recreate_schema("CREATE TABLE unrelated (id TEXT)")

        with self.assertRaisesRegex(CcSwitchConfigError, "providers table"):
            load_provider("codex", "anything", self.database.path)

    def test_missing_required_columns_are_reported(self):
        self.recreate_schema("CREATE TABLE providers (id TEXT, name TEXT)")

        with self.assertRaises(CcSwitchConfigError) as raised:
            load_provider("codex", "anything", self.database.path)

        message = str(raised.exception)
        self.assertIn("app_type", message)
        self.assertIn("settings_config", message)

    def test_invalid_json_is_sanitized_without_exception_chain(self):
        payload = "not-json-codex-test-secret"
        self.database.insert("bad", "codex", "bad", payload)

        with self.assertRaises(CcSwitchConfigError) as raised:
            load_provider("codex", "bad", self.database.path)

        self.assertIn("JSON object", str(raised.exception))
        self.assertNotIn(payload, str(raised.exception))
        self.assertIsNone(raised.exception.__cause__)
        self.assertIsNone(raised.exception.__context__)

    def test_nonstandard_json_constants_are_rejected(self):
        for index, constant in enumerate(("NaN", "Infinity", "-Infinity")):
            with self.subTest(constant=constant):
                provider_id = f"bad-{index}"
                payload = (
                    '{"config":"model=x","auth":{},"value":' + constant + "}"
                )
                self.database.insert(provider_id, "codex", provider_id, payload)
                with self.assertRaises(CcSwitchConfigError):
                    load_provider("codex", provider_id, self.database.path)

    def test_payload_must_be_text_containing_an_object(self):
        with closing(sqlite3.connect(self.database.path)) as connection:
            with connection:
                connection.execute(
                    "INSERT INTO providers VALUES (?, ?, ?, ?, ?)",
                    (
                        "binary",
                        "claude",
                        "binary",
                        sqlite3.Binary(b"{}"),
                        "{}",
                    ),
                )
        self.database.insert("array", "claude", "array", '["secret-value"]')

        for selector in ("binary", "array"):
            with self.subTest(selector=selector):
                with self.assertRaisesRegex(CcSwitchConfigError, "JSON object"):
                    load_provider("claude", selector, self.database.path)

    def test_codex_config_and_auth_shapes_are_validated_without_leakage(self):
        secret = "shape-secret-value"
        cases = (
            ("bad-config", {"config": {"token": secret}, "auth": {}}, "config"),
            ("bad-auth", {"config": "model=x", "auth": secret}, "auth"),
        )
        for provider_id, settings, field in cases:
            with self.subTest(provider_id=provider_id):
                self.database.insert(provider_id, "codex", provider_id, settings)
                with self.assertRaises(CcSwitchConfigError) as raised:
                    load_provider("codex", provider_id, self.database.path)
                self.assertIn(field, str(raised.exception))
                self.assertNotIn(secret, str(raised.exception))

    def test_claude_env_must_be_an_object_when_present(self):
        secret = "claude-shape-secret"
        self.database.insert("bad-env", "claude", "bad-env", {"env": secret})

        with self.assertRaises(CcSwitchConfigError) as raised:
            load_provider("claude", "bad-env", self.database.path)

        self.assertIn("env", str(raised.exception))
        self.assertNotIn(secret, str(raised.exception))

    def test_claude_env_may_be_absent(self):
        self.database.insert("claude-id", "claude", "provider", {"model": "sonnet"})

        selected = load_provider("claude", "provider", self.database.path)

        self.assertEqual(selected.settings, {"model": "sonnet"})

    def test_non_text_metadata_is_rejected_without_reading_payload(self):
        secret = "metadata-secret-value"
        with closing(sqlite3.connect(self.database.path)) as connection:
            with connection:
                connection.execute(
                    "INSERT INTO providers VALUES (?, ?, ?, ?, ?)",
                    (
                        "binary-name",
                        "codex",
                        sqlite3.Binary(b"bad-name"),
                        json.dumps({"config": secret, "auth": {}}),
                        "{}",
                    ),
                )

        with self.assertRaises(CcSwitchConfigError) as raised:
            load_provider("codex", "binary-name", self.database.path)

        self.assertIn("metadata", str(raised.exception))
        self.assertNotIn(secret, str(raised.exception))

    def test_unsupported_app_type_is_rejected_before_database_access(self):
        with mock.patch.object(cc_switch_config.sqlite3, "connect") as connect:
            with self.assertRaisesRegex(CcSwitchConfigError, "unsupported app type"):
                load_provider("opencode", "anything", self.database.path)

        connect.assert_not_called()


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)

    def test_codex_runtime_files_modes_and_environment(self):
        provider = SelectedProvider("id", "codex", "anyrouter", CODEX_SETTINGS)

        with mock.patch.dict(
            os.environ, {"CC_SWITCH_TEST_BASE": "inherited"}, clear=True
        ):
            with materialize_provider(provider) as runtime:
                root = Path(runtime.environment["CODEX_HOME"])
                self.assertEqual(
                    (root / "config.toml").read_text(encoding="utf-8"),
                    CODEX_SETTINGS["config"],
                )
                self.assertEqual(
                    json.loads((root / "auth.json").read_text(encoding="utf-8")),
                    CODEX_SETTINGS["auth"],
                )
                self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
                self.assertEqual(
                    stat.S_IMODE((root / "config.toml").stat().st_mode), 0o600
                )
                self.assertEqual(
                    stat.S_IMODE((root / "auth.json").stat().st_mode), 0o600
                )
                self.assertEqual(
                    runtime.environment["CC_SWITCH_TEST_BASE"], "inherited"
                )
                self.assertIn("codex-test-secret", runtime.secrets)
            self.assertFalse(root.exists())
            self.assertEqual(
                dict(os.environ), {"CC_SWITCH_TEST_BASE": "inherited"}
            )

    def test_claude_runtime_writes_complete_settings_and_inherits_environment(self):
        provider = SelectedProvider("id", "claude", "anyrouter", CLAUDE_SETTINGS)

        with mock.patch.dict(os.environ, {"CC_SWITCH_TEST_BASE": "inherited"}, clear=True):
            with materialize_provider(provider) as runtime:
                root = Path(runtime.environment["CLAUDE_CONFIG_DIR"])
                settings_path = root / "settings.json"
                self.assertEqual(
                    json.loads(settings_path.read_text(encoding="utf-8")),
                    CLAUDE_SETTINGS,
                )
                self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(settings_path.stat().st_mode), 0o600)
                self.assertEqual(
                    runtime.environment["CC_SWITCH_TEST_BASE"], "inherited"
                )
                self.assertIn("claude-test-secret", runtime.secrets)
            self.assertFalse(root.exists())

    def test_runtime_does_not_mutate_parent_environment(self):
        provider = SelectedProvider("id", "codex", "provider", CODEX_SETTINGS)
        before = dict(os.environ)

        with materialize_provider(provider) as runtime:
            self.assertNotEqual(runtime.environment.get("CODEX_HOME"), before.get("CODEX_HOME"))
            self.assertEqual(dict(os.environ), before)

        self.assertEqual(dict(os.environ), before)

    def test_runtime_is_cleaned_when_body_raises(self):
        provider = SelectedProvider("id", "claude", "provider", {"env": {}})
        root = None

        with self.assertRaisesRegex(RuntimeError, "body failure"):
            with materialize_provider(provider) as runtime:
                root = Path(runtime.environment["CLAUDE_CONFIG_DIR"])
                raise RuntimeError("body failure")

        self.assertIsNotNone(root)
        self.assertFalse(root.exists())

    def test_setup_failure_is_sanitized_and_does_not_yield(self):
        token = "setup-failure-secret-token"
        provider = SelectedProvider(
            "id", "codex", "provider", {"config": "model=x", "auth": {"token": token}}
        )
        yielded = False

        with mock.patch.object(
            cc_switch_config.os,
            "open",
            side_effect=OSError(f"cannot write {token}"),
        ):
            with self.assertRaises(CcSwitchConfigError) as raised:
                with materialize_provider(provider):
                    yielded = True

        self.assertFalse(yielded)
        self.assertNotIn(token, str(raised.exception))
        self.assertIsNone(raised.exception.__cause__)
        self.assertIsNone(raised.exception.__context__)

    def test_body_exception_wins_when_cleanup_also_fails(self):
        provider = SelectedProvider("id", "claude", "provider", {"env": {}})
        body_error = KeyboardInterrupt("body interrupt")
        cleanup_error = OSError("cleanup failure")
        real_cleanup = cc_switch_config.tempfile.TemporaryDirectory.cleanup

        def failing_cleanup(temporary_directory):
            real_cleanup(temporary_directory)
            raise cleanup_error

        with mock.patch.object(
            cc_switch_config.tempfile.TemporaryDirectory,
            "cleanup",
            autospec=True,
            side_effect=failing_cleanup,
        ) as cleanup:
            with self.assertRaises(KeyboardInterrupt) as raised:
                with materialize_provider(provider):
                    raise body_error

        self.assertIs(raised.exception, body_error)
        cleanup.assert_called_once()

    def test_cleanup_only_failure_is_sanitized_without_exception_chain(self):
        token = "cleanup-failure-secret-token"
        provider = SelectedProvider(
            "id", "claude", "provider", {"env": {"TOKEN": token}}
        )
        real_cleanup = cc_switch_config.tempfile.TemporaryDirectory.cleanup

        def failing_cleanup(temporary_directory):
            real_cleanup(temporary_directory)
            raise OSError(f"cleanup failed with {token}")

        with mock.patch.object(
            cc_switch_config.tempfile.TemporaryDirectory,
            "cleanup",
            autospec=True,
            side_effect=failing_cleanup,
        ):
            with self.assertRaises(CcSwitchConfigError) as raised:
                with materialize_provider(provider):
                    pass

        self.assertNotIn(token, str(raised.exception))
        self.assertIsNone(raised.exception.__cause__)
        self.assertIsNone(raised.exception.__context__)

    def test_private_file_descriptor_closes_when_fchmod_fails(self):
        path = Path(self.temp_dir.name) / "fchmod-failure"
        real_open = cc_switch_config.os.open
        descriptors = []

        def recording_open(*args, **kwargs):
            descriptor = real_open(*args, **kwargs)
            descriptors.append(descriptor)
            return descriptor

        with mock.patch.object(
            cc_switch_config.os, "open", side_effect=recording_open
        ), mock.patch.object(
            cc_switch_config.os, "fchmod", side_effect=OSError("fchmod failure")
        ):
            with self.assertRaises(OSError):
                _write_private_file(path, "content")

        with self.assertRaises(OSError):
            cc_switch_config.os.fstat(descriptors[0])

    def test_private_file_descriptor_closes_when_write_fails(self):
        path = Path(self.temp_dir.name) / "write-failure"
        real_open = cc_switch_config.os.open
        descriptors = []

        def recording_open(*args, **kwargs):
            descriptor = real_open(*args, **kwargs)
            descriptors.append(descriptor)
            return descriptor

        with mock.patch.object(
            cc_switch_config.os, "open", side_effect=recording_open
        ):
            with self.assertRaises(TypeError):
                _write_private_file(path, object())

        with self.assertRaises(OSError):
            cc_switch_config.os.fstat(descriptors[0])

    def test_redaction_handles_overlap_multiline_and_marker(self):
        self.assertEqual(
            redact_text("x acted y", ("act", "acted")), "x <redacted> y"
        )
        self.assertEqual(
            redact_text("before line-one\nline-two after", (" line-one\nline-two ",)),
            "before<redacted>after",
        )
        self.assertEqual(
            redact_text("top-secret", ("acted", "top-secret")), "<redacted>"
        )
        self.assertEqual(redact_text("unchanged", ("",)), "unchanged")

    def test_runtime_repr_hides_secrets_and_redact_method_works(self):
        token = "runtime-secret-token"
        runtime = ProviderRuntime(
            "id", "provider", {"CODEX_HOME": "/private/runtime"}, (token,)
        )

        self.assertNotIn(token, repr(runtime))
        self.assertEqual(runtime.redact(f"error: {token}"), "error: <redacted>")

    def test_sigterm_context_restores_previous_handler_and_raises_exit_code(self):
        previous = object()
        installed = []

        def record_signal(signum, handler):
            installed.append((signum, handler))

        with mock.patch.object(
            cc_switch_config.signal, "getsignal", return_value=previous
        ), mock.patch.object(cc_switch_config.signal, "signal", side_effect=record_signal):
            with self.assertRaises(SystemExit) as raised:
                with _sigterm_as_system_exit():
                    installed[0][1](signal.SIGTERM, None)

        self.assertEqual(raised.exception.code, 128 + signal.SIGTERM)
        self.assertEqual(installed[0][0], signal.SIGTERM)
        self.assertEqual(installed[1], (signal.SIGTERM, previous))

    def test_use_provider_installs_sigterm_handler_before_materialization(self):
        provider = SelectedProvider("id", "claude", "provider", {"env": {}})
        previous = object()
        current_handler = {"value": previous}

        def fake_signal(_signum, handler):
            current_handler["value"] = handler

        @contextmanager
        def interrupt_during_materialization(_provider):
            current_handler["value"](signal.SIGTERM, None)
            yield  # pragma: no cover

        with mock.patch.object(
            cc_switch_config, "load_provider", return_value=provider
        ) as load, mock.patch.object(
            cc_switch_config, "materialize_provider", interrupt_during_materialization
        ), mock.patch.object(
            cc_switch_config.signal, "getsignal", return_value=previous
        ), mock.patch.object(
            cc_switch_config.signal, "signal", side_effect=fake_signal
        ):
            with self.assertRaises(SystemExit) as raised:
                with use_provider("claude", "provider", Path("unused.db")):
                    pass

        self.assertEqual(raised.exception.code, 128 + signal.SIGTERM)
        self.assertIs(current_handler["value"], previous)
        load.assert_called_once_with("claude", "provider", Path("unused.db"))

    def test_use_provider_sigterm_cleans_runtime(self):
        provider = SelectedProvider("id", "claude", "provider", {"env": {}})
        previous = signal.getsignal(signal.SIGTERM)
        root = None

        with mock.patch.object(
            cc_switch_config, "load_provider", return_value=provider
        ):
            with self.assertRaises(SystemExit) as raised:
                with use_provider("claude", "provider") as runtime:
                    root = Path(runtime.environment["CLAUDE_CONFIG_DIR"])
                    handler = signal.getsignal(signal.SIGTERM)
                    handler(signal.SIGTERM, None)

        self.assertEqual(raised.exception.code, 128 + signal.SIGTERM)
        self.assertIsNotNone(root)
        self.assertFalse(root.exists())
        self.assertEqual(signal.getsignal(signal.SIGTERM), previous)

    def test_use_provider_rejects_windows_before_database_access(self):
        with mock.patch.object(cc_switch_config.os, "name", "nt"), mock.patch.object(
            cc_switch_config, "load_provider"
        ) as load:
            with self.assertRaisesRegex(CcSwitchConfigError, "macOS/Linux"):
                with use_provider("codex", "provider", Path("never.db")):
                    pass

        load.assert_not_called()


class ClaudeProfileRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.root = Path(self.temporary_directory.name)
        self.claude_home = self.root / "claude-home"
        self.claude_home.mkdir()
        self.global_config = self.root / ".claude.json"
        for patcher in (
            mock.patch.object(
                cc_switch_config, "CLAUDE_DEFAULT_HOME", self.claude_home
            ),
            mock.patch.object(
                cc_switch_config,
                "CLAUDE_DEFAULT_GLOBAL_CONFIG",
                self.global_config,
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.provider = SelectedProvider(
            "claude-id",
            "claude",
            "anyrouter",
            deepcopy(CLAUDE_PROFILE_SETTINGS),
        )

    def _window_lock_is_free(self, profile_dir: Path) -> bool:
        import fcntl

        lock_path = profile_dir / ".window.lock"
        descriptor = os.open(lock_path, os.O_RDWR)
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(descriptor, fcntl.LOCK_UN)
                return True
            except BlockingIOError:
                return False
        finally:
            os.close(descriptor)

    def test_profile_writes_complete_settings_and_preserves_shared_state(self):
        shared_settings = self.claude_home / "settings.json"
        shared_settings.write_text('{"model":"app-selected"}\n', encoding="utf-8")
        shared_session = self.claude_home / "projects" / "shared-session.jsonl"
        shared_session.parent.mkdir()
        shared_session.write_text("shared\n", encoding="utf-8")
        parent_environment = {
            "CLAUDE_CONFIG_DIR": str(self.claude_home),
            "ANTHROPIC_AUTH_TOKEN": "parent-auth-token",
            "ANTHROPIC_API_KEY": "parent-api-key",
            "CLAUDE_CODE_OAUTH_TOKEN": "parent-oauth-token",
            "INHERITED_VALUE": "kept",
        }

        with mock.patch.dict(os.environ, parent_environment, clear=True):
            with cc_switch_config.materialize_claude_profile(
                self.provider
            ) as runtime:
                self.assertIsInstance(runtime, ClaudeProfileRuntime)
                self.assertTrue(runtime.settings_path.is_file())
                settings_text = runtime.settings_path.read_text(encoding="utf-8")
                settings = json.loads(settings_text)
                self.assertEqual(settings, CLAUDE_PROVIDER_FILE_SETTINGS)
                self.assertEqual(
                    settings["env"]["ANTHROPIC_AUTH_TOKEN"],
                    "claude-profile-secret",
                )
                self.assertEqual(
                    settings["env"]["ANTHROPIC_BASE_URL"],
                    "https://claude-provider.example/v1",
                )
                self.assertEqual(
                    settings["env"]["ANTHROPIC_CUSTOM_HEADERS"],
                    "X-Test: profile-header",
                )
                self.assertEqual(
                    runtime.environment["CLAUDE_CONFIG_DIR"],
                    str(runtime.config_home),
                )
                self.assertEqual(
                    runtime.environment["ANTHROPIC_BASE_URL"],
                    "https://claude-provider.example/v1",
                )
                self.assertEqual(
                    runtime.environment["ANTHROPIC_AUTH_TOKEN"],
                    "claude-profile-secret",
                )
                self.assertNotIn("ANTHROPIC_API_KEY", runtime.environment)
                self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", runtime.environment)
                self.assertEqual(
                    runtime.environment["ANTHROPIC_MODEL"], "mapped-sonnet"
                )
                self.assertEqual(
                    runtime.environment["ANTHROPIC_CUSTOM_HEADERS"],
                    "X-Test: profile-header",
                )
                self.assertEqual(runtime.environment["INHERITED_VALUE"], "kept")
                self.assertEqual(
                    stat.S_IMODE(runtime.settings_path.stat().st_mode), 0o600
                )
                self.assertEqual(
                    stat.S_IMODE(runtime.settings_path.parent.stat().st_mode),
                    0o700,
                )
                self.assertNotIn("claude-profile-secret", repr(runtime))
                settings_path = runtime.settings_path
                self.assertEqual(dict(os.environ), parent_environment)
                self.assertEqual(
                    self.provider.settings, CLAUDE_PROFILE_SETTINGS
                )

            # Persistent profile stays intact after exit for /fork background
            # workers, while the window lock is released.
            self.assertTrue(settings_path.is_file())
            self.assertTrue(self._window_lock_is_free(settings_path.parent))
            self.assertEqual(dict(os.environ), parent_environment)

        self.assertEqual(
            shared_settings.read_text(encoding="utf-8"),
            '{"model":"app-selected"}\n',
        )
        self.assertEqual(shared_session.read_text(encoding="utf-8"), "shared\n")

    def test_profile_mcp_servers_are_materialized_as_private_mcp_config(self):
        self.provider.settings["mcpServers"] = {
            "dbx": {"command": "/test/dbx-mcp", "args": ["--serve"]}
        }

        with cc_switch_config.materialize_claude_profile(self.provider) as runtime:
            mcp_path = runtime.mcp_config_path
            self.assertIsNotNone(mcp_path)
            self.assertEqual(mcp_path.parent, runtime.settings_path.parent)
            self.assertEqual(stat.S_IMODE(mcp_path.stat().st_mode), 0o600)
            self.assertEqual(
                json.loads(mcp_path.read_text(encoding="utf-8")),
                {"mcpServers": {"dbx": {"command": "/test/dbx-mcp", "args": ["--serve"]}}},
            )

        self.assertTrue(mcp_path.is_file())
        self.assertTrue(self._window_lock_is_free(mcp_path.parent))

    def test_profile_without_mcp_servers_has_no_mcp_config(self):
        with cc_switch_config.materialize_claude_profile(self.provider) as runtime:
            self.assertIsNone(runtime.mcp_config_path)
            self.assertFalse(
                (runtime.settings_path.parent / "mcp.json").exists()
            )

    def test_profile_rejects_invalid_mcp_servers(self):
        for invalid in (
            ["dbx"],
            {"dbx": "/test/dbx-mcp"},
        ):
            with self.subTest(invalid=invalid):
                self.provider.settings["mcpServers"] = invalid
                with self.assertRaisesRegex(
                    CcSwitchConfigError, "mcpServers"
                ):
                    with cc_switch_config.materialize_claude_profile(self.provider):
                        pass

    def test_api_key_profile_removes_other_parent_credentials(self):
        provider = SelectedProvider(
            "claude-id",
            "claude",
            "provider",
            {
                "env": {
                    "ANTHROPIC_BASE_URL": "https://provider.example/v1",
                    "ANTHROPIC_API_KEY": "selected-api-key",
                }
            },
        )
        parent_environment = {
            "ANTHROPIC_AUTH_TOKEN": "parent-auth-token",
            "CLAUDE_CODE_OAUTH_TOKEN": "parent-oauth-token",
        }

        with mock.patch.dict(os.environ, parent_environment, clear=True):
            with cc_switch_config.materialize_claude_profile(provider) as runtime:
                self.assertIn("ANTHROPIC_API_KEY", runtime.environment)
                self.assertEqual(
                    runtime.environment["ANTHROPIC_API_KEY"], "selected-api-key"
                )
                self.assertNotIn("ANTHROPIC_AUTH_TOKEN", runtime.environment)
                self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", runtime.environment)

    def test_invalid_profiles_are_rejected_before_temporary_directory_creation(self):
        validation_secret = "claude-validation-secret"
        valid_environment = {
            "ANTHROPIC_BASE_URL": "https://provider.example/v1",
            "ANTHROPIC_AUTH_TOKEN": validation_secret,
        }
        cases = (
            (
                "wrong-app",
                SelectedProvider(
                    "id", "codex", "provider", {"env": valid_environment}
                ),
            ),
            ("missing-env", SelectedProvider("id", "claude", "provider", {})),
            (
                "non-object-env",
                SelectedProvider(
                    "id", "claude", "provider", {"env": [validation_secret]}
                ),
            ),
            (
                "missing-url",
                SelectedProvider(
                    "id",
                    "claude",
                    "provider",
                    {"env": {"ANTHROPIC_AUTH_TOKEN": validation_secret}},
                ),
            ),
            (
                "blank-url",
                SelectedProvider(
                    "id",
                    "claude",
                    "provider",
                    {"env": {**valid_environment, "ANTHROPIC_BASE_URL": "   "}},
                ),
            ),
            (
                "non-text-url",
                SelectedProvider(
                    "id",
                    "claude",
                    "provider",
                    {"env": {**valid_environment, "ANTHROPIC_BASE_URL": 7}},
                ),
            ),
            (
                "no-auth",
                SelectedProvider(
                    "id",
                    "claude",
                    "provider",
                    {"env": {"ANTHROPIC_BASE_URL": "https://provider.example/v1"}},
                ),
            ),
            (
                "two-auth",
                SelectedProvider(
                    "id",
                    "claude",
                    "provider",
                    {
                        "env": {
                            **valid_environment,
                            "ANTHROPIC_API_KEY": "second-secret",
                        }
                    },
                ),
            ),
            (
                "two-auth-one-empty",
                SelectedProvider(
                    "id",
                    "claude",
                    "provider",
                    {
                        "env": {
                            **valid_environment,
                            "ANTHROPIC_API_KEY": "",
                        }
                    },
                ),
            ),
            (
                "blank-auth",
                SelectedProvider(
                    "id",
                    "claude",
                    "provider",
                    {
                        "env": {
                            **valid_environment,
                            "ANTHROPIC_AUTH_TOKEN": "  ",
                        }
                    },
                ),
            ),
            (
                "non-text-auth",
                SelectedProvider(
                    "id",
                    "claude",
                    "provider",
                    {
                        "env": {
                            **valid_environment,
                            "ANTHROPIC_AUTH_TOKEN": 7,
                        }
                    },
                ),
            ),
            (
                "config-dir",
                SelectedProvider(
                    "id",
                    "claude",
                    "provider",
                    {
                        "env": {
                            **valid_environment,
                            "CLAUDE_CONFIG_DIR": "/private/other",
                        }
                    },
                ),
            ),
            (
                "empty-key",
                SelectedProvider(
                    "id",
                    "claude",
                    "provider",
                    {"env": {**valid_environment, "": "value"}},
                ),
            ),
            (
                "equals-key",
                SelectedProvider(
                    "id",
                    "claude",
                    "provider",
                    {"env": {**valid_environment, "BAD=KEY": "value"}},
                ),
            ),
            (
                "nul-key",
                SelectedProvider(
                    "id",
                    "claude",
                    "provider",
                    {"env": {**valid_environment, "BAD\0KEY": "value"}},
                ),
            ),
            (
                "non-text-key",
                SelectedProvider(
                    "id",
                    "claude",
                    "provider",
                    {"env": {**valid_environment, 7: "value"}},
                ),
            ),
            (
                "nul-value",
                SelectedProvider(
                    "id",
                    "claude",
                    "provider",
                    {"env": {**valid_environment, "HEADER": "bad\0value"}},
                ),
            ),
            (
                "non-text-value",
                SelectedProvider(
                    "id",
                    "claude",
                    "provider",
                    {"env": {**valid_environment, "HEADER": 7}},
                ),
            ),
        )
        expected_error = (
            "Claude TUI launcher supports only CC Switch proxy profiles with "
            "ANTHROPIC_BASE_URL and exactly one API credential"
        )

        for label, provider in cases:
            with self.subTest(label=label), mock.patch.object(
                cc_switch_config.tempfile, "TemporaryDirectory"
            ) as temporary_directory:
                with self.assertRaises(CcSwitchConfigError) as raised:
                    with cc_switch_config.materialize_claude_profile(provider):
                        pass

                self.assertEqual(str(raised.exception), expected_error)
                self.assertNotIn(validation_secret, str(raised.exception))
                self.assertIsNone(raised.exception.__cause__)
                self.assertIsNone(raised.exception.__context__)
                temporary_directory.assert_not_called()

    def test_env_only_settings_are_written_as_complete_json_object(self):
        provider_settings = {
            "env": {
                "ANTHROPIC_BASE_URL": "https://provider.example/v1",
                "ANTHROPIC_API_KEY": "api-secret",
            }
        }
        provider = SelectedProvider(
            "claude-id",
            "claude",
            "provider",
            deepcopy(provider_settings),
        )

        with cc_switch_config.materialize_claude_profile(provider) as runtime:
            self.assertTrue(runtime.settings_path.is_file())
            self.assertEqual(
                json.loads(runtime.settings_path.read_text(encoding="utf-8")),
                provider_settings,
            )

    def test_concurrent_profiles_are_unique_per_provider_and_reused_for_same_provider(self):
        second_provider = SelectedProvider(
            "second",
            "claude",
            "second",
            deepcopy(CLAUDE_PROFILE_SETTINGS),
        )

        with cc_switch_config.materialize_claude_profile(self.provider) as first:
            first_path = first.settings_path
            self.assertFalse(self._window_lock_is_free(first.config_home))
            with cc_switch_config.materialize_claude_profile(
                second_provider
            ) as second:
                second_path = second.settings_path
                self.assertNotEqual(first_path, second_path)
                self.assertFalse(self._window_lock_is_free(second.config_home))
            self.assertTrue(second_path.is_file())
            self.assertTrue(self._window_lock_is_free(second_path.parent))
            self.assertFalse(self._window_lock_is_free(first_path.parent))
        self.assertTrue(first_path.is_file())
        self.assertTrue(self._window_lock_is_free(first_path.parent))

        with cc_switch_config.materialize_claude_profile(self.provider) as third:
            self.assertEqual(third.config_home, first_path.parent)

    def test_profile_releases_window_lock_when_body_raises(self):
        settings_path = None

        with self.assertRaisesRegex(RuntimeError, "body failure"):
            with cc_switch_config.materialize_claude_profile(
                self.provider
            ) as runtime:
                settings_path = runtime.settings_path
                raise RuntimeError("body failure")

        self.assertIsNotNone(settings_path)
        self.assertTrue(settings_path.parent.is_dir())
        self.assertTrue(self._window_lock_is_free(settings_path.parent))

    def test_partial_directory_is_removed_after_sanitized_setup_failure(self):
        created_root = None

        def fail_after_write(path, content):
            nonlocal created_root
            created_root = path.parent
            path.write_text(content, encoding="utf-8")
            raise OSError("claude-setup-secret")

        with mock.patch.object(
            cc_switch_config,
            "_write_private_file_atomic",
            side_effect=fail_after_write,
        ):
            with self.assertRaises(CcSwitchConfigError) as raised:
                with cc_switch_config.materialize_claude_profile(self.provider):
                    pass

        self.assertIsNotNone(created_root)
        self.assertFalse(created_root.exists())
        self.assertNotIn("claude-setup-secret", str(raised.exception))
        self.assertIsNone(raised.exception.__cause__)
        self.assertIsNone(raised.exception.__context__)

    def test_existing_profile_is_preserved_when_a_later_launch_fails(self):
        with cc_switch_config.materialize_claude_profile(self.provider) as runtime:
            profile_dir = runtime.config_home
            (profile_dir / "jobs").mkdir()
            (profile_dir / "jobs" / "forked").write_text("alive", "utf-8")

        with mock.patch.object(
            cc_switch_config,
            "_write_private_file_atomic",
            side_effect=OSError("later-setup-secret"),
        ):
            with self.assertRaises(CcSwitchConfigError) as raised:
                with cc_switch_config.materialize_claude_profile(self.provider):
                    pass

        self.assertNotIn("later-setup-secret", str(raised.exception))
        self.assertEqual(
            (profile_dir / "jobs" / "forked").read_text("utf-8"), "alive"
        )
        self.assertTrue(self._window_lock_is_free(profile_dir))

    def test_cleanup_only_failure_is_sanitized_without_exception_chain(self):
        with mock.patch.object(
            cc_switch_config,
            "_reclaim_claude_window",
            side_effect=OSError("claude-cleanup-secret"),
        ):
            with self.assertRaises(CcSwitchConfigError) as raised:
                with cc_switch_config.materialize_claude_profile(
                    self.provider
                ) as runtime:
                    profile_dir = runtime.config_home

        self.assertNotIn("claude-cleanup-secret", str(raised.exception))
        self.assertIsNone(raised.exception.__cause__)
        self.assertIsNone(raised.exception.__context__)
        self.assertTrue(self._window_lock_is_free(profile_dir))

    def test_body_exception_wins_when_claude_cleanup_also_fails(self):
        body_error = KeyboardInterrupt("body interrupt")

        with mock.patch.object(
            cc_switch_config,
            "_reclaim_claude_window",
            side_effect=OSError("cleanup failure"),
        ) as reclaim:
            with self.assertRaises(KeyboardInterrupt) as raised:
                with cc_switch_config.materialize_claude_profile(
                    self.provider
                ) as runtime:
                    profile_dir = runtime.config_home
                    raise body_error

        self.assertIs(raised.exception, body_error)
        reclaim.assert_called_once()
        self.assertTrue(self._window_lock_is_free(profile_dir))

    def test_use_claude_profile_installs_sigterm_before_materialization(self):
        previous = object()
        current_handler = {"value": previous}
        materialized_providers = []

        def fake_signal(_signum, handler):
            current_handler["value"] = handler

        @contextmanager
        def interrupt_during_materialization(provider, **_options):
            materialized_providers.append(provider)
            current_handler["value"](signal.SIGTERM, None)
            yield  # pragma: no cover

        database_path = self.root / "unused.db"
        with mock.patch.object(
            cc_switch_config, "load_provider", return_value=self.provider
        ) as load, mock.patch.object(
            cc_switch_config,
            "materialize_claude_profile",
            interrupt_during_materialization,
        ), mock.patch.object(
            cc_switch_config.signal, "getsignal", return_value=previous
        ), mock.patch.object(
            cc_switch_config.signal, "signal", side_effect=fake_signal
        ):
            with self.assertRaises(SystemExit) as raised:
                with cc_switch_config.use_claude_profile(
                    "anyrouter", database_path
                ):
                    pass

        self.assertEqual(raised.exception.code, 128 + signal.SIGTERM)
        self.assertIs(current_handler["value"], previous)
        load.assert_called_once_with("claude", "anyrouter", database_path)
        self.assertEqual(materialized_providers[0].provider_id, self.provider.provider_id)

    def test_use_claude_profile_sigterm_cleans_temporary_settings(self):
        previous = signal.getsignal(signal.SIGTERM)
        settings_path = None

        with mock.patch.object(
            cc_switch_config, "load_provider", return_value=self.provider
        ) as load:
            with self.assertRaises(SystemExit) as raised:
                with cc_switch_config.use_claude_profile(
                    "anyrouter", self.root / "cc-switch.db"
                ) as runtime:
                    settings_path = runtime.settings_path
                    handler = signal.getsignal(signal.SIGTERM)
                    self.assertTrue(callable(handler))
                    handler(signal.SIGTERM, None)

        self.assertEqual(raised.exception.code, 128 + signal.SIGTERM)
        self.assertIsNotNone(settings_path)
        self.assertTrue(settings_path.parent.is_dir())
        self.assertTrue(self._window_lock_is_free(settings_path.parent))
        self.assertEqual(signal.getsignal(signal.SIGTERM), previous)
        load.assert_called_once_with(
            "claude", "anyrouter", self.root / "cc-switch.db"
        )

    def test_use_claude_profile_rejects_windows_before_database_access(self):
        with mock.patch.object(cc_switch_config.os, "name", "nt"), mock.patch.object(
            cc_switch_config, "load_provider"
        ) as load:
            with self.assertRaisesRegex(CcSwitchConfigError, "macOS/Linux"):
                with cc_switch_config.use_claude_profile(
                    "provider", Path("never.db")
                ):
                    pass

        load.assert_not_called()


class ClaudeDefaultEffortTests(unittest.TestCase):
    def provider(self, effort):
        settings = deepcopy(CLAUDE_PROFILE_SETTINGS)
        settings["env"]["CLAUDE_CODE_EFFORT_LEVEL"] = effort
        return SelectedProvider("claude-id", "claude", "anyrouter", settings)

    def test_profile_moves_effort_level_out_of_env(self):
        provider = self.provider(" Max ")

        with mock.patch.dict(os.environ, {}, clear=True):
            with cc_switch_config.materialize_claude_profile(provider) as runtime:
                settings = json.loads(runtime.settings_path.read_text("utf-8"))

        self.assertEqual(runtime.default_effort, "max")
        self.assertEqual(settings["env"], CLAUDE_PROFILE_SETTINGS["env"])
        self.assertNotIn("CLAUDE_CODE_EFFORT_LEVEL", runtime.environment)
        self.assertEqual(
            provider.settings["env"]["CLAUDE_CODE_EFFORT_LEVEL"], " Max "
        )

    def test_values_rejected_by_effort_flag_stay_in_env(self):
        for effort in ("auto", "unset", "32000", "ultracode", ""):
            with self.subTest(effort=effort), mock.patch.dict(
                os.environ, {}, clear=True
            ):
                with cc_switch_config.materialize_claude_profile(
                    self.provider(effort)
                ) as runtime:
                    settings = json.loads(
                        runtime.settings_path.read_text("utf-8")
                    )

                self.assertIsNone(runtime.default_effort)
                self.assertEqual(
                    settings["env"]["CLAUDE_CODE_EFFORT_LEVEL"], effort
                )
                self.assertEqual(
                    runtime.environment["CLAUDE_CODE_EFFORT_LEVEL"], effort
                )

    def test_shell_exported_effort_level_is_kept(self):
        with mock.patch.dict(
            os.environ, {"CLAUDE_CODE_EFFORT_LEVEL": "low"}, clear=True
        ):
            with cc_switch_config.materialize_claude_profile(
                self.provider("max")
            ) as runtime:
                self.assertEqual(runtime.default_effort, "max")
                self.assertEqual(
                    runtime.environment["CLAUDE_CODE_EFFORT_LEVEL"], "low"
                )

    def test_eval_runtime_moves_effort_level_out_of_settings(self):
        provider = self.provider("xhigh")

        with materialize_provider(provider) as runtime:
            settings_path = (
                Path(runtime.environment["CLAUDE_CONFIG_DIR"]) / "settings.json"
            )
            settings = json.loads(settings_path.read_text("utf-8"))

        self.assertEqual(runtime.default_effort, "xhigh")
        self.assertEqual(settings["env"], CLAUDE_PROFILE_SETTINGS["env"])
        self.assertEqual(
            provider.settings["env"]["CLAUDE_CODE_EFFORT_LEVEL"], "xhigh"
        )

        codex = SelectedProvider(
            "codex-id", "codex", "provider", deepcopy(CODEX_SETTINGS)
        )
        with materialize_provider(codex) as runtime:
            self.assertIsNone(runtime.default_effort)


class ClaudeProfilePluginTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.shared = self.root / "claude-home"
        self.shared.mkdir()
        self.provider = SelectedProvider(
            "claude-id", "claude", "anyrouter", deepcopy(CLAUDE_PROFILE_SETTINGS)
        )
        environment = mock.patch.dict(
            os.environ, {"CLAUDE_CONFIG_DIR": str(self.shared)}, clear=True
        )
        environment.start()
        self.addCleanup(environment.stop)
        self.store = ClaudePluginStateStore(self.shared)
        (self.shared / "plugins").mkdir()
        (self.shared / "plugins" / "installed_plugins.json").write_text(json.dumps({
            "version": 2, "plugins": {
                "example@marketplace": [{"scope": "user"}],
                "new@marketplace": [{"scope": "user"}],
            },
        }))

    def window(self, runtime):
        return json.loads((runtime.config_home / "settings.json").read_text("utf-8"))

    def test_window_runs_in_its_own_config_directory(self):
        (self.shared / "projects").mkdir()
        (self.shared / "settings.json").write_text('{"model":"shared"}\n', "utf-8")

        with cc_switch_config.materialize_claude_profile(self.provider) as runtime:
            home = runtime.config_home
            self.assertNotEqual(home, self.shared)
            self.assertEqual(runtime.environment["CLAUDE_CONFIG_DIR"], str(home))
            self.assertEqual(runtime.settings_path, home / "provider-settings.json")
            self.assertEqual(
                json.loads(runtime.settings_path.read_text("utf-8")),
                CLAUDE_PROVIDER_FILE_SETTINGS,
            )
            self.assertEqual(
                self.window(runtime),
                {"enabledPlugins": {"example@marketplace": True}},
            )
            self.assertEqual(
                stat.S_IMODE((home / "settings.json").stat().st_mode), 0o600
            )
            self.assertEqual(
                os.readlink(home / "projects"), str(self.shared / "projects")
            )
            self.assertEqual(
                os.readlink(home / ".claude.json"), str(self.shared / ".claude.json")
            )
            self.assertEqual(
                runtime.environment["CLAUDE_SECURESTORAGE_CONFIG_DIR"],
                str(self.shared),
            )

        self.assertTrue(home.is_dir())
        self.assertTrue((self.shared / "projects").is_dir())
        self.assertEqual(
            (self.shared / "settings.json").read_text("utf-8"),
            '{"model":"shared"}\n',
        )

    def test_default_home_and_keychain_names_match_plain_claude(self):
        user_home = self.root / "user-home"
        user_home.mkdir()
        default_home = user_home / ".claude"
        global_config = user_home / ".claude.json"

        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            cc_switch_config, "CLAUDE_DEFAULT_HOME", default_home
        ), mock.patch.object(
            cc_switch_config, "CLAUDE_DEFAULT_GLOBAL_CONFIG", global_config
        ):
            with cc_switch_config.materialize_claude_profile(
                self.provider
            ) as runtime:
                self.assertTrue(default_home.is_dir())
                self.assertEqual(
                    os.readlink(runtime.config_home / ".claude.json"),
                    str(global_config),
                )
                self.assertEqual(
                    os.readlink(runtime.config_home / "projects"),
                    str(default_home / "projects"),
                )
                self.assertEqual(
                    runtime.environment["CLAUDE_SECURESTORAGE_CONFIG_DIR"], ""
                )

    def test_existing_keychain_setting_is_kept(self):
        os.environ["CLAUDE_SECURESTORAGE_CONFIG_DIR"] = "/custom/storage"

        with cc_switch_config.materialize_claude_profile(self.provider) as runtime:
            self.assertEqual(
                runtime.environment["CLAUDE_SECURESTORAGE_CONFIG_DIR"],
                "/custom/storage",
            )

    def test_missing_configured_home_is_rejected_before_window_creation(self):
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.root / "missing")

        with mock.patch.object(
            cc_switch_config.tempfile, "TemporaryDirectory"
        ) as temporary_directory:
            with self.assertRaisesRegex(CcSwitchConfigError, "CLAUDE_CONFIG_DIR"):
                with cc_switch_config.materialize_claude_profile(self.provider):
                    pass

        temporary_directory.assert_not_called()

    def test_saved_switch_overrides_baseline(self):
        baseline = {"example@marketplace": True}
        self.store.apply_runtime_changes(
            "claude-id",
            baseline,
            RuntimeSnapshot(baseline, frozenset()),
            RuntimeSnapshot({"example@marketplace": False}, frozenset()),
        )

        with cc_switch_config.materialize_claude_profile(self.provider) as runtime:
            self.assertEqual(
                self.window(runtime),
                {"enabledPlugins": {"example@marketplace": False}},
            )

    def test_switch_changed_in_window_is_saved_for_provider_only(self):
        with cc_switch_config.materialize_claude_profile(self.provider) as runtime:
            (runtime.config_home / "settings.json").write_text(
                json.dumps(
                    {
                        "enabledPlugins": {
                            "example@marketplace": False,
                            "new@marketplace": True,
                        },
                        "theme": "light",
                    }
                ),
                "utf-8",
            )

        self.assertEqual(
            self.store.load_provider_plugins("claude-id"),
            {"example@marketplace": False, "new@marketplace": True},
        )
        self.assertEqual(self.store.load_provider_plugins("other-id"), {})
        self.assertFalse((self.shared / "settings.json").exists())

    def test_unreadable_window_switches_save_nothing(self):
        for damage in ("corrupt", "missing"):
            with self.subTest(damage=damage):
                with self.assertRaisesRegex(
                    CcSwitchConfigError, "failed to finalize"
                ):
                    with cc_switch_config.materialize_claude_profile(
                        self.provider
                    ) as runtime:
                        window_settings = runtime.config_home / "settings.json"
                        if damage == "corrupt":
                            window_settings.write_text("{", "utf-8")
                        else:
                            window_settings.unlink()

                self.assertEqual(self.store.load_provider_plugins("claude-id"), {})

    def test_corrupt_saved_state_needs_reset(self):
        sidecar = self.store._sidecar_path("claude-id")
        sidecar.parent.mkdir(parents=True)
        sidecar.write_text("{", "utf-8")

        with self.assertRaises(CcSwitchConfigError) as raised:
            with cc_switch_config.materialize_claude_profile(self.provider):
                pass

        self.assertIn("--reset-plugin-state", str(raised.exception))
        self.assertIsNone(raised.exception.__context__)

        with cc_switch_config.materialize_claude_profile(
            self.provider, reset_plugin_state=True
        ) as runtime:
            self.assertEqual(
                self.window(runtime),
                {"enabledPlugins": {"example@marketplace": True}},
            )
        self.assertFalse(sidecar.exists())

    def test_invalid_provider_plugin_switches_are_rejected(self):
        self.provider.settings["enabledPlugins"] = ["example@marketplace"]

        with self.assertRaisesRegex(CcSwitchConfigError, "enabledPlugins"):
            with cc_switch_config.materialize_claude_profile(self.provider):
                pass

    def test_install_records_made_in_window_point_at_shared_home(self):
        cache = self.shared / "plugins" / "cache" / "mkt" / "demo" / "1.0.0"
        record = self.shared / "plugins" / "installed_plugins.json"

        with cc_switch_config.materialize_claude_profile(self.provider) as runtime:
            cache.mkdir(parents=True)
            record.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "plugins": {
                            "demo@mkt": [
                                {
                                    "installPath": str(
                                        runtime.config_home
                                        / "plugins/cache/mkt/demo/1.0.0"
                                    )
                                }
                            ]
                        },
                    }
                ),
                "utf-8",
            )

        installed = json.loads(record.read_text("utf-8"))
        self.assertEqual(
            installed["plugins"]["demo@mkt"][0]["installPath"], str(cache)
        )

    def test_state_created_in_window_is_kept_in_shared_home(self):
        with cc_switch_config.materialize_claude_profile(self.provider) as runtime:
            profile_dir = runtime.config_home
            (profile_dir / "statsig").mkdir()
            (profile_dir / "statsig" / "id").write_text("kept", "utf-8")

        self.assertEqual(
            (self.shared / "statsig" / "id").read_text("utf-8"), "kept"
        )
        self.assertTrue((profile_dir / "statsig").is_symlink())
        self.assertEqual(
            os.readlink(profile_dir / "statsig"), str(self.shared / "statsig")
        )

    def test_same_provider_concurrent_windows_preserve_and_converge_plugin_switches(self):
        # First window disables example@marketplace before second window opens.
        with cc_switch_config.materialize_claude_profile(self.provider) as first:
            first_settings = first.config_home / "settings.json"
            first_settings.write_text(
                json.dumps(
                    {
                        "enabledPlugins": {
                            "example@marketplace": False,
                            "new@marketplace": True,
                        }
                    }
                ),
                "utf-8",
            )
            with cc_switch_config.materialize_claude_profile(
                self.provider
            ) as second:
                self.assertEqual(second.config_home, first.config_home)
                # Second window preserves first window's unsynced /plugin edits.
                self.assertEqual(
                    self.window(second)["enabledPlugins"],
                    {"example@marketplace": False, "new@marketplace": True},
                )
                # Second window disables new@marketplace.
                first_settings.write_text(
                    json.dumps(
                        {
                            "enabledPlugins": {
                                "example@marketplace": False,
                                "new@marketplace": False,
                            }
                        }
                    ),
                    "utf-8",
                )
                # Simulate first window finishing before second window reverses new@marketplace.
                # Re-opening another nested check is equivalent: leave second window open,
                # flip new@marketplace back to False (baseline) inside second window.
            self.assertEqual(
                self.store.load_provider_plugins("claude-id"),
                {"example@marketplace": False},
            )
            # First window flips example@marketplace back to True before exiting.
            first_settings.write_text(
                json.dumps({"enabledPlugins": {"example@marketplace": True}}),
                "utf-8",
            )

        self.assertEqual(self.store.load_provider_plugins("claude-id"), {})

    def test_daemon_and_jobs_stay_isolated_per_provider_across_exit(self):
        (self.shared / "daemon").mkdir()
        (self.shared / "daemon" / "control.key").write_text("shared-key", "utf-8")
        (self.shared / "jobs").mkdir()
        (self.shared / "jobs" / "pins.json").write_text("{}", "utf-8")

        with cc_switch_config.materialize_claude_profile(self.provider) as runtime:
            profile_dir = runtime.config_home
            self.assertFalse(os.path.lexists(profile_dir / "daemon"))
            self.assertFalse(os.path.lexists(profile_dir / "jobs"))
            (profile_dir / "daemon").mkdir(mode=0o700)
            (profile_dir / "daemon" / "control.key").write_text("profile-key", "utf-8")
            (profile_dir / "daemon.lock").write_text("99999", "utf-8")
            (profile_dir / "jobs").mkdir(mode=0o700)
            (profile_dir / "jobs" / "fork1").mkdir()

        self.assertEqual(
            (profile_dir / "daemon" / "control.key").read_text("utf-8"),
            "profile-key",
        )
        self.assertTrue((profile_dir / "jobs" / "fork1").is_dir())
        self.assertEqual(
            (self.shared / "daemon" / "control.key").read_text("utf-8"),
            "shared-key",
        )
        self.assertFalse((self.shared / "jobs" / "fork1").exists())

    def test_clearing_mcp_keeps_empty_config_while_background_state_exists(self):
        with_mcp = SelectedProvider(
            "claude-id",
            "claude",
            "anyrouter",
            {
                **deepcopy(CLAUDE_PROFILE_SETTINGS),
                "mcpServers": {"dbx": {"command": "/test/dbx-mcp"}},
            },
        )
        with cc_switch_config.materialize_claude_profile(with_mcp) as runtime:
            profile_dir = runtime.config_home
            mcp_path = runtime.mcp_config_path
            self.assertTrue(mcp_path.is_file())
            (profile_dir / "daemon.lock").write_text("12345", "utf-8")

        # Clearing MCP while daemon.lock exists writes an empty object instead of unlinking.
        with cc_switch_config.materialize_claude_profile(self.provider) as runtime:
            self.assertIsNone(runtime.mcp_config_path)
            self.assertTrue(mcp_path.is_file())
            self.assertEqual(
                json.loads(mcp_path.read_text("utf-8")), {"mcpServers": {}}
            )

        # Once background state is gone, next launch removes stale mcp.json.
        (profile_dir / "daemon.lock").unlink()
        with cc_switch_config.materialize_claude_profile(self.provider) as runtime:
            self.assertIsNone(runtime.mcp_config_path)
            self.assertFalse(mcp_path.exists())

    def test_nested_profile_config_dir_unwraps_to_shared_home(self):
        (self.shared / "settings.json").write_text(
            json.dumps({"env": {"SHARED_FLAG": "from-shared"}}), "utf-8"
        )
        with cc_switch_config.materialize_claude_profile(self.provider) as outer:
            nested_env = {
                "CLAUDE_CONFIG_DIR": str(outer.config_home),
                "CLAUDE_SECURESTORAGE_CONFIG_DIR": outer.environment[
                    "CLAUDE_SECURESTORAGE_CONFIG_DIR"
                ],
            }
            with mock.patch.dict(os.environ, nested_env, clear=True):
                loaded = cc_switch_config.apply_claude_live_config(self.provider)
                self.assertEqual(
                    loaded.shared_settings["env"]["SHARED_FLAG"], "from-shared"
                )
                other = SelectedProvider(
                    "other-id", "claude", "other", deepcopy(CLAUDE_PROFILE_SETTINGS)
                )
                with cc_switch_config.materialize_claude_profile(other) as inner:
                    self.assertEqual(
                        inner.config_home.parent,
                        self.shared / ".cc-switch-tui" / "profiles",
                    )
                    self.assertEqual(
                        os.readlink(inner.config_home / "projects"),
                        str(self.shared / "projects"),
                    )

    def test_use_claude_profile_passes_reset_through(self):
        calls = []

        @contextmanager
        def fake_materialize(provider, *, reset_plugin_state=False):
            calls.append(reset_plugin_state)
            yield "runtime"

        with mock.patch.object(
            cc_switch_config, "load_provider", return_value=self.provider
        ), mock.patch.object(
            cc_switch_config, "materialize_claude_profile", fake_materialize
        ):
            with cc_switch_config.use_claude_profile(
                "anyrouter", self.root / "unused.db", reset_plugin_state=True
            ) as runtime:
                self.assertEqual(runtime, "runtime")

        self.assertEqual(calls, [True])


class ClaudeProfileRuntimeApiTests(unittest.TestCase):
    def test_runtime_type_is_public(self):
        self.assertTrue(hasattr(cc_switch_config, "ClaudeProfileRuntime"))

    def test_materializer_is_public(self):
        self.assertTrue(hasattr(cc_switch_config, "materialize_claude_profile"))

    def test_selector_context_is_public(self):
        self.assertTrue(hasattr(cc_switch_config, "use_claude_profile"))


AGY_PROFILE_SETTINGS = {
    "env": {
        "GEMINI_API_KEY": "agy-profile-secret",
        "GOOGLE_GEMINI_BASE_URL": "https://gemini-relay.example",
    },
    "config": {
        "model": {
            "name": "Gemini 3.8 Flash (High)",
        }
    },
}


class AgyProfileTests(unittest.TestCase):
    def setUp(self):
        self.database = ProviderDatabase()
        self.addCleanup(self.database.close)
        self.database.create_schema()
        self.root = self.database.path.parent
        self.shared_home = self.root / ".gemini"
        self.live_settings = self.shared_home / "antigravity-cli" / "settings.json"
        for patcher in (
            mock.patch.object(cc_switch_config, "AGY_DEFAULT_HOME", self.shared_home),
            mock.patch.object(
                cc_switch_config, "AGY_LIVE_SETTINGS_PATH", self.live_settings
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def insert_agy(self, settings=None, provider_id="agy-id", name="relay"):
        self.database.insert(
            provider_id, "agy", name, settings if settings is not None else AGY_PROFILE_SETTINGS
        )

    def test_load_provider_scopes_agy_separately_from_codex_and_claude(self):
        self.database.insert("codex-id", "codex", "shared-name", CODEX_SETTINGS)
        self.database.insert("claude-id", "claude", "shared-name", CLAUDE_SETTINGS)
        self.insert_agy(name="shared-name")

        selected = load_provider("agy", "shared-name", self.database.path)

        self.assertEqual(selected.provider_id, "agy-id")
        self.assertEqual(selected.app_type, "agy")

    def test_relay_profile_materializes_private_files_and_cleans_up(self):
        self.live_settings.parent.mkdir(parents=True)
        self.live_settings.write_text(
            json.dumps(
                {
                    "agentMode": "accept-edits",
                    "permissions": {"allow": ["command(git status)"]},
                    "model": "Wrong Live Model",
                    "modelProvider": "gemini",
                    "gcp": {"project": "wrong-gcp-project"},
                }
            ),
            encoding="utf-8",
        )
        (self.shared_home / "config").mkdir(parents=True)
        (self.shared_home / "config" / "mcp_config.json").write_text(
            '{"mcpServers":{"demo":{"command":"echo"}}}', encoding="utf-8"
        )
        self.insert_agy()

        with mock.patch.dict(
            os.environ,
            {
                "GOOGLE_API_KEY": "stale-google-key",
                "GOOGLE_GEMINI_BASE_URL": "https://stale.example",
                "GOOGLE_CLOUD_PROJECT": "stale-project",
                "KEEP_ME": "kept",
            },
            clear=True,
        ):
            with cc_switch_config.use_agy_profile("relay", self.database.path) as runtime:
                gemini_dir = runtime.gemini_dir
                self.assertEqual(stat.S_IMODE(gemini_dir.stat().st_mode), 0o700)
                user_path = gemini_dir / "antigravity-cli" / "settings.json"
                self.assertEqual(stat.S_IMODE(user_path.stat().st_mode), 0o600)
                self.assertEqual(
                    stat.S_IMODE(runtime.settings_path.stat().st_mode), 0o600
                )
                self.assertEqual(
                    json.loads(user_path.read_text("utf-8")),
                    {
                        "agentMode": "accept-edits",
                        "permissions": {"allow": ["command(git status)"]},
                    },
                )
                self.assertEqual(
                    json.loads(runtime.settings_path.read_text("utf-8")),
                    {"modelProvider": "gemini"},
                )
                self.assertEqual(runtime.default_model, "Gemini 3.8 Flash (High)")
                self.assertEqual(
                    runtime.environment["GEMINI_API_KEY"], "agy-profile-secret"
                )
                self.assertEqual(
                    runtime.environment["GOOGLE_GEMINI_BASE_URL"],
                    "https://gemini-relay.example",
                )
                self.assertNotIn("GOOGLE_API_KEY", runtime.environment)
                self.assertNotIn("GOOGLE_CLOUD_PROJECT", runtime.environment)
                self.assertEqual(runtime.environment["KEEP_ME"], "kept")
                self.assertTrue((gemini_dir / "config").is_symlink())
                (gemini_dir / "antigravity-cli" / "installation_id").write_text(
                    "new-install-id", encoding="utf-8"
                )

        self.assertFalse(gemini_dir.exists())
        self.assertEqual(
            (self.shared_home / "antigravity-cli" / "installation_id").read_text(
                encoding="utf-8"
            ),
            "new-install-id",
        )
        # Live shared settings file is untouched.
        self.assertEqual(
            json.loads(self.live_settings.read_text("utf-8"))["model"],
            "Wrong Live Model",
        )

    def test_pure_api_key_profile_clears_inherited_base_url_and_maps_google_api_key(self):
        self.insert_agy(
            {
                "env": {
                    "GOOGLE_API_KEY": "google-fallback-secret",
                    "GEMINI_MODEL": "gemini-3.8-flash-low",
                    "AGY_CLI_HIDE_ACCOUNT_INFO": "1",
                }
            }
        )

        with mock.patch.dict(
            os.environ,
            {"GOOGLE_GEMINI_BASE_URL": "https://leftover-relay.example"},
            clear=True,
        ):
            with cc_switch_config.use_agy_profile("relay", self.database.path) as runtime:
                self.assertEqual(
                    runtime.environment["GEMINI_API_KEY"], "google-fallback-secret"
                )
                self.assertNotIn("GOOGLE_API_KEY", runtime.environment)
                self.assertNotIn("GOOGLE_GEMINI_BASE_URL", runtime.environment)
                self.assertNotIn("GEMINI_MODEL", runtime.environment)
                self.assertEqual(
                    runtime.environment["AGY_CLI_HIDE_ACCOUNT_INFO"], "1"
                )
                self.assertEqual(runtime.default_model, "gemini-3.8-flash-low")

    def test_live_settings_with_utf8_bom_is_accepted(self):
        self.live_settings.parent.mkdir(parents=True)
        self.live_settings.write_bytes(
            '\ufeff{"agentMode":"plan","modelProvider":"gemini"}'.encode("utf-8")
        )
        self.insert_agy()

        with cc_switch_config.use_agy_profile("relay", self.database.path) as runtime:
            window_user = json.loads(
                (runtime.gemini_dir / "antigravity-cli" / "settings.json").read_text(
                    "utf-8"
                )
            )
            self.assertEqual(window_user, {"agentMode": "plan"})

    def test_official_or_conflicting_or_invalid_agy_profiles_are_rejected_without_leaking_secrets(self):
        bad_cases = (
            {},
            {"config": {"model": {"name": "Gemini 3.8 Flash (Low)"}}},
            {"env": {}},
            {"env": {"GEMINI_API_KEY": "   "}},
            {
                "env": {
                    "GEMINI_API_KEY": "secret-one",
                    "GOOGLE_API_KEY": "secret-two",
                }
            },
            {
                "env": {
                    "GEMINI_API_KEY": "secret-one",
                    "GOOGLE_GEMINI_BASE_URL": "https://a.example",
                    "GEMINI_BASE_URL": "https://b.example",
                }
            },
            {
                "env": {
                    "GEMINI_API_KEY": "secret-one",
                    "GOOGLE_GENAI_USE_VERTEXAI": "1",
                }
            },
            {"env": "secret-not-an-object"},
            {"env": {"GEMINI_API_KEY": "secret-one"}, "config": ["bad"]},
            {
                "env": {"GEMINI_API_KEY": "secret-one"},
                "config": {"model": 123},
            },
        )
        for index, settings in enumerate(bad_cases):
            provider_id = f"bad-{index}"
            self.insert_agy(settings=settings, provider_id=provider_id, name=provider_id)
            with self.subTest(index=index):
                with self.assertRaises(CcSwitchConfigError) as raised:
                    with cc_switch_config.use_agy_profile(
                        provider_id, self.database.path
                    ):
                        self.fail("invalid Agy profile must not launch")
                message = str(raised.exception)
                self.assertNotIn("secret-one", message)
                self.assertNotIn("secret-two", message)
                self.assertNotIn("secret-not-an-object", message)
                self.assertIsNone(raised.exception.__context__)


class AgyProfileRuntimeApiTests(unittest.TestCase):
    def test_runtime_type_is_public(self):
        self.assertTrue(hasattr(cc_switch_config, "AgyProfileRuntime"))

    def test_materializer_is_public(self):
        self.assertTrue(hasattr(cc_switch_config, "materialize_agy_profile"))

    def test_selector_context_is_public(self):
        self.assertTrue(hasattr(cc_switch_config, "use_agy_profile"))


if __name__ == "__main__":
    unittest.main()
