"""Import release history without changing current channel pointers.

Behavior reference: https://github.com/brosssh/revanced-external-bundles/tree/3a59398d667c83cd7033f859f3cb59237da92b3f/src/main/kotlin/me/brosssh/bundles
Independent implementation for the immutable catalog.
"""

import hashlib
import json
import re
from datetime import UTC, datetime
from functools import cache

try:
    from scripts.git_hosts import configured_source_key, normalize_source
    from scripts.history_files import (
        atomic_write,
        read_index,
        snapshot_observations,
        write_history_indexes,
        write_index,
    )
    from scripts.release_assets import (
        BUNDLE_TYPES,
        artifact_identity,
        artifact_signature,
        asset_extension,
        cached_bundle_family,
        cached_bundle_issue,
        choose_patch_bundle,
        extraction_matches_asset,
        provider_confirms_hash,
        provider_digest_key,
        release_assets,
        release_date,
        release_page_url,
        same_provider_digest,
    )
    from scripts.reseam_changelog import publisher_release_notes, reseam_notes_for_tag
    from scripts.revanced_api import OFFICIAL_SOURCE as REVANCED_SOURCE
    from scripts.source_policy import channel_input_path, legacy_channel_inputs
except ModuleNotFoundError:
    from git_hosts import configured_source_key, normalize_source
    from history_files import (
        atomic_write,
        read_index,
        snapshot_observations,
        write_history_indexes,
        write_index,
    )
    from release_assets import (
        BUNDLE_TYPES,
        artifact_identity,
        artifact_signature,
        asset_extension,
        cached_bundle_family,
        cached_bundle_issue,
        choose_patch_bundle,
        extraction_matches_asset,
        provider_confirms_hash,
        provider_digest_key,
        release_assets,
        release_date,
        release_page_url,
        same_provider_digest,
    )
    from reseam_changelog import publisher_release_notes, reseam_notes_for_tag
    from revanced_api import OFFICIAL_SOURCE as REVANCED_SOURCE
    from source_policy import channel_input_path, legacy_channel_inputs


def history_identity(source, version, download):
    data = json.dumps([source.lower(), version, download], separators=(",", ":")).encode()
    return hashlib.sha256(data).hexdigest()[:24]


def release_is_prerelease(release):
    if "prerelease" in release:
        return bool(release["prerelease"])
    return any(
        re.search(
            r"(^|[-._])(dev|alpha|beta|rc|pre)([-._\d]|$)", str(release.get(field) or "").lower()
        )
        for field in ("tag_name", "name")
    )


def historical_prerelease(raw, row):
    for flag in (raw.get("is_prerelease"), row.get("prerelease")):
        if isinstance(flag, bool):
            return flag
    version, _ = artifact_identity(raw)
    return release_is_prerelease({"tag_name": version})


def reconcile_release(raw, source, observations):
    """Apply the last successful upstream inventory; an outage supplies no new inventory."""
    versions = observations.get(source.lower())
    if versions is None:
        return True  # Older snapshots have no authoritative release inventory yet.
    version, _ = artifact_identity(raw)
    if not isinstance(version, str) or version not in versions:
        return False
    raw["is_prerelease"] = versions[version]
    return True


def restore_observations(path, snapshot):
    observations = read_index(path)
    # An empty index has no upstream observations. A source mapped to {} has
    # a confirmed empty inventory and must keep precedence over the snapshot.
    if not observations:
        observations = snapshot_observations(snapshot)
        if observations or not path.exists():
            write_index(path, observations)
    return observations


def timestamp_rank(value):
    try:
        stamp = datetime.fromisoformat(str(value))
        return (stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp).timestamp()
    except (TypeError, ValueError, OverflowError):
        return float("-inf")


def mark_latest_history(root, registry, inventory, *, observations=None):
    """Rank both release categories against history and configured channel inputs."""
    try:
        from scripts.source_policy import source_channels
    except ModuleNotFoundError:
        from source_policy import source_channels
    inventory = source_channels(inventory, root)
    if observations is None:
        observations = read_index(root / "internal/cache/history/releases.json")
    canonical = cache(normalize_source)
    newest = {}
    selected_history = {}

    def artifact(raw):
        if cached_bundle_issue(raw):
            return None
        version, download = artifact_identity(raw)
        family = cached_bundle_family(raw, download)
        if family not in BUNDLE_TYPES.values():
            return None
        return version, download, family, provider_digest_key(raw.get("provider_digest"))

    def consider(source, raw, key=None):
        rank = timestamp_rank(raw.get("created_at"))
        category = (source.lower(), bool(raw.get("is_prerelease")))
        # Current channel pointers win date ties, as in the public catalog.
        candidate = (rank, key is None, bool(registry.get(key, {}).get("is_latest")))
        if category not in newest or candidate > newest[category][0]:
            newest[category] = (candidate, key)

    for key, item in registry.items():
        try:
            path = (root / item["cache_path"]).resolve()
            if not path.is_relative_to((root / "internal/cache/history").resolve()):
                continue
            source = canonical(item["patches"], root)
            raw = json.loads(path.read_text(encoding="utf-8"))
            identity = artifact(raw) if isinstance(raw, dict) else None
            if identity is None or not reconcile_release(raw, source, observations):
                continue
            raw["is_prerelease"] = historical_prerelease(raw, item)
            selections = selected_history.setdefault((source.lower(), identity[0]), {})
            selections[raw["is_prerelease"]] = identity, raw
            consider(source, raw, key)
        except (OSError, ValueError, KeyError, RecursionError):
            continue
    for alias, settings in inventory.items():
        if not isinstance(settings, dict) or not settings.get("patches"):
            continue
        base = re.sub(r"-(latest|stable|dev)$", "", alias)
        path = channel_input_path(root / "internal/cache/bundles" / f"{base}-patch-bundles", alias)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                continue
            source = canonical(settings["patches"], root)
            identity = artifact(raw)
            if identity is None or not reconcile_release(raw, source, observations):
                continue
            selections = selected_history.get((source.lower(), identity[0]), {})
            if not isinstance(raw.get("is_prerelease"), bool):
                if settings.get("latest"):
                    flags = [flag for flag, (asset, _) in selections.items() if asset == identity]
                    raw["is_prerelease"] = (
                        flags[0] if len(flags) == 1
                        else release_is_prerelease({"tag_name": identity[0]})
                    )
                else:
                    raw["is_prerelease"] = bool(settings.get("prerelease"))
            if not settings.get("latest") and bool(settings.get("prerelease")) != bool(
                raw.get("is_prerelease")
            ):
                continue
            selected = selections.get(bool(raw["is_prerelease"]))
            if selected is not None:
                # History chooses replacement assets for this release. A stale
                # pointer does not mean the selected binary gets a channel pass.
                selected_identity, selected_raw = selected
                if selected_identity != identity:
                    continue
                if selected_raw.get("created_at"):
                    raw = selected_raw
            consider(source, raw)
        except (OSError, ValueError, KeyError, RecursionError):
            continue
    latest = {key for _, key in newest.values() if key is not None}
    for key, item in registry.items():
        item["is_latest"] = key in latest


def _current_inputs_for_retirement(cache, channels):
    for alias, settings in channels:
        base = re.sub(r"-(latest|stable|dev)$", "", alias)
        folder = cache / f"{base}-patch-bundles"
        canonical = folder / f"{alias}-patches-bundle.json"
        legacy = [
            path for path, name in legacy_channel_inputs(folder).items()
            if name == alias and path.is_file()
        ]
        if any(not path.resolve().is_relative_to(cache) for path in (canonical, *legacy)):
            raise ValueError("Unsafe current release input path")
        paths = [canonical, *legacy] if canonical.is_file() else legacy
        if paths:
            yield alias, settings, paths[0], paths[1:]


def retire_channel_inputs(root, channels, published):
    """Stop extracting deleted/replaced channel pointers after a complete inventory."""
    cache = (root / "internal/cache/bundles").resolve()
    for alias, settings, path, shadowed in _current_inputs_for_retirement(cache, channels):
        try:
            raw = json.loads(path.read_bytes())
        except (OSError, ValueError, RecursionError):
            continue
        if not isinstance(raw, dict):
            continue
        version, download = artifact_identity(raw)
        if not isinstance(version, str) or not isinstance(download, str):
            continue
        selected = published.get(version)
        if (
            selected is not None
            and selected["url"] == download
            and cached_bundle_family(raw, download) == selected["bundle_type"]
            and (
                settings.get("latest") or bool(settings.get("prerelease")) == selected["prerelease"]
            )
        ):
            checksum = selected.get("provider_digest")
            previous_checksum = raw.get("provider_digest")
            if same_provider_digest(checksum, previous_checksum):
                continue
            update_checksum = provider_digest_key(checksum) is None
            if not update_checksum and provider_digest_key(previous_checksum) is None:
                # Some hosts start publishing checksums for already downloaded releases.
                try:
                    proof = json.loads(path.with_name(f"{alias}-extraction.json").read_bytes())
                except (FileNotFoundError, ValueError, RecursionError):
                    proof = None
                update_checksum = (
                    isinstance(proof, dict)
                    and provider_confirms_hash(checksum, proof.get("file_hash"))
                    and extraction_matches_asset(proof, version, download, selected["bundle_type"])
                )
            if update_checksum:
                raw["provider_digest"] = checksum
                atomic_write(path, (json.dumps(raw, indent=2) + "\n").encode())
                continue
        # Remove shadowed pointers first so an interrupted cleanup can safely retry.
        for obsolete in (*shadowed, path):
            obsolete.unlink(missing_ok=True)


def save_history(root, inventory, release_sets):
    directory = root / "internal/cache/history"
    registry_path = directory / "sources.json"
    observations_path = directory / "releases.json"
    try:
        from scripts.historical_cache import load_history_indexes, registered_legacy_paths
        from scripts.source_policy import disabled_sources, source_channels
    except ModuleNotFoundError:
        from historical_cache import load_history_indexes, registered_legacy_paths
        from source_policy import disabled_sources, source_channels
    expanded = source_channels(inventory, root)
    previous, observations = load_history_indexes(root, expanded)
    previous_observations = observations.copy()
    canonical = cache(normalize_source)
    disabled = disabled_sources(inventory, root)
    channels = {}
    for alias, settings in sorted(expanded.items()):
        url = canonical(settings["patches"], root).lower()
        channels.setdefault(url, []).append((alias, settings))
    registry, by_source = {}, {}
    for key, item in previous.items():
        url = configured_source_key(item["patches"], channels, root)
        if url is not None:
            registry[key] = item
            by_source.setdefault(url, []).append(key)
    for url, entries in channels.items():
        if url in disabled:
            continue
        releases = release_sets.get(url)
        if releases is None:
            continue  # Preserve existing history when a host is unavailable.
        # A fully fetched release list is authoritative, including an empty list.
        # Drop registry pointers for deleted releases and removed patch assets.
        previous_keys = by_source.get(url, [])
        legacy_paths = registered_legacy_paths(
            root, url, ((key, previous[key]) for key in previous_keys)
        )
        for key in previous_keys:
            del registry[key]
        observations[url] = {}
        alias, settings = entries[0]
        source = canonical(settings["patches"], root)
        published = {}
        base = re.sub(r"-(latest|stable|dev)$", "", alias)
        for release in releases:
            if (
                release.get("draft")
                or release.get("upcoming_release")
                or not release.get("tag_name")
            ):
                continue
            assets = release_assets(release)
            selected = choose_patch_bundle(assets)
            if selected:
                observations[url][str(release["tag_name"])] = release_is_prerelease(
                    release
                )
            for asset in [selected] if selected else []:
                extension = asset_extension(asset)
                download = asset["url"]
                version = str(release["tag_name"])
                published[version] = {
                    "url": download, "prerelease": release_is_prerelease(release),
                    "provider_digest": asset.get("provider_digest"),
                    "bundle_type": BUNDLE_TYPES[extension],
                }
                identity = history_identity(source, version, download)
                key = f"history-{identity}-stable"
                folder = directory / f"history-{identity}-patch-bundles"
                path = folder / f"{key}-patches-bundle.json"
                if key not in previous and (version, download) in legacy_paths:
                    path = legacy_paths[version, download]
                    key = path.name.removesuffix("-patches-bundle.json")
                signature = artifact_signature(
                    download, assets, paired_by_provider=url == REVANCED_SOURCE.lower()
                )
                raw = {
                    "created_at": release_date(release),
                    "provider_digest": asset.get("provider_digest"),
                    "description": (
                        reseam_notes_for_tag(release).get("description")
                        or publisher_release_notes(release) or ""
                    ),
                    "download_url": download,
                    "bundle_type": BUNDLE_TYPES[extension],
                    "signature_download_url": signature,
                    "version": version,
                    "is_prerelease": release_is_prerelease(release),
                }
                if page_url := release_page_url(release):
                    raw["release_url"] = page_url
                if extension == ".jar":
                    raw = {**raw, "patches": {"version": version, "url": download}}
                    del raw["download_url"]  # Legacy extraction needs only the patches JAR.
                atomic_write(path, (json.dumps(raw, indent=2) + "\n").encode())
                registry[key] = {
                    "patches": source,
                    "historical": True,
                    "alias": base,
                    "cache_path": path.relative_to(root).as_posix(),
                    "prerelease": raw["is_prerelease"],
                    "is_latest": previous.get(key, {}).get("is_latest", False),
                }
        retire_channel_inputs(root, entries, published)
    observations = {
        source: versions for source, versions in observations.items() if source in channels
    }
    mark_latest_history(root, registry, expanded, observations=observations)
    if registry != previous or observations != previous_observations:
        write_history_indexes(directory, registry, observations)
    else:
        write_index(observations_path, observations)
        write_index(registry_path, registry)
    return registry
