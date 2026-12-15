"""Remove unconfigured sources without deleting disabled or shared entities."""

import json
import re
import shutil

try:
    from scripts.app_catalog import build_apps, bundle_packages
    from scripts.catalog_records import encode
    from scripts.extraction_policy import is_internal_patch
    from scripts.git_hosts import (
        configured_source_key,
        endpoint,
        normalize_source,
        release_inventory_url,
        release_origin,
        track_release_repository,
    )
    from scripts.historical_cache import load_history_indexes
    from scripts.history_files import write_history_indexes, write_index
    from scripts.release_assets import canonical_bundle_type
    from scripts.release_cache import checkpoint_paths, valid_page_entries
    from scripts.source_policy import legacy_channel_inputs, source_channels
except ModuleNotFoundError:
    from app_catalog import build_apps, bundle_packages
    from catalog_records import encode
    from extraction_policy import is_internal_patch
    from git_hosts import (
        configured_source_key,
        endpoint,
        normalize_source,
        release_inventory_url,
        release_origin,
        track_release_repository,
    )
    from historical_cache import load_history_indexes
    from history_files import write_history_indexes, write_index
    from release_assets import canonical_bundle_type
    from release_cache import checkpoint_paths, valid_page_entries
    from source_policy import legacy_channel_inputs, source_channels


def configured_sources(root):
    inventory = json.loads((root / "config/sources.json").read_bytes())
    if not isinstance(inventory, dict):
        raise ValueError("Source inventory must be an object")
    if any(
        not isinstance(row, dict)
        or not isinstance(row.get("patches"), str)
        or not row["patches"].strip()
        for row in inventory.values()
    ):
        raise ValueError("Every configured source requires a repository URL")
    channels = source_channels(inventory, root)
    return {normalize_source(row["patches"], root).lower() for row in channels.values()}, channels


def read(path, default):
    return json.loads(path.read_bytes()) if path.exists() else default


def write(path, data):
    if path.exists() and read(path, None) == data:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".cleanup-tmp")
    temporary.write_bytes(encode(data))
    temporary.replace(path)


def remove_tree(root, path):
    # Resolve and check every recursive deletion, including restored cache paths.
    resolved = path.resolve()
    if (
        path.is_symlink()
        or not resolved.is_relative_to(root.resolve())
        or resolved == root.resolve()
    ):
        raise ValueError("Unsafe source cleanup path")
    shutil.rmtree(resolved)


def clean_release_pages(cache, endpoints):
    # The aggregate cache can predate individual pages. Match discovery's load order.
    keys_by_path = {}
    continuations = {}
    for path in checkpoint_paths(cache / "release_cache.json"):
        if not path.is_file():
            continue
        try:
            rows = read(path, {})
        except (ValueError, RecursionError):
            rows = {}
        if not isinstance(rows, dict) or not rows:
            path.unlink(missing_ok=True)
            continue
        valid_keys = []
        for url, row in valid_page_entries(rows):
            valid_keys.append(url)
            continuations[url] = row.get("next_url"), row.get("response_url", url)
        keys_by_path[path] = valid_keys, len(rows)

    allowed = endpoints | {release_inventory_url(url) for url in endpoints}
    retained = {url for url in continuations if url.split("?", 1)[0] in allowed}
    # Git hosts may link to numeric project URLs. Walk those links from configured pages.
    pending = [
        (url, track_release_repository({}, url)) for url in retained
        if url.split("?", 1)[0] in endpoints
    ]
    while pending:
        url, repositories = pending.pop()
        link, served = continuations[url]
        if not isinstance(link, str) or link in retained or link not in continuations:
            continue
        try:
            if not isinstance(served, str):
                continue
            origin = release_origin(url)
            if release_origin(served) != origin or release_origin(link) != origin:
                continue
            repositories = track_release_repository(
                repositories, served, canonical=url in endpoints,
            )
            repositories = track_release_repository(repositories, link)
        except ValueError:
            continue
        retained.add(link)
        pending.append((link, repositories))

    for path, (keys, original_count) in keys_by_path.items():
        keep = retained.intersection(keys)
        if not keep:
            path.unlink(missing_ok=True)
        elif len(keep) != original_count:
            rows = read(path, {})
            write(path, {key: row for key, row in rows.items() if key in keep})


def clean_inputs(root):
    configured, channels = configured_sources(root)
    history = root / "internal/cache/history"
    registry_path = history / "sources.json"
    observations_path = history / "releases.json"
    registry, observations = load_history_indexes(root, channels, repair_backup=True)
    archive_path = history / "archive.json"
    archive = read(archive_path, {"sources": {}, "releases": {}})
    marker = root / "internal/cache/source-removals.json"
    known = {url.lower() for url in archive["sources"]}
    known.update(url.lower() for url in read(marker, []))
    manifest = read(root / "database/manifest.json", {})
    snapshot = manifest.get("snapshot", "")
    if re.fullmatch(r"snapshots/[a-f0-9]{24}", snapshot):
        folder = root / "database" / snapshot
        sources = read(folder / "sources.json", [])
        known.update(row["url"].lower() for row in sources)
    removed = sorted(known - configured)
    if removed:
        write(marker, removed)
    else:
        marker.unlink(missing_ok=True)
    archive["sources"] = {
        key: row for key, row in archive["sources"].items() if key.lower() in configured
    }
    archive["releases"] = {
        key: row
        for key, row in archive["releases"].items()
        if row["source_url"].lower() in configured
    }
    if "rollback" in archive:
        scans = archive["rollback"]["scans"]
        for url in scans.keys() - configured:
            del scans[url]
    if archive_path.exists():
        write(archive_path, archive)
    retained_registry = {
        key: row for key, row in registry.items()
        if configured_source_key(row["patches"], configured, root) is not None
    }
    retained_observations = {
        key: row for key, row in observations.items() if key.lower() in configured
    }
    registry_changed = len(retained_registry) != len(registry)
    observations_changed = len(retained_observations) != len(observations)
    if registry_changed and observations_changed:
        write_history_indexes(history, retained_registry, retained_observations)
    elif registry_changed:
        write_index(registry_path, retained_registry)
    elif observations_changed:
        write_index(observations_path, retained_observations)
    registry = retained_registry
    issues_path = root / "internal/cache/refresh-issues.json"
    if issues_path.exists():
        write(
            issues_path,
            [
                row
                for row in read(issues_path, [])
                if configured_source_key(row["source"], configured, root) is not None
            ],
        )
    for name in (
        "database/repository-metadata.json",
        "database/source-availability.json",
        "internal/cache/release-checks.json",
    ):
        path = root / name
        if path.exists():
            write(
                path, {key: row for key, row in read(path, {}).items() if key.lower() in configured}
            )
    for name in ("internal/cache/bundles/discovery-status.json",):
        path = root / name
        if path.exists():
            write(path, {key: row for key, row in read(path, {}).items() if key in channels})
    run_path = root / "internal/cache/bundle-run-metadata.json"
    if run_path.exists():
        run = read(run_path, {})
        run["bundles"] = {
            key: row for key, row in run.get("bundles", {}).items() if key in channels
        }
        write(run_path, run)
    bundles = root / "internal/cache/bundles"
    folder_aliases = {}
    for alias in channels:
        base = re.sub(r"-(latest|stable|dev)$", "", alias)
        folder_aliases.setdefault(bundles / f"{base}-patch-bundles", set()).add(alias)
    for alias, row in registry.items():
        folder_aliases.setdefault((root / row["cache_path"]).parent, set()).add(alias)
    component = re.compile(r"(.+)-(patches-bundle|patches-list|extraction|history-deferred)\.json")
    for tree in (bundles, history):
        resolved_tree = tree.resolve()
        if not resolved_tree.is_relative_to(root.resolve()):
            raise ValueError("Unsafe source cleanup path")
        for folder in tree.glob("*-patch-bundles"):
            if folder.is_symlink() or folder.resolve() != resolved_tree / folder.name:
                raise ValueError("Unsafe source cleanup path")
            allowed = folder_aliases.get(folder)
            if allowed is None:
                remove_tree(root, folder)
                continue
            legacy = legacy_channel_inputs(folder) if tree == bundles else {}
            for file in folder.glob("*.json"):
                match = component.fullmatch(file.name)
                alias = match[1] if match else legacy.get(file)
                if alias is not None and alias not in allowed:
                    file.unlink(missing_ok=True)
    endpoints = {
        endpoint(url, root=root)
        for row in channels.values()
        for url in (row["patches"], row.get("integration"))
        if url
    }
    clean_release_pages(root / "internal/cache", endpoints)
    return configured


def filter_records(root, records):
    """Follow source -> bundle -> patch -> package edges, then rebuild shared apps."""
    configured, _ = configured_sources(root)
    sources = {
        key: row
        for (kind, key), row in records.items()
        if kind == "source" and row["url"].lower() in configured
    }
    source_ids = set(sources)
    bundles = {
        key: row
        for (kind, key), row in records.items()
        if kind == "bundle" and row["source_id"] in source_ids
    }
    patches = {
        key: row
        for (kind, key), row in records.items()
        if kind == "patch" and row["bundle_id"] in bundles and not is_internal_patch(
            row, canonical_bundle_type(bundles[row["bundle_id"]].get("bundle_type"))
        )
    }
    associations = {
        key: row
        for (kind, key), row in records.items()
        if kind == "patch_package" and row["patch_id"] in patches
    }
    packages = {row["package_fk"] for row in associations.values()}
    retained = {}
    for (kind, key), row in records.items():
        keep = (
            (kind in ("source", "source_metadata") and key in sources)
            or (kind == "bundle" and key in bundles)
            or (kind == "patch" and key in patches)
            or (kind == "patch_package" and key in associations)
            or (kind == "package" and row["id"] in packages)
            or (kind == "history_source" and key.lower() in configured)
            or (kind == "history_release" and row["source_url"].lower() in configured)
            or kind == "refresh_jobs"
        )
        if keep:
            retained[(kind, key)] = row
    for key, row in sources.items():
        retained[("source", key)] = {
            **row,
            "bundles": sorted(
                bundle
                for bundle, value in bundles.items()
                if value["source_id"] == key and value.get("availability") != "unavailable"
            ),
        }
    metadata = {key: row for (kind, key), row in records.items() if kind == "app"}
    for row in build_apps(list(patches.values()), bundles, {"apps": metadata}):
        retained[("app", row["package_name"])] = row
    return retained


def clean_snapshots(root, *, retained_packages=()):
    """Discard old local snapshots containing sources absent from configuration."""
    configured, _ = configured_sources(root)
    manifest = read(root / "database/manifest.json", {})
    current = manifest.get("snapshot")
    if not re.fullmatch(r"snapshots/[a-f0-9]{24}", current or ""):
        raise ValueError("Invalid current snapshot for source cleanup")
    removed = []
    for folder in (root / "database/snapshots").iterdir():
        if not folder.is_dir() or folder.name == current.split("/")[-1]:
            continue
        sources = read(folder / "sources.json", [])
        if any(row["url"].lower() not in configured for row in sources):
            removed.append(folder)
    if removed:
        history_path = root / "database/snapshot-history.json"
        retained = read(history_path, None)
        if isinstance(retained, list):
            pruned = {folder.relative_to(root / "database").as_posix() for folder in removed}
            # Stop publishing these snapshots before deleting their files, including
            # when deletion is interrupted and cleanup must be retried.
            write(history_path, [name for name in retained if name not in pruned])
        for folder in removed:
            remove_tree(root, folder)
    apps = {row["package_name"] for row in read(root / "database" / current / "apps.json", [])} | {
        row["name"] for row in read(root / "database" / current / "packages.json", [])
    }
    apps.update(retained_packages)
    metadata_path = root / "database/app-metadata.json"
    if metadata_path.exists():
        metadata = read(metadata_path, {})
        if metadata.get("apps", {}).keys() - apps:
            apps.update(bundle_packages(read(root / "database" / current / "bundles.json", [])))
        metadata["apps"] = {
            key: row for key, row in metadata.get("apps", {}).items() if key in apps
        }
        write(metadata_path, metadata)
    return bool(removed)
