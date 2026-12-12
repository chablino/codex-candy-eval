"""Translate a CC Switch modelCatalog into a Codex external model catalog."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any


_EFFORTS = (
    "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent",
)


def _bundled_models(home: Path) -> dict[str, dict[str, Any]]:
    """Use the installed CLI's own prompts and tools, independent of live settings."""
    executable = shutil.which("codex")
    if not executable:
        return {}
    try:
        result = subprocess.run(
            [executable, "debug", "models", "--bundled"],
            cwd=home,
            env={
                "PATH": os.environ.get("PATH", os.defpath),
                "HOME": str(home),
                "CODEX_HOME": str(home),
            },
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=5,
        )
        data = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
        # Older CLIs lack --bundled. The provider's own declarations still work.
        return {}
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        return {}
    return {
        row["slug"]: row for row in data["models"]
        if isinstance(row, dict) and _text(row.get("slug"))
        and isinstance(row.get("supported_reasoning_levels"), list)
    }


def _template(model: str, bundled: dict[str, dict[str, Any]]) -> dict[str, Any]:
    # Codex also recognizes versioned names and a single provider namespace.
    names = [model]
    if re.fullmatch(r"[a-zA-Z0-9_-]+/[^/]+", model):
        names.append(model.split("/", 1)[1])
    for name in names:
        slug = max((s for s in bundled if name.startswith(s)), key=len, default=None)
        if slug:
            return bundled[slug].copy()
    return {}


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _positive_int(value: object) -> int | None:
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,19}", value.strip()):
        value = int(value)
    return value if type(value) is int and 0 < value < 2**63 else None


def _custom_model(spec: dict[str, Any], name: str) -> dict[str, Any]:
    """Minimal native Responses model for IDs absent from the bundled catalog."""
    modalities = spec.get("input_modalities")
    text_only = isinstance(modalities, list) and "text" in modalities and "image" not in modalities
    return {
        "description": name,
        "base_instructions": _text(spec.get("base_instructions")) or (
            "You are Codex, a coding agent. You and the user share the same workspace "
            "and collaborate to achieve the user's goals."
        ),
        "shell_type": "shell_command",
        "default_reasoning_level": "high",
        "supported_reasoning_levels": [
            {"effort": "none", "description": "Disable Thinking"},
            {"effort": "high", "description": "Enabled Thinking"},
        ],
        "default_reasoning_summary": "none",
        "supports_parallel_tool_calls": spec.get("supports_parallel_tool_calls") is True,
        "support_verbosity": False,
        "supports_image_detail_original": False,
        "supports_search_tool": False,
        "experimental_supported_tools": [],
        "truncation_policy": {"mode": "bytes", "limit": 10000},
        "input_modalities": ["text"] if text_only else ["text", "image"],
        "context_window": 128000,
        "max_context_window": 128000,
        "effective_context_window_percent": 95,
    }


def _apply_reasoning(entry: dict[str, Any], spec: dict[str, Any]) -> None:
    declared = spec.get("reasoning_levels")
    if not isinstance(declared, list):
        return
    requested = {_text(level) for level in declared}
    levels = [level for level in _EFFORTS if level in requested]
    if not levels:
        return
    descriptions = {
        row["effort"]: row["description"] for row in entry["supported_reasoning_levels"]
        if isinstance(row, dict) and _text(row.get("effort")) and _text(row.get("description"))
    }
    entry["supported_reasoning_levels"] = [
        {"effort": level, "description": descriptions.get(level, level.capitalize())}
        for level in levels
    ]
    default = _text(spec.get("default_reasoning_level"))
    if default not in levels:
        default = entry.get("default_reasoning_level")
    entry["default_reasoning_level"] = default if default in levels else levels[-1]


def build_model_catalog(
    catalog: object, config: Mapping[str, Any], home: Path,
) -> dict[str, Any] | None:
    """Build only the selected provider's entries, in CC Switch display order."""
    if not isinstance(catalog, dict) or not isinstance(catalog.get("models"), list):
        return None
    specs = {}
    for row in catalog["models"]:
        model = _text(row.get("model")) if isinstance(row, dict) else ""
        if not model or model in specs:
            continue
        # CC Switch accepts both camelCase and snake_case model fields.
        specs[model] = {re.sub(r"([A-Z])", r"_\1", k).lower(): v for k, v in row.items()}
    if not specs:
        return None

    bundled = _bundled_models(home)
    provider_window = _positive_int(config.get("model_context_window"))
    provider_limit = _positive_int(config.get("model_auto_compact_token_limit"))
    models = []
    for index, (model, spec) in enumerate(specs.items()):
        entry = _template(model, bundled)
        name = _text(spec.get("display_name")) or (
            entry.get("display_name", model) if entry.get("slug") == model else model
        )
        if not entry:
            entry = _custom_model(spec, name)
        entry.update(
            slug=model, display_name=name, visibility="list", priority=1000 + index,
            supported_in_api=True, availability_nux=None, upgrade=None,
        )
        # Some bundled models omit fields required when read as external JSON.
        entry.setdefault("supports_reasoning_summaries", True)
        entry.setdefault("supports_parallel_tool_calls", True)
        if "base_instructions" not in entry and isinstance(entry.get("model_messages"), dict):
            entry["base_instructions"] = entry["model_messages"].get("instructions_template", "")

        window = provider_window or _positive_int(spec.get("context_window"))
        limit = provider_limit
        if window:
            entry.update(context_window=window, max_context_window=window)
            limit = limit or window * 9 // 10
        if limit:
            entry["auto_compact_token_limit"] = limit
        _apply_reasoning(entry, spec)

        # Official account features must be explicitly enabled for a relay.
        if spec.get("fast") is True and not entry.get("service_tiers"):
            entry["service_tiers"] = [
                {"id": "priority", "name": "Fast", "description": "Faster responses"}
            ]
            entry["additional_speed_tiers"] = ["fast"]
        elif spec.get("fast", catalog.get("officialSpeedTiers")) is not True:
            entry.update(service_tiers=[], additional_speed_tiers=[])
        if "use_responses_lite" in entry or "lite" in spec:
            entry["use_responses_lite"] = spec.get("lite") is True
        if spec.get("tool_mode") in ("direct", "code_mode_only"):
            entry["tool_mode"] = spec["tool_mode"]
        models.append(entry)
    return {"models": models}
