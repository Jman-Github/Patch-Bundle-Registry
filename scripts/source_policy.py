"""Canonical source switches shared by discovery, extraction and catalog generation."""

import json
import re
from functools import cache

try:
    from scripts.git_hosts import configured_source_key, normalize_source
    from scripts.history_files import atomic_write, read_index
except ModuleNotFoundError:
    from git_hosts import configured_source_key, normalize_source
    from history_files import atomic_write, read_index


def legacy_channel_inputs(folder):
    base = folder.name.removesuffix("-patch-bundles")
    return {
        folder / f"{base}-{channel}{suffix}": f"{base}-{channel}"
        for channel in ("latest", "stable", "dev")
        # Match the Kotlin parser's legacy filename precedence.
        for suffix in (".json", "-patches.json", "-bundle.json")
    }


def channel_input_path(folder, alias):
    canonical = folder / f"{alias}-patches-bundle.json"
    if canonical.is_file():
        return canonical
    for path, name in legacy_channel_inputs(folder).items():
        if name == alias and path.is_file():
            if not path.resolve().is_relative_to(folder.resolve()):
                raise ValueError("Legacy channel input escaped its cache folder")
            return path
    return canonical


def source_channels(inventory, root):
    """Expand one repository entry into the pipeline's private channel inputs.

    Accept legacy channel inventories so restored caches and older callers
    continue to work while the public configuration stays repository-based.
    Modern entries include disabled and need no channel flags; their keys may
    happen to end in a channel word without becoming a channel selector.
    """
    legacy_inventory = any(
        isinstance(settings, dict) and ("latest" in settings or "prerelease" in settings)
        for settings in inventory.values()
    )
    result = {}
    for name, settings in inventory.items():
        if not isinstance(settings, dict) or not settings.get("patches"):
            continue
        settings = dict(settings)
        integrations = settings.get("integrations", bool(settings.get("integration")))
        if not isinstance(integrations, bool):
            raise ValueError("Source integrations must be a boolean")
        if integrations and not settings.get("integration"):
            raise ValueError(f"Integrations repository is required for {name}")
        if not integrations:
            settings.pop("integration", None)
        legacy = (
            "latest" in settings
            or "prerelease" in settings
            or (
                re.search(r"-(latest|stable|dev)$", name)
                and (legacy_inventory or "disabled" not in settings)
            )
        )
        entries = (
            {name: settings}
            if legacy
            else {
                f"{name}-{channel}": {
                    **settings,
                    "patches": normalize_source(settings["patches"], root),
                    **(
                        {"integration": normalize_source(settings["integration"], root)}
                        if settings.get("integration")
                        else {}
                    ),
                    "latest": channel == "latest",
                    "prerelease": channel == "dev",
                }
                for channel in ("latest", "stable", "dev")
            }
        )
        for key, value in entries.items():
            if key in result:
                raise ValueError(f"Duplicate source channel: {key}")
            result[key] = value
    return result


def disabled_sources(inventory, root):
    result = {}
    for settings in inventory.values():
        if not isinstance(settings, dict) or not settings.get("patches"):
            continue
        disabled = settings.get("disabled", False)
        if not isinstance(disabled, bool):
            raise ValueError("Source disabled must be a boolean")
        if disabled:
            result[normalize_source(settings["patches"], root).lower()] = (
                settings.get("unavailable_reason") or "Disabled by the registry maintainer"
            )
    return result


def extraction_inputs(root, channels):
    """Yield the channel alias, repository alias, URL, and cache-relative bundle input."""
    canonical = cache(normalize_source)
    configured = set()
    for alias, row in channels.items():
        base = re.sub(r"-(latest|stable|dev)$", "", alias)
        path = f"bundles/{base}-patch-bundles/{alias}-patches-bundle.json"
        source = canonical(row["patches"], root).lower()
        configured.add(source)
        yield alias, base, source, path
    for alias, row in read_index(root / "internal/cache/history/sources.json").items():
        path = row["cache_path"].removeprefix("internal/cache/")
        yield alias, row.get("alias"), configured_source_key(row["patches"], configured, root), path


def exclusion_rules(excluded, selected):
    selected_folders = {path.rsplit("/", 1)[0] for path in selected}
    selected_names = {folder.rsplit("/", 1)[1] for folder in selected_folders}
    rules = set()
    for path in excluded:
        folder = path.rsplit("/", 1)[0]
        name = folder.rsplit("/", 1)[1]
        if folder in selected_folders:
            rules.add(path)
        elif name in selected_names:
            rules.add(folder)
        else:
            rules.add(name)
    return rules


def write_extraction_policy(root):
    channels = source_channels(json.loads((root / "config/sources.json").read_bytes()), root)
    disabled = unavailable_sources(channels, root)
    excluded, enabled = set(), set()
    for _, _, url, path in extraction_inputs(root, channels):
        (excluded if url is None or url in disabled else enabled).add(path)
    rules = exclusion_rules(excluded, enabled - excluded)
    path = root / "internal/cache/disabled-extraction.json"
    atomic_write(path, json.dumps(sorted(rules)).encode())
    return rules


PERMANENT_STATUS = {
    404: "404: Not Found",
    410: "410: Gone",
    451: "451: Unavailable For Legal Reasons",
}


def source_availability(root):
    try:
        value = json.loads((root / "database/source-availability.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return (
        {key: reason for key, reason in value.items() if isinstance(reason, str)}
        if isinstance(value, dict)
        else {}
    )


def save_availability(root, value):
    path = root / "database/source-availability.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(path)


def unavailable_sources(inventory, root):
    return {**source_availability(root), **disabled_sources(inventory, root)}
