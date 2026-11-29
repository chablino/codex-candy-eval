"""Launch interactive Antigravity CLI (agy) with one CC Switch Agy provider."""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from collections.abc import Sequence

from cc_switch_config import CcSwitchConfigError, use_agy_profile

_NON_MODEL_SUBCOMMANDS = frozenset(
    {
        "agent",
        "agents",
        "changelog",
        "help",
        "install",
        "mcp",
        "mic-serve",
        "models",
        "plugin",
        "plugins",
        "remote-control",
        "update",
    }
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--cc-switch-config",
        required=True,
        help="CC Switch Agy provider display name or ID",
    )
    return parser


def _is_launcher_owned_argument(argument: str) -> bool:
    return (
        argument in {"--gemini_dir", "-gemini_dir", "--settings", "-settings"}
        or argument.startswith(
            ("--gemini_dir=", "-gemini_dir=", "--settings=", "-settings=")
        )
    )


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = _build_parser()
    arguments, forwarded_unknown = parser.parse_known_args(argv)
    arguments.agy_args = forwarded_unknown
    if arguments.agy_args[:1] == ["--"]:
        arguments.agy_args = arguments.agy_args[1:]
    if any(
        _is_launcher_owned_argument(argument)
        for argument in arguments.agy_args
    ):
        parser.error(
            "forwarded agy arguments cannot include --gemini_dir or --settings; "
            "the launcher supplies them"
        )
    return arguments


def _has_model_argument(arguments: Sequence[str]) -> bool:
    return any(
        argument in {"--model", "-model"}
        or argument.startswith(("--model=", "-model="))
        for argument in arguments
    )


def _is_non_model_subcommand(arguments: Sequence[str]) -> bool:
    return bool(arguments) and arguments[0] in _NON_MODEL_SUBCOMMANDS


def _find_agy_executable() -> str | None:
    return shutil.which("agy")


def main(argv: Sequence[str] | None = None) -> int:
    arguments = parse_args(argv)
    executable = _find_agy_executable()
    if executable is None:
        print(
            "ERROR: Antigravity CLI executable (agy) was not found in PATH",
            file=sys.stderr,
        )
        return 2

    try:
        with use_agy_profile(arguments.cc_switch_config) as runtime:
            model_arguments = (
                ["--model", runtime.default_model]
                if runtime.default_model is not None
                and not _has_model_argument(arguments.agy_args)
                and not _is_non_model_subcommand(arguments.agy_args)
                else []
            )
            process = subprocess.run(
                [
                    executable,
                    f"--gemini_dir={runtime.gemini_dir}",
                    f"--settings={runtime.settings_path}",
                    *model_arguments,
                    *arguments.agy_args,
                ],
                env=runtime.environment,
            )
    except CcSwitchConfigError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except OSError:
        print("ERROR: failed to launch Antigravity CLI", file=sys.stderr)
        return 2

    return process.returncode


if __name__ == "__main__":
    raise SystemExit(main())
