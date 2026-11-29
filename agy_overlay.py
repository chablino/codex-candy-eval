"""Give one Agy window its own --gemini_dir that shares ~/.gemini state by link."""

from __future__ import annotations

import os
import shutil
from pathlib import Path


CLI_SUBDIR_NAME = "antigravity-cli"
OVERLAY_PREFIX = "codex-candy-eval-agy-"
# Files the launcher writes into each window's antigravity-cli directory.
LAUNCHER_CLI_FILES = frozenset({"settings.json", "provider-settings.json"})
_UNSHARED_TOP_ENTRIES = frozenset({CLI_SUBDIR_NAME})
_UNSHARED_CLI_ENTRIES = LAUNCHER_CLI_FILES | {"settings.json.bak", "cli.log"}

# Linked before Agy first creates them, so first writes land in the shared home
# instead of the temporary directory.
TOP_PRECREATED_DIRECTORIES = (
    "antigravity",
    "commands",
    "config",
)
TOP_PRECREATED_FILES = (
    "AGENTS.md",
    "GEMINI.md",
)
CLI_PRECREATED_DIRECTORIES = (
    "brain",
    "builtin",
    "cache",
    "conversations",
    "crashes",
    "implicit",
    "log",
    "presence",
)
CLI_PRECREATED_FILES = (
    "conversation_summaries.db",
    "hooks.json",
)


class AgyOverlayError(RuntimeError):
    """Raised when a window's Agy directory cannot share state safely."""


def _transient(name: str) -> bool:
    # Lock files, atomic-write temporaries, and SQLite WAL/journal sidecars
    # belong to active processes or follow the resolved database target.
    return (
        name.endswith((".lock", ".tmp", "-wal", "-shm", "-journal"))
        or ".tmp." in name
    )


def _link_directory_entries(
    overlay_dir: Path,
    shared_dir: Path,
    *,
    precreated_directories: tuple[str, ...],
    precreated_files: tuple[str, ...],
    unshared_entries: frozenset[str],
) -> None:
    for name in precreated_directories:
        target = shared_dir / name
        if not os.path.lexists(target):
            target.mkdir(mode=0o700)
    names = {
        name
        for name in os.listdir(shared_dir)
        if name not in unshared_entries and not _transient(name)
    }
    names.update(precreated_directories, precreated_files)
    for name in sorted(names):
        (overlay_dir / name).symlink_to(shared_dir / name)


def link_agy_shared_entries(overlay: Path, shared_home: Path) -> None:
    """Link shared ~/.gemini state into overlay with an isolated CLI directory."""
    try:
        shared_cli = shared_home / CLI_SUBDIR_NAME
        if not shared_cli.exists():
            if shared_cli.is_symlink():
                raise OSError("shared antigravity-cli path is a broken symlink")
            shared_cli.mkdir(mode=0o700)
        elif not shared_cli.is_dir():
            raise OSError("shared antigravity-cli path is not a directory")

        overlay_cli = overlay / CLI_SUBDIR_NAME
        overlay_cli.mkdir(mode=0o700)

        _link_directory_entries(
            overlay,
            shared_home,
            precreated_directories=TOP_PRECREATED_DIRECTORIES,
            precreated_files=TOP_PRECREATED_FILES,
            unshared_entries=_UNSHARED_TOP_ENTRIES,
        )
        _link_directory_entries(
            overlay_cli,
            shared_cli,
            precreated_directories=CLI_PRECREATED_DIRECTORIES,
            precreated_files=CLI_PRECREATED_FILES,
            unshared_entries=_UNSHARED_CLI_ENTRIES,
        )
    except OSError:
        raise AgyOverlayError("failed to link shared Agy state") from None


def _reclaim_directory_entries(
    overlay_dir: Path,
    shared_dir: Path,
    *,
    ignored_entries: frozenset[str],
) -> bool:
    failed = False
    names = sorted(os.listdir(overlay_dir))
    for name in names:
        source = overlay_dir / name
        if name in ignored_entries or _transient(name) or source.is_symlink():
            continue
        target = shared_dir / name
        try:
            if not os.path.lexists(target):
                shutil.move(source, target)
        except OSError:
            failed = True
    return failed


def reclaim_agy_overlay_entries(overlay: Path, shared_home: Path) -> None:
    """Move newly created state inside overlay into the shared ~/.gemini home.

    An entry that already exists in the shared home wins; the overlay copy is
    dropped with the temporary directory.
    """
    try:
        top_failed = _reclaim_directory_entries(
            overlay,
            shared_home,
            ignored_entries=_UNSHARED_TOP_ENTRIES,
        )
        overlay_cli = overlay / CLI_SUBDIR_NAME
        cli_failed = False
        if overlay_cli.is_dir() and not overlay_cli.is_symlink():
            cli_failed = _reclaim_directory_entries(
                overlay_cli,
                shared_home / CLI_SUBDIR_NAME,
                ignored_entries=_UNSHARED_CLI_ENTRIES,
            )
    except OSError:
        raise AgyOverlayError("failed to keep new Agy state") from None
    if top_failed or cli_failed:
        raise AgyOverlayError("failed to keep new Agy state")
