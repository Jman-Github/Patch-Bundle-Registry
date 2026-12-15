"""Restore historical extraction inputs from the committed catalog on fresh CI runners."""

import hashlib
import json
import re
from functools import cache

try:
    from scripts.extraction_policy import (
        history_patch_inventory,
        publishable_json,
        valid_extraction_record,
        valid_patch_list,
    )
    from scripts.git_hosts import normalize_source
    from scripts.history_files import atomic_write, read_index, snapshot_observations, write_index
    from scripts.release_assets import (
        artifact_identity as _artifact_identity,
    )
    from scripts.release_assets import (
        cached_bundle_family,
        cached_bundle_issue,
        canonical_bundle_type,
        choose_patch_bundle,
        digest_matches,
        extraction_matches_asset,
        migrate_bundle_types,
        provider_confirms_hash,
        same_provider_digest,
        valid_file_hash,
    )
    from scripts.release_history import (
        historical_prerelease,
        history_identity,
        mark_latest_history,
        reconcile_release,
        timestamp_rank,
    )
except ModuleNotFoundError:
    from extraction_policy import (
        history_patch_inventory,
        publishable_json,
        valid_extraction_record,
        valid_patch_list,
    )
    from git_hosts import normalize_source
    from history_files import atomic_write, read_index, snapshot_observations, write_index
    from release_assets import (
        artifact_identity as _artifact_identity,
    )
    from release_assets import (
        cached_bundle_family,
        cached_bundle_issue,
        canonical_bundle_type,
        choose_patch_bundle,
        digest_matches,
        extraction_matches_asset,
        migrate_bundle_types,
        provider_confirms_hash,
        same_provider_digest,
        valid_file_hash,
    )
    from release_history import (
        historical_prerelease,
        history_identity,
        mark_latest_history,
        reconcile_release,
        timestamp_rank,
    )


def empty_extraction_proof():
    return {
        "extraction_status": "unverified", "extraction_terminal": False, "file_hash": None,
        "patcher_runtime": None, "reseam_bundle": None, "extracted_provider_digest": None,
        "patch_refresh_attempted_at": None, "patcher_failure_fingerprint": None,
        "patcher_failure_config_hash": None, "patcher_parser_revision": None,
        "patch_completeness_version": 0, "runtime_attempts": [],
    }


def normalize_snapshot_bundles(history):
    """Recover publishable metadata and patch lists from older snapshots."""
    empty_proof = empty_extraction_proof()
    publisher_defaults = {
        "created_at": None, "description": "", "release_url": None,
        "signature_download_url": None, "integrations": None,
    }
    retained = {}
    for key, item in history.items():
        bundle = item.get("bundle") if isinstance(item, dict) else None
        if not isinstance(bundle, dict):
            continue
        identity = {
            field: bundle.get(field)
            for field in ("source_id", "version", "download_url", "bundle_type")
        }
        if (
            not isinstance(identity["source_id"], str) or not identity["source_id"].strip()
            or not isinstance(identity["bundle_type"], str | None)
            or not publishable_json(bundle.get("provider_digest"))
            or cached_bundle_issue(identity) in ("invalid_bundle", "no_release")
        ):
            continue  # Reconstructing a different artifact identity would misattribute its patches.
        retained[key] = item
        channels = bundle.get("channels")
        bundle["channels"] = (
            [name for name in channels if name in ("latest", "stable", "dev")]
            if isinstance(channels, list) else []
        )
        for field, default in publisher_defaults.items():
            if not publishable_json(bundle.get(field)):
                bundle[field] = default
        if valid_extraction_record({key: bundle.get(key) for key in empty_proof}):
            continue
        bundle.update(empty_proof, need_patches_update=True, patch_count=0)
        if bundle.get("metadata_status") == "verified":
            bundle["metadata_status"] = "unverified"
    return migrate_bundle_types(retained)


def _json_bytes(value):
    return (json.dumps(value, indent=2) + "\n").encode()


def _list_document(bundle, patches):
    return {
        "version": bundle.get("patch_metadata_version"),
        "patches": patches,
        "metadata_schema_version": bundle.get("patch_metadata_schema_version", 0),
    }


def retired_inventories(record):
    """Read private retirement cutoffs without treating them as active inventory bindings."""
    stored = record.get("retired_inventories")
    if not isinstance(stored, dict):
        return {}
    bundle = record.get("bundle")
    current = (bundle if isinstance(bundle, dict) else record).get("file_hash")
    observed = current.lower() if valid_file_hash(current) else None
    return {
        owner.lower(): stamp for owner, stamp in stored.items()
        if valid_file_hash(owner) and owner.lower() != observed
        and (stamp is None or isinstance(stamp, str))
    }


def retained_inventory(bundle, patches, owner, count, *, unattributed=False):
    """Bind the private inventory to its original binary, not to a failed download."""
    if (
        not isinstance(owner, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", owner)
        or bundle.get("metadata_status") != "unverified"
        or bundle.get("patch_metadata_version") != bundle["version"]
        or (bundle.get("file_hash") is not None and not _same_file_hash(owner, bundle["file_hash"]))
    ):
        return {}
    data = _json_bytes(_list_document(bundle, patches))
    binding = {
        "retained_audit_file_hash": owner,
        "retained_audit_list_hash": hashlib.sha256(data).hexdigest(),
    }
    # An embedded fallback can be refreshed from the same binary, but a runtime list cannot.
    if (
        bundle.get("extraction_status") != "verified"
        and type(count) is int and count == len(patches)
    ):
        binding["fallback_patch_count"] = count
    elif unattributed is True:
        # A retry can replace this legacy list with fallback metadata, even on a new runner.
        binding["retained_audit_unattributed"] = True
    return binding


def _parse_patch_list(data):
    try:
        value = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    if valid_patch_list(value) or (
        isinstance(value, dict) and value.get("version") is None
        and value.get("patches") in (None, [])
    ):
        return value
    return None


# In indented JSON a numeric value ends its line. Quoted strings and keys cannot match.
_FLOAT_VALUE = re.compile(
    rb"(?m)(^ *|: )(-?[0-9]+(?:\.[0-9]+(?:e[+-]?[0-9]+)?|e[+-]?[0-9]+))(?=,?$)"
)


def _jvm_float(match):
    number = float(match[2])
    if number == 0 or 0.001 <= abs(number) < 10_000_000:
        return match[0]
    # Double.toString uses scientific notation here, with at least one fractional digit.
    # Try the closest decimal at each precision until it identifies this binary64 value.
    for precision in range(1, 17):
        text = format(number, f".{precision}e")
        if float(text) == number:
            break
    mantissa, exponent = text.split("e")
    return match[1] + f"{mantissa}E{int(exponent)}".encode()


def _matching_list_bytes(patches, checksum):
    # Historical restore, the catalog generator, and the Kotlin parser each
    # serialize the same list differently. The saved proof identifies the bytes.
    def encodings():
        yield _json_bytes(patches)
        kotlin = patches
        if patches["metadata_schema_version"] == 0:
            # kotlinx.serialization omits the default schema field in older lists.
            kotlin = dict(patches)
            del kotlin["metadata_schema_version"]
        kotlin_data = json.dumps(kotlin, ensure_ascii=False, indent=4).encode()
        yield kotlin_data
        yield (json.dumps(patches, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()
        numeric = _FLOAT_VALUE.sub(_jvm_float, kotlin_data)
        if numeric != kotlin_data:
            yield numeric

    for encoded in encodings():
        if hashlib.sha256(encoded).hexdigest() == checksum:
            return encoded
        windows = encoded.replace(b"\n", b"\r\n")
        if hashlib.sha256(windows).hexdigest() == checksum:
            return windows
    return None


def _local_raw(path, proof_path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or not value:
            raise ValueError(f"Invalid historical bundle input: {path}")
        return value
    except FileNotFoundError:
        return None
    except (ValueError, RecursionError) as error:
        # Only a surviving extraction record can identify this damaged input.
        if not proof_path.is_file():
            raise ValueError(f"Invalid historical bundle input: {path}") from error
        return None


def _read_extraction(path):
    """Return None for a missing record and an empty dict for a damaged one."""
    try:
        value = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None
    except (ValueError, RecursionError):
        return {}
    if isinstance(value, dict) and all(
        isinstance(field, str) and field for field in _artifact_identity(value)
    ):
        return value
    return {}


def _artifact_records(path, proof_path):
    raw = _local_raw(path, proof_path)
    usable = raw is not None and all(isinstance(v, str) and v for v in _artifact_identity(raw))
    if usable:
        yield raw
    proof = _read_extraction(proof_path)
    if proof is None:
        if raw is not None and not usable:
            raise ValueError(f"Cannot identify historical bundle: {path}")
        return
    if not proof:
        raise ValueError(f"Cannot identify historical bundle from extraction record: {proof_path}")
    yield proof


def _folder_record(raw_path, sources):
    key = raw_path.name.removesuffix("-patches-bundle.json")
    for record in _artifact_records(raw_path, raw_path.with_name(key + "-extraction.json")):
        version, download = _artifact_identity(record)
        for source in sources:
            if key == f"history-{history_identity(source, version, download)}-stable":
                return source, record
    return None


def _registered_artifacts(root, directory, source, rows, *, skip_unidentified_legacy=False):
    for row in rows:
        path = root / row["cache_path"]
        if not path.resolve().is_relative_to(directory):
            raise ValueError("Historical input escaped the cache directory")
        stem = path.name.removesuffix("-patches-bundle.json")
        if re.fullmatch(r"history-[a-f0-9]{24}-stable", stem):
            match = _folder_record(path, (source, row["patches"]))
            record = match[1] if match else None
        else:
            # Older registry rows can have a configured alias instead of a hash.
            proof = path.with_name(stem + "-extraction.json")
            try:
                record = next(_artifact_records(path, proof), None)
            except ValueError:
                if skip_unidentified_legacy:
                    continue
                raise
        if record is not None:
            yield path, record, row


def _registered_versions(root, directory, source, rows, observed):
    versions = {}
    for path, record, row in _registered_artifacts(root, directory, source, rows):
        version, download = _artifact_identity(record)
        prerelease = historical_prerelease(record, row)
        versions.setdefault((version, observed.get(version, prerelease)), {})[download] = path
    return versions


def registered_legacy_paths(root, source, rows):
    directory = (root / "internal/cache/history").resolve()
    legacy = (row for key, row in rows if not re.fullmatch(r"history-[a-f0-9]{24}-stable", key))
    # Discovery has a complete upstream inventory and can recreate an unidentified input.
    artifacts = _registered_artifacts(
        root, directory, source, legacy, skip_unidentified_legacy=True
    )
    return {_artifact_identity(record): path for path, record, _ in artifacts}


def _resolve_replaced_assets(directory, registry, candidates):
    conflicts = {release: assets for release, assets in candidates.items() if len(assets) > 1}
    if not conflicts:
        return
    try:
        archive = json.loads((directory / "archive.json").read_bytes())
    except FileNotFoundError:
        return
    selected = {}
    for release in archive["releases"].values():
        if release.get("availability") != "available":
            continue
        group = (
            release["source_url"].lower(), release.get("tag"), bool(release.get("is_prerelease"))
        )
        if group in conflicts:
            asset = choose_patch_bundle(release.get("bundle_assets", []))
            selected.setdefault(group, set()).add(asset["url"] if asset else None)
    for group, urls in selected.items():
        if len(urls) != 1:
            continue
        url, = urls
        assets = conflicts[group]
        if url in assets:
            for other_url, keys in assets.items():
                if other_url != url:
                    for key in keys:
                        del registry[key]


def _legacy_asset_owners(directory, sources, history):
    owners = {}
    source_urls = {row["id"]: row["url"].lower() for row in sources}
    for item in history.values():
        bundle = item["bundle"]
        source_url = source_urls.get(bundle["source_id"])
        if source_url is not None:
            owners.setdefault(_artifact_identity(bundle), set()).add(source_url)
    try:
        archive = json.loads((directory / "archive.json").read_bytes())
    except FileNotFoundError:
        return owners
    for release in archive["releases"].values():
        for asset in release.get("bundle_assets", []):
            identity = release.get("tag"), asset["url"]
            owners.setdefault(identity, set()).add(release["source_url"].lower())
    return owners


def _folder_inputs(folder, channels, legacy_owners, configured):
    suffixes = ("-patches-bundle.json", "-extraction.json", "-patches-list.json")
    keys = {
        file.name.removesuffix(suffix)
        for file in folder.iterdir()
        for suffix in suffixes if file.name.endswith(suffix)
    }
    for key in sorted(keys):
        path = folder / (key + "-patches-bundle.json")
        if re.fullmatch(r"history-[a-f0-9]{24}-stable", key):
            if folder.name == key.removesuffix("-stable") + "-patch-bundles":
                match = _folder_record(path, configured.values())
                if match:
                    yield key, path, *match
            continue
        record = next(_artifact_records(path, folder / (key + "-extraction.json")), None)
        if record is None:
            raise ValueError(f"Cannot identify legacy history input without a registry: {path}")
        version, download = _artifact_identity(record)
        matches = legacy_owners().get((version, download), set())
        channel = channels.get(key)
        if len(matches) == 1:
            source = configured.get(next(iter(matches)))
        elif (
            channel and download.lower().startswith(channel.lower() + "/")
            and (not matches or channel.lower() in matches)
        ):
            # An alias by itself cannot establish ownership after a repository is renamed.
            source = channel
        else:
            raise ValueError(f"Cannot determine legacy history source without a registry: {path}")
        if source is not None:
            yield key, path, source, record


def recover_local_registry(
    root, directory, folders, aliases, observations, channels, legacy_owners
):
    registry = {}
    candidates = {}
    configured = {source.lower(): source for source in aliases}
    for folder in folders:
        if folder.resolve().parent != directory.resolve() or folder.is_symlink():
            raise ValueError("Unsafe historical cache folder")
        if not configured:
            continue
        for key, path, source, raw in _folder_inputs(folder, channels, legacy_owners, configured):
            if not reconcile_release(raw, source, observations):
                continue
            if key in registry:
                raise ValueError(f"Ambiguous history registry key in multiple folders: {key}")
            version, download = _artifact_identity(raw)
            prerelease = historical_prerelease(raw, {})
            registry[key] = {
                "patches": source, "historical": True, "alias": aliases[source],
                "cache_path": path.relative_to(root).as_posix(), "prerelease": prerelease,
            }
            assets = candidates.setdefault((source.lower(), version, prerelease), {})
            assets.setdefault(download, []).append(key)
    _resolve_replaced_assets(directory, registry, candidates)
    return registry


def load_history_indexes(root, channels, *, repair_backup=False):
    """Recover local inputs before any writer creates a missing registry."""
    history = root / "internal/cache/history"
    registry_path = history / "sources.json"
    registry = read_index(registry_path, repair_backup=repair_backup)
    observations_path = history / "releases.json"
    observations = read_index(observations_path, repair_backup=repair_backup)
    folders = [] if registry_path.exists() else list(history.glob("*-patch-bundles"))
    if not folders and (not registry or observations):
        return registry, observations
    manifest = root / "database/manifest.json"
    snapshot = json.loads(manifest.read_bytes()).get("snapshot", "") if manifest.is_file() else ""
    folder = None
    if re.fullmatch(r"snapshots/[a-f0-9]{24}", snapshot):
        folder = root / "database" / snapshot
    local_observations = observations
    restore_missing_observations = (
        folder is not None and bool(registry or folders) and not observations
    )
    if restore_missing_observations:
        observations = snapshot_observations(folder)
    if folders:
        # Older checkpoints may have bundle files but no registry or local backup.
        # Recover current local pointers before filling gaps from an older snapshot.
        aliases, channel_sources = {}, {}
        for name, row in channels.items():
            source = normalize_source(row["patches"], root)
            channel_sources[name] = source
            aliases.setdefault(source, re.sub(r"-(latest|stable|dev)$", "", name))
        sources, history_items = [], {}
        if folder is not None:
            sources_file = folder / "sources.json"
            history_file = folder / "history.json"
            sources = json.loads(sources_file.read_bytes()) if sources_file.is_file() else []
            if history_file.is_file():
                history_items = normalize_snapshot_bundles(json.loads(history_file.read_bytes()))

        @cache
        def legacy_owners():
            return _legacy_asset_owners(history, sources, history_items)

        registry = recover_local_registry(
            root, history, folders, aliases, local_observations, channel_sources, legacy_owners
        )
        if folder is not None:
            configured = {url.lower() for url in aliases}
            restore_history(
                root, history_items,
                {row["id"]: row for row in sources if row["url"].lower() in configured},
                registry=registry, observations=observations,
            )
        mark_latest_history(root, registry, channels, observations=observations)
        write_index(registry_path, registry)
    if restore_missing_observations and (observations or not observations_path.exists()):
        # Publish the registry first so a retry cannot mistake the snapshot
        # for an upstream observation while deciding which local folders to keep.
        write_index(observations_path, observations)
    return registry, observations


def _snapshot_patches(item, bundle):
    # Older snapshots can retain a version from a list they marked missing.
    available = bundle.get("patch_list_available", bundle.get("metadata_status") != "missing")
    version = bundle.get("patch_metadata_version")
    if available is True and (
        (isinstance(version, str) and bool(version))
        or (version is None and bundle.get("metadata_status") == "stale"
            and bool(item.get("patches") or item.get("internal_patches")))
    ):
        return history_patch_inventory(item)
    return None


def _complete_history_list(path, proof_path, needs_list):
    try:
        with path.open("rb") as stream:
            if needs_list:
                record = _read_extraction(proof_path)
                if record is None:
                    return False
                if record.get("status") == "verified" and record.get("patch_list_hash"):
                    checksum = hashlib.file_digest(stream, "sha256").hexdigest()
                    return checksum == record["patch_list_hash"]
            content = _parse_patch_list(stream.read())
    except FileNotFoundError:
        return not needs_list
    if content is None:
        return False
    if content.get("version") is not None or content.get("patches"):
        return True
    if needs_list:
        return False
    path.unlink(missing_ok=True)
    return True


def _repair_partial_identity(local, identity, expected):
    version, download = expected
    if identity not in ((version, None), (None, download)):
        return None
    if "download_url" not in local and isinstance(local.get("patches"), dict):
        return {**local, "patches": {**local["patches"], "version": version, "url": download}}
    return {**local, "version": version, "download_url": download}


def restore_history(root, history, inventory, *, registry=None, observations=None):
    """Repair historical inputs and return local selections for snapshot channel assets."""
    directory = root / "internal/cache/history"
    registry_path = directory / "sources.json"
    owns_registry = registry is None
    if owns_registry:
        registry = read_index(registry_path)
    if observations is None:
        observations = read_index(directory / "releases.json")
    pending = {}
    registered = {}
    for row in registry.values():
        registered.setdefault(row["patches"].lower(), []).append(row)
    sources = {source["url"].lower() for source in inventory.values()}
    # Older registry rows may identify the same repository by its API URL.
    for url in sorted(registered.keys() - sources):
        try:
            origin = normalize_source(url, root).lower()
        except ValueError:
            continue  # An unconfigured host cannot match a snapshot source.
        if origin in sources:
            registered.setdefault(origin, []).extend(registered[url])
    selected_versions = {}
    channel_selections = {}
    for item in sorted(
        history.values(),
        key=lambda item: item["bundle"]["metadata_status"] == "verified",
        reverse=True,
    ):
        bundle = dict(item["bundle"])
        bundle["bundle_type"] = canonical_bundle_type(bundle["bundle_type"])
        source = inventory.get(bundle["source_id"])
        if source is None:
            continue
        origin = source["url"].lower()
        if not reconcile_release(bundle, origin, observations):
            continue
        bundle["is_prerelease"] = historical_prerelease(bundle, {})
        identity = history_identity(source["url"], bundle["version"], bundle["download_url"])
        key = f"history-{identity}-stable"
        asset = bundle["source_id"], bundle["version"], bundle["download_url"]
        raw_path = directory / f"history-{identity}-patch-bundles" / f"{key}-patches-bundle.json"
        if key not in registry:
            # Discovery can select a replacement asset for an existing release.
            # Read its local version only when the snapshot would add a pointer.
            if origin not in selected_versions:
                selected_versions[origin] = _registered_versions(
                    root, directory.resolve(), origin, registered.get(origin, []),
                    observations.get(origin, {}),
                )
            selected = selected_versions[origin].get((bundle["version"], bundle["is_prerelease"]))
            if selected:
                raw_path = selected.get(bundle["download_url"])
                if raw_path is None:
                    if bundle.get("channels"):
                        channel_selections[asset] = None
                    continue
                key = raw_path.name.removesuffix("-patches-bundle.json")
        if bundle.get("channels"):
            channel_selections[asset] = raw_path
        patch_path = raw_path.with_name(f"{key}-patches-list.json")
        status_path = raw_path.with_name(f"{key}-extraction.json")
        expected_identity = (bundle["version"], bundle["download_url"])
        complete = key in registry and raw_path.is_file() and status_path.is_file()
        local = _local_raw(raw_path, status_path)
        local_identity = _artifact_identity(local) if local is not None else None
        complete = complete and local_identity == expected_identity
        if complete and _complete_history_list(
            patch_path, status_path, needs_list=_snapshot_patches(item, bundle) is not None
        ):
            continue
        repaired_input = None
        if local_identity is not None and local_identity != expected_identity:
            if not status_path.is_file():
                continue
            repaired_input = _repair_partial_identity(local, local_identity, expected_identity)
            if owns_registry and repaired_input is None:
                continue
        prerelease = bundle["is_prerelease"]
        if local is not None and origin not in observations:
            prerelease = historical_prerelease(local, {"prerelease": prerelease})
        registry.setdefault(key, {
            "patches": source["url"],
            "historical": True,
            "alias": source["aliases"][0],
            "cache_path": raw_path.relative_to(root).as_posix(),
            "prerelease": prerelease,
            "is_latest": bool(bundle.get("is_latest")),
        })
        pending.setdefault(key, []).append((
            item, bundle, local, raw_path, patch_path, status_path, repaired_input,
        ))

    # Normal restores publish pointers first. Cleanup rebuilds a missing registry
    # from the files and snapshot, and publishes its supplied registry after ranking.
    if owns_registry:
        write_index(registry_path, registry)
    for candidates in pending.values():
        for candidate in candidates:
            if restore_bundle_files(*candidate, historical=True):
                break
    return channel_selections


def _adopt_provider_checksum(bundle, record):
    checksum = record.get("provider_digest")
    if (
        same_provider_digest(bundle.get("provider_digest"), None)
        and _artifact_identity(record) == (bundle["version"], bundle["download_url"])
        and provider_confirms_hash(checksum, bundle["file_hash"])
    ):
        bundle["provider_digest"] = checksum


def _matches_local_input(local, bundle):
    return (
        same_provider_digest(local.get("provider_digest"), bundle.get("provider_digest"))
        and cached_bundle_family(local, bundle["download_url"]) == bundle["bundle_type"]
    )


def _same_file_hash(left, right):
    if left is None or right is None:
        return left is right
    return (
        isinstance(left, str) and isinstance(right, str)
        and re.fullmatch(r"[0-9a-fA-F]{64}", left) is not None
        and left.lower() == right.lower()
    )


def _matches_extraction_metadata(record, bundle):
    recorded_digest = record.get("provider_digest")
    digests = bundle.get("provider_digest"), bundle.get("extracted_provider_digest")
    return (
        extraction_matches_asset(
            record, bundle["version"], bundle["download_url"], bundle["bundle_type"]
        )
        and (
            same_provider_digest(recorded_digest, None)
            or any(same_provider_digest(recorded_digest, d) for d in digests)
        )
    )


def newly_observed_channel(raw, channel, current, previous):
    """Check whether a surviving input became eligible after the published snapshot."""
    if not isinstance(raw, dict):
        return False
    version, download = _artifact_identity(raw)
    if not isinstance(version, str) or not isinstance(download, str) or not download:
        return False
    flag = current.get(version)
    if flag is None or (channel != "latest" and flag != (channel == "dev")):
        return False
    return version not in previous or (channel != "latest" and previous[version] != flag)


def artifact_time(record, attempted_at):
    """Order downloads without treating a repeated rejection as a new inspection."""
    stamp = record.get("artifact_observed_at")
    if isinstance(stamp, str) and timestamp_rank(stamp) > timestamp_rank(attempted_at):
        return stamp
    return attempted_at


def reconcile_channel_artifact(path, bundle, item=None):
    # Only missing channel inputs need to inspect the selected local artifact.
    if path is None:
        return False
    stem = path.name.removesuffix("-patches-bundle.json")
    proof = path.with_name(stem + "-extraction.json")
    raw = _local_raw(path, proof)
    if raw is not None:
        _adopt_provider_checksum(bundle, raw)
    if raw is not None and (
        _artifact_identity(raw) != (bundle["version"], bundle["download_url"])
        or not _matches_local_input(raw, bundle)
    ):
        return False
    record = _read_extraction(proof)
    if record is None:
        return True
    if not record:
        return False
    if raw is None:
        _adopt_provider_checksum(bundle, record)
        if not _matches_extraction_metadata(record, bundle):
            return False
    elif not (
        bundle["file_hash"] and record.get("file_hash")
        and extraction_matches_asset(
            record, bundle["version"], bundle["download_url"], bundle["bundle_type"]
        )
        and digest_matches(
            raw.get("provider_digest"), record["file_hash"], record.get("provider_digest")
        )
    ):
        return True
    if _same_file_hash(record.get("file_hash"), bundle["file_hash"]):
        return True
    # A retained historical observation may predate the published channel binary.
    # Without two ordered observations, preserve the local conflict.
    cached_at = timestamp_rank(artifact_time(record, record.get("attempted_at")))
    published = artifact_time(item or {}, bundle.get("patch_refresh_attempted_at"))
    return bool(
        record.get("file_hash") and bundle["file_hash"]
        and float("-inf") < cached_at < timestamp_rank(published)
        and digest_matches(
            bundle.get("provider_digest"),
            bundle["file_hash"],
            bundle.get("extracted_provider_digest"),
        )
    )


def restore_bundle_files(
    item, bundle, local, raw_path, patch_path, status_path, repaired_input=None, *,
    encode=_json_bytes, list_proof=None, historical=False
):
    """Fill missing inputs only when the snapshot agrees with surviving extraction evidence."""
    # A publisher can replace the binary at an unchanged URL.
    if local is not None:
        _adopt_provider_checksum(bundle, local)
        if not _matches_local_input(repaired_input or local, bundle):
            return False
    patches = _snapshot_patches(item, bundle)
    if list_proof is not None:
        # Repair the channel list only when its input and extraction proof agree.
        if local is None or patches is None:
            return False
        existing_status = list_proof
    else:
        existing_status = _read_extraction(status_path)
    if local is not None and _artifact_identity(local) != (
        bundle["version"], bundle["download_url"]
    ):
        # Replacing a partial or misplaced input requires surviving extraction evidence.
        if existing_status is None or list_proof is not None:
            return False
        local = None
    if existing_status is not None:
        _adopt_provider_checksum(bundle, existing_status)
        if (
            not _same_file_hash(existing_status.get("file_hash"), bundle["file_hash"])
            or not _matches_extraction_metadata(existing_status, bundle)
        ):
            return False
    raw = {
        field: bundle.get(field)
        for field in (
            "created_at",
            "description",
            "version",
            "download_url",
            "provider_digest",
            "bundle_type",
            "signature_download_url",
            "is_prerelease",
            "integrations",
        )
    }
    if bundle.get("release_url"):
        raw["release_url"] = bundle["release_url"]
    if raw.get("integrations") is None:
        raw.pop("integrations", None)
    if bundle["bundle_type"] == "ReVanced:v21":
        raw["patches"] = {"version": raw["version"], "url": raw.pop("download_url")}
    if repaired_input is not None:
        raw = repaired_input
    if local is None and existing_status is not None:
        # Newer extraction can produce different metadata for identical binary bytes.
        # Its own checksum is sufficient to restore just the missing bundle input.
        if (
            existing_status.get("status") == "verified" and existing_status.get("file_hash")
            and existing_status.get("patch_list_hash") and patch_path.is_file()
            and hashlib.sha256(patch_path.read_bytes()).hexdigest()
            == existing_status["patch_list_hash"]
        ):
            atomic_write(raw_path, encode(raw))
            return True
    list_hash = replacement = None
    remove_placeholder = False
    if patches is not None:
        expected = _list_document(bundle, patches)
        if patch_path.is_file():
            data = patch_path.read_bytes()
            current = _parse_patch_list(data)
            if current is None:
                # Preserve damaged bytes unless the extraction record can attest
                # the exact replacement below.
                if not (
                    existing_status and existing_status.get("status") == "verified"
                    and existing_status.get("file_hash") and existing_status.get("patch_list_hash")
                ):
                    return False
                data = None
            elif current.get("version") is None and not current.get("patches"):
                data = None
            else:
                current.setdefault("metadata_schema_version", 0)
                if json.dumps(current, sort_keys=True) != json.dumps(expected, sort_keys=True):
                    return False
        else:
            data = None
        if data is None:
            if existing_status is not None:
                expected_hash = existing_status.get("patch_list_hash") or existing_status.get(
                    "retained_audit_list_hash"
                )
                fallback_count = existing_status.get("fallback_patch_count")
                if expected_hash:
                    data = _matching_list_bytes(expected, expected_hash)
                    if data is None:
                        return False
                elif (
                    existing_status.get("status") == "verified"
                    or existing_status.get("status") != bundle["extraction_status"]
                    or existing_status.get("attempted_at")
                    != bundle.get("patch_refresh_attempted_at")
                    or existing_status.get("runtime") != bundle["patcher_runtime"]
                ):
                    return False
                elif fallback_count is not None and (
                    type(fallback_count) is not int or fallback_count != len(expected["patches"])
                    or expected["version"] != existing_status["version"]
                ):
                    return False
            if data is None:
                data = _json_bytes(expected)
            replacement = data
        list_hash = hashlib.sha256(data).hexdigest()
        if existing_status and existing_status.get("patch_list_hash") not in (None, list_hash):
            # A surviving list can match the snapshot semantically but have different bytes.
            replacement = _matching_list_bytes(expected, existing_status["patch_list_hash"])
            if replacement is None:
                return False
    elif patch_path.is_file():
        current = _parse_patch_list(patch_path.read_bytes())
        if current is not None and current.get("version") is None and not current.get("patches"):
            remove_placeholder = True
        else:
            return False
    # Only publish files after checking all surviving local evidence for this
    # candidate. Another snapshot entry can describe a different binary at the same URL.
    if replacement is not None:
        atomic_write(patch_path, replacement)
    elif remove_placeholder:
        patch_path.unlink()
    if existing_status is None:
        status = {
            "version": bundle["version"],
            "download_url": bundle["download_url"],
            "status": bundle["extraction_status"],
            "runtime": bundle["patcher_runtime"],
            "reseam_bundle": bundle.get("reseam_bundle"),
            "provider_digest": bundle.get("extracted_provider_digest"),
            "file_hash": bundle["file_hash"],
            "attempted_at": bundle.get("patch_refresh_attempted_at"),
            "failure_fingerprint": bundle.get("patcher_failure_fingerprint"),
            "terminal": bundle.get("extraction_terminal", False),
            "bundle_type": bundle.get("bundle_type"),
            "runtime_config_hash": bundle.get("patcher_failure_config_hash"),
            "parser_revision": bundle.get("patcher_parser_revision"),
            "completeness_version": bundle.get("patch_completeness_version", 0),
            "runtime_attempts": bundle.get("runtime_attempts", []),
            "patch_list_hash": list_hash if bundle["metadata_status"] == "verified" else None,
        }
        observed = artifact_time(item, status["attempted_at"])
        if status["file_hash"] and observed != status["attempted_at"]:
            status["artifact_observed_at"] = observed
        if retired := retired_inventories(item):
            status["retired_inventories"] = retired
        owner = item.get("retained_audit_file_hash")
        if owner and list_hash:
            binding = retained_inventory(
                bundle, patches, owner, item.get("fallback_patch_count"),
                unattributed=item.get("retained_audit_unattributed"),
            )
            if binding and binding["retained_audit_list_hash"] == item.get(
                "retained_audit_list_hash"
            ):
                # Surviving local bytes may encode the same list differently.
                status.update(binding, retained_audit_list_hash=list_hash)
        deferred_at = item.get("history_deferred_at")
        if (
            historical and isinstance(deferred_at, str) and deferred_at.isascii()
            and timestamp_rank(deferred_at) > float("-inf")
        ):
            stem = status_path.name.removesuffix("-extraction.json")
            marker = status_path.with_name(f"{stem}-history-deferred.json")
            if not marker.exists():
                atomic_write(marker, encode(deferred_at))
        if historical and item.get("force_pending") is True and bundle["file_hash"]:
            status["force_pending"] = True
        atomic_write(status_path, encode(status))
    # A current-channel bundle file marks the restore complete on the next run.
    if local is None:
        atomic_write(raw_path, encode(raw))
    return True
