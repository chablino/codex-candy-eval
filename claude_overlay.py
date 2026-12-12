"""Give each Claude provider its own config directory that shares state by link."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from claude_plugin_state import STATE_DIRECTORY_NAME


GLOBAL_CONFIG_NAME = ".claude.json"
WINDOW_LOCK_NAME = ".window.lock"
# Files the launcher writes into each provider's profile directory.
LAUNCHER_FILES = frozenset(
    {"settings.json", "provider-settings.json", "mcp.json", WINDOW_LOCK_NAME}
)
# Entries that belong strictly to one provider's daemon/job namespace.
# Claude Code hashes CLAUDE_CONFIG_DIR for its daemon socket and expects
# daemon/ to be an owned 0700 directory, so sharing these by symlink would
# conflict with the shared home's daemon or other providers.
PROFILE_LOCAL_ENTRIES = frozenset({"daemon", "daemon.lock", "jobs"})
_UNSHARED_ENTRIES = (
    LAUNCHER_FILES
    | PROFILE_LOCAL_ENTRIES
    | {
        "settings.json.bak",
        GLOBAL_CONFIG_NAME,
        STATE_DIRECTORY_NAME,
    }
)
# Linked before Claude Code first creates them, so first writes land in the
# shared home instead of the profile directory.
PRECREATED_DIRECTORIES = (
    "agents",
    "backups",
    "cache",
    "commands",
    "file-history",
    "paste-cache",
    "plans",
    "plugins",
    "projects",
    "session-env",
    "sessions",
    "shell-snapshots",
    "skills",
    "todos",
)
PRECREATED_FILES = ("CLAUDE.md", "history.jsonl")


class ClaudeOverlayError(RuntimeError):
    """Raised when a provider's Claude directory cannot share state safely."""


def _transient(name: str) -> bool:
    # Lock directories and atomic-write temporaries belong to one process.
    return name.endswith((".lock", ".tmp")) or ".tmp." in name


def _ensure_symlink(link_path: Path, target: Path) -> None:
    if link_path.is_symlink():
        if os.readlink(link_path) == str(target):
            return
        link_path.unlink()
    link_path.symlink_to(target)


def link_shared_entries(
    overlay: Path, shared_home: Path, global_config: Path
) -> None:
    """Link shared Claude state into overlay; global_config backs .claude.json.

    Safe to call repeatedly on a persistent per-provider profile directory.
    """
    try:
        for name in PRECREATED_DIRECTORIES:
            target = shared_home / name
            if not os.path.lexists(target):
                target.mkdir(mode=0o700)
        names = {
            name
            for name in os.listdir(shared_home)
            if name not in _UNSHARED_ENTRIES and not _transient(name)
        }
        names.update(PRECREATED_DIRECTORIES, PRECREATED_FILES)
        for name in sorted(names):
            _ensure_symlink(overlay / name, shared_home / name)
        _ensure_symlink(overlay / GLOBAL_CONFIG_NAME, global_config)
        expected_links = names | {GLOBAL_CONFIG_NAME}
        for existing in sorted(os.listdir(overlay)):
            if existing in expected_links:
                continue
            entry = overlay / existing
            if not entry.is_symlink():
                continue
            if existing in PROFILE_LOCAL_ENTRIES or not entry.exists():
                entry.unlink()
    except OSError:
        raise ClaudeOverlayError("failed to link shared Claude state") from None


def reclaim_overlay_entries(
    overlay: Path, shared_home: Path, *, relink: bool = False
) -> None:
    """Move entries Claude Code created inside overlay into the shared home.

    An entry that already exists in the shared home wins. When relink is True
    (for a persistent profile directory), reclaimed or conflicting entries are
    replaced with symlinks to shared_home so running background workers keep
    working and future launches stay clean.
    """
    failed = False
    try:
        names = sorted(os.listdir(overlay))
    except OSError:
        raise ClaudeOverlayError("failed to keep new Claude state") from None
    for name in names:
        source = overlay / name
        if name in _UNSHARED_ENTRIES or _transient(name) or source.is_symlink():
            continue
        target = shared_home / name
        try:
            if not os.path.lexists(target):
                shutil.move(source, target)
                if relink:
                    source.symlink_to(target)
            elif relink:
                if source.is_dir():
                    shutil.rmtree(source)
                else:
                    source.unlink()
                source.symlink_to(target)
        except OSError:
            failed = True
    if failed:
        raise ClaudeOverlayError("failed to keep new Claude state")
